"""Reed.co.uk — free partner API when a key is configured, HTML fallback otherwise.

API: GET https://www.reed.co.uk/api/1.0/search (Basic auth, apiKey as user).
HTML: cards are <article data-qa="job-card"> with data-qa sub-fields.

v0.5.13: when the first page is almost entirely agency/recruiter listings
(which downstream direct-employer evaluation excludes), the connector reads
further result pages within a bounded page/card budget, prioritises direct
employer candidates in the returned card page, and exposes an explicit
``stop_reason`` (exhausted / repeated_page / limit / http_error).
"""

from __future__ import annotations

import base64
import math
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urljoin

from selectolax.parser import HTMLParser

from .. import seller
from ..domain import JobCard
from ..textutils import clean, parse_salary, slugify
from .base import ProviderError, SearchQuery, html_client, json_client

API = "https://www.reed.co.uk/api/1.0/search"
BASE = "https://www.reed.co.uk"
RELATIVE_DAYS = re.compile(r"(\d+)\s*(day|hour|minute|week)s?\s+ago", re.I)
ABS_DATE = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+("
                      r"Jan\w*|Feb\w*|Mar\w*|Apr\w*|May|Jun\w*|Jul\w*|Aug\w*|Sep\w*|"
                      r"Oct\w*|Nov\w*|Dec\w*)(?:\s+(\d{4}))?\b", re.I)
MAX_SCAN_PAGES = 8
PAGE_SIZE = 20


def _dt(value) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _api_card(j: dict[str, Any]) -> JobCard:
    return JobCard(
        source="reed",
        source_job_id=str(j.get("jobId")),
        url=j.get("jobUrl"),
        apply_url=j.get("jobUrl"),
        title=j.get("jobTitle"),
        company=j.get("employerName"),
        location_text=j.get("locationName"),
        salary_raw=(j.get("minimumSalary") or j.get("maximumSalary"))
        and f"£{j.get('minimumSalary') or '?'} - £{j.get('maximumSalary') or '?'} "
        f"per {j.get('salaryType', 'annum')}".replace("per ?", "per annum"),
        salary_min=float(j["minimumSalary"]) if j.get("minimumSalary") else None,
        salary_max=float(j["maximumSalary"]) if j.get("maximumSalary") else None,
        salary_period="year",
        contract_type=j.get("contractType"),
        description=clean(j.get("jobDescription"))[:800],
        posted_at=_dt(j.get("date")),
        extra={"api": True, "recruiter": j.get("recruiterName")},
    )


def _is_agency(card: JobCard) -> bool:
    posted_by, _reason, _conf = seller.classify_detailed(
        card.company, card.description, card.extra.get("recruiter"), card.url,
    )
    return posted_by == "agency"


def _direct_target(limit: int) -> int:
    # Continue paging only when the first page is (almost) fully agency
    # dominated; 25% (at least 1) direct candidates is enough to stop.
    return max(1, min(limit, math.ceil(limit * 0.2)))


def _page_signature(cards: list[JobCard]) -> tuple[str, ...]:
    return tuple(sorted(
        (c.source_job_id or c.url or "").strip() for c in cards if (c.source_job_id or c.url)
    ))


def _prioritised(direct: list[JobCard], other: list[JobCard], limit: int) -> list[JobCard]:
    if not direct:
        return other[:limit]
    out: list[JobCard] = []
    seen: set[str] = set()
    for card in [*direct, *other]:
        key = card.source_job_id or card.url or ""
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        out.append(card)
        if len(out) >= limit:
            break
    return out


def _scan_meta(
    *, stop_reason: str, stop_detail: str, pages_fetched: int,
    scanned_cards: int, agency_filtered: int, direct_candidates: int,
    partial: bool = False, limit_kind: str | None = None,
) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "stop_reason": stop_reason,
        "stop_detail": stop_detail,
        "pages_fetched": pages_fetched,
        "scanned_cards": scanned_cards,
        "agency_filtered": agency_filtered,
        "direct_candidates": direct_candidates,
        "partial": partial,
    }
    if limit_kind:
        meta["limit_kind"] = limit_kind
    return meta


async def _fetch_api_with_meta(
    query: SearchQuery, api_key: str,
) -> tuple[list[JobCard], dict[str, Any]]:
    params: dict[str, Any] = {
        "keywords": query.query,
        "resultsToReturn": min(query.limit, 100),
    }
    loc = query.location.strip()
    if loc and loc.upper() not in ("UK", "UNITED KINGDOM"):
        params["locationName"] = loc
        params["distanceFromLocation"] = query.radius_miles
    token = base64.b64encode(f"{api_key}:".encode()).decode()
    page_size = max(1, min(query.limit, 100))
    target_direct = _direct_target(query.limit)
    scan_cap = max(100, query.limit * 8)
    direct: list[JobCard] = []
    other: list[JobCard] = []
    seen: set[str] = set()
    scanned = 0
    agency_filtered = 0
    pages_fetched = 0
    prev_sig: tuple[str, ...] | None = None
    stop_reason = "exhausted"
    stop_detail = "Reed API pages exhausted"
    limit_kind: str | None = None
    partial = False
    skip = 0
    async with json_client() as client:
        client.headers["Authorization"] = f"Basic {token}"
        for page in range(1, MAX_SCAN_PAGES + 1):
            page_params = {**params, "resultsToSkip": skip}
            resp = await client.get(API, params=page_params)
            if resp.status_code != 200:
                if page == 1:
                    raise ProviderError(f"reed API HTTP {resp.status_code}")
                stop_reason = "http_error"
                stop_detail = f"Reed API page {page} HTTP {resp.status_code}; partial results kept"
                partial = True
                break
            payload = resp.json()
            jobs = payload.get("jobs") or []
            if not jobs:
                stop_reason = "exhausted"
                stop_detail = "Reed API returned no further jobs"
                break
            page_cards = [_api_card(j) for j in jobs if isinstance(j, dict)]
            pages_fetched = page
            sig = _page_signature(page_cards)
            if page > 1 and sig and sig == prev_sig:
                stop_reason = "repeated_page"
                stop_detail = f"Reed API repeated the same page at page {page}"
                break
            prev_sig = sig
            new_page = 0
            for card in page_cards:
                key = card.source_job_id or card.url or ""
                if key and key in seen:
                    continue
                if key:
                    seen.add(key)
                new_page += 1
                scanned += 1
                if _is_agency(card):
                    agency_filtered += 1
                    other.append(card)
                else:
                    direct.append(card)
                if scanned >= scan_cap:
                    break
            if page > 1 and new_page == 0:
                stop_reason = "repeated_page"
                stop_detail = f"Reed API page {page} contained no new job IDs"
                break
            total = payload.get("totalResults")
            try:
                total_i = int(total) if total is not None else None
            except (TypeError, ValueError):
                total_i = None
            if len(direct) >= target_direct:
                stop_reason = "limit"
                limit_kind = "direct_target"
                stop_detail = (
                    f"direct-candidate target ({target_direct}) reached after page {page}; "
                    "returned page is direct-first"
                )
                break
            if scanned >= scan_cap:
                stop_reason = "limit"
                limit_kind = "scan_budget"
                stop_detail = f"Reed scan budget ({scan_cap} cards) reached at page {page}"
                partial = True
                break
            if total_i is not None and skip + len(jobs) >= total_i:
                stop_reason = "exhausted"
                stop_detail = f"Reed API exhausted at {total_i} total results (page {page})"
                break
            if len(jobs) < page_size:
                stop_reason = "exhausted"
                stop_detail = (
                    f"Reed API returned {len(jobs)} jobs (< page size {page_size}) at page {page}"
                )
                break
            skip += len(jobs)
        else:
            stop_reason = "limit"
            limit_kind = "max_pages"
            stop_detail = f"Reed page limit ({MAX_SCAN_PAGES}) reached"
            partial = True
    result = _prioritised(direct, other, query.limit)
    if pages_fetched == 1 and not direct:
        # Preserve the original page order when no extra page was needed.
        result = other[:query.limit]
    meta = _scan_meta(
        stop_reason=stop_reason, stop_detail=stop_detail, pages_fetched=pages_fetched,
        scanned_cards=scanned, agency_filtered=agency_filtered,
        direct_candidates=len(direct), partial=partial, limit_kind=limit_kind,
    )
    return result, meta


async def fetch_api(query: SearchQuery, api_key: str) -> list[JobCard]:
    cards, _meta = await _fetch_api_with_meta(query, api_key)
    return cards


def _posted_from_card(text: str) -> datetime | None:
    m = RELATIVE_DAYS.search(text)
    if m:
        n, unit = int(m.group(1)), m.group(2).lower()
        delta = {
            "minute": timedelta(minutes=n), "hour": timedelta(hours=n),
            "day": timedelta(days=n), "week": timedelta(weeks=n),
        }[unit]
        return datetime.now(tz=UTC) - delta
    m = ABS_DATE.search(text)
    if m:
        day, mon, year = int(m.group(1)), m.group(2), m.group(3)
        months = ["january", "february", "march", "april", "may", "june", "july",
                  "august", "september", "october", "november", "december"]
        ml = mon.lower()[:3]
        for i, name in enumerate(months, 1):
            if name.startswith(ml if len(ml) == 3 else ml[:3]):
                try:
                    return datetime(int(year or datetime.now(tz=UTC).year), i, day,
                                    tzinfo=UTC)
                except ValueError:
                    return None
    return None


def parse_html(html: str, query: SearchQuery) -> list[JobCard]:
    tree = HTMLParser(html)
    cards: list[JobCard] = []
    seen_ids: set[str] = set()
    for art in tree.css('article[data-qa="job-card"]'):
        a = art.css_first('a[data-qa="job-card-title"]')
        if a is None:
            continue
        href = (a.attributes.get("href") or "").split("?")[0]
        if not href.startswith("/jobs/"):
            continue
        url = urljoin(BASE, href)
        sid = (a.attributes.get("data-id") or "").removeprefix("job") or None
        dedup_key = sid or url
        if dedup_key in seen_ids:
            continue
        seen_ids.add(dedup_key)
        title = clean(a.text()) or clean(a.attributes.get("title"))
        fields = {}
        for key in ("job-metadata-location", "job-metadata-salary", "job-posted-by"):
            el = art.css_first(f'[data-qa="{key}"]')
            if el is not None:
                fields[key] = clean(el.text())
        salary_raw = fields.get("job-metadata-salary")
        sal = parse_salary(salary_raw)
        posted_by = fields.get("job-posted-by") or ""
        company = posted_by.split(" by ")[-1].strip() if " by " in posted_by \
            else (posted_by or None)
        cards.append(JobCard(
            source="reed",
            source_job_id=sid,
            url=url, apply_url=url, title=title,
            company=company,
            location_text=fields.get("job-metadata-location"),
            salary_raw=salary_raw,
            salary_min=sal[0], salary_max=sal[1], salary_period=sal[2],
            posted_at=_posted_from_card(posted_by or clean(art.text())),
            description=(clean(art.text())[:600] or None),
            extra={
                "easy_apply": bool(art.css_first(
                    '[data-qa="badge-1-easyApply"], [data-qa*="easyApply"]')),
                "salary_source": "employer" if salary_raw else None,
            },
        ))
        if len(cards) >= query.limit:
            break
    return cards


def build_html_url(query: SearchQuery, page: int = 1) -> str:
    """Build Reed HTML search URL respecting location, radius, and page."""
    slug = slugify(query.query)
    loc = query.location.strip()
    is_uk = not loc or loc.upper() in ("UK", "UNITED KINGDOM", "ENGLAND", "GREAT BRITAIN")
    if is_uk:
        path = f"/jobs/{slug}-jobs"
        params = ["hideTrainingJobs=true"]
    else:
        path = f"/jobs/{slug}-jobs-in-{slugify(loc)}"
        params = [f"proximity={max(1, min(int(query.radius_miles), 50))}", "hideTrainingJobs=true"]
    if page > 1:
        params.append(f"pageno={page}")
    return f"{BASE}{path}?{'&'.join(params)}"


async def _fetch_html_with_meta(
    query: SearchQuery,
) -> tuple[list[JobCard], dict[str, Any]]:
    collected: list[JobCard] = []
    direct: list[JobCard] = []
    seen: set[str] = set()
    agency_filtered = 0
    scanned = 0
    pages_fetched = 0
    prev_sig: tuple[str, ...] | None = None
    target_direct = _direct_target(query.limit)
    scan_cap = max(100, query.limit * 8)
    stop_reason = "exhausted"
    stop_detail = "Reed result pages exhausted"
    limit_kind: str | None = None
    partial = False
    async with html_client() as client:
        for page in range(1, MAX_SCAN_PAGES + 1):
            url = build_html_url(query, page=page)
            resp = await client.get(url)
            if resp.status_code != 200:
                if page == 1:
                    raise ProviderError(f"HTTP {resp.status_code} for {url}")
                stop_reason = "http_error"
                stop_detail = f"Reed page {page} returned HTTP {resp.status_code}; partial results kept"
                partial = True
                break
            page_cards = parse_html(resp.text, query)
            if not page_cards:
                if page == 1:
                    stop_reason = "exhausted"
                    stop_detail = "Reed returned no job cards on page 1"
                else:
                    stop_reason = "exhausted"
                    stop_detail = f"Reed page {page} returned no further job cards"
                break
            pages_fetched = page
            sig = _page_signature(page_cards)
            if page > 1 and sig and sig == prev_sig:
                stop_reason = "repeated_page"
                stop_detail = f"Reed page {page} repeated page {page - 1} content"
                break
            prev_sig = sig
            new_on_page = 0
            for card in page_cards:
                key = card.source_job_id or card.url or ""
                if key and key in seen:
                    continue
                if key:
                    seen.add(key)
                new_on_page += 1
                scanned += 1
                collected.append(card)
                if _is_agency(card):
                    agency_filtered += 1
                else:
                    direct.append(card)
                if scanned >= scan_cap:
                    break
            if page > 1 and new_on_page == 0:
                stop_reason = "repeated_page"
                stop_detail = f"Reed page {page} contained no new job cards"
                break
            if len(direct) >= target_direct:
                stop_reason = "limit"
                limit_kind = "direct_target"
                stop_detail = (
                    f"direct-candidate target ({target_direct}) reached after page {page}; "
                    "returned page is direct-first"
                )
                break
            if scanned >= scan_cap:
                stop_reason = "limit"
                limit_kind = "scan_budget"
                stop_detail = f"Reed scan budget ({scan_cap} cards) reached at page {page}"
                partial = True
                break
            if len(page_cards) < PAGE_SIZE:
                stop_reason = "exhausted"
                stop_detail = (
                    f"Reed returned {len(page_cards)} cards (< {PAGE_SIZE}) on page {page}; "
                    "listing exhausted"
                )
                break
        else:
            stop_reason = "limit"
            limit_kind = "max_pages"
            stop_detail = f"Reed page limit ({MAX_SCAN_PAGES}) reached"
            partial = True
    result = _prioritised(direct, collected, query.limit)
    meta = _scan_meta(
        stop_reason=stop_reason, stop_detail=stop_detail, pages_fetched=pages_fetched,
        scanned_cards=scanned, agency_filtered=agency_filtered,
        direct_candidates=len(direct), partial=partial, limit_kind=limit_kind,
    )
    return result, meta


async def fetch_with_meta(query: SearchQuery, cfg: dict) -> tuple[list[JobCard], dict[str, Any]]:
    api_key = cfg.get("api_key") if isinstance(cfg, dict) else None
    if api_key:
        try:
            cards, meta = await _fetch_api_with_meta(query, api_key)
            if cards:
                meta["pages_fetched"] = meta.get("pages_fetched") or 0
                return cards, meta
        except ProviderError:
            pass  # fall through to HTML
    return await _fetch_html_with_meta(query)


async def fetch(query: SearchQuery, cfg: dict) -> list[JobCard]:
    cards, _meta = await fetch_with_meta(query, cfg)
    return cards
