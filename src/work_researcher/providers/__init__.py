"""Provider registry and parallel search orchestration."""

from __future__ import annotations

import asyncio
import importlib
import time
from typing import Any

from ..config import Settings
from ..domain import JobCard, ProviderReport
from .base import ProviderError, ProviderSkip, SearchQuery

REGISTRY: dict[str, str] = {
    "totaljobs": "work_researcher.providers.totaljobs",
    "reed": "work_researcher.providers.reed",
    "adzuna": "work_researcher.providers.adzuna",
    "jooble": "work_researcher.providers.jooble",
    "earthworks": "work_researcher.providers.earthworks",
    "findajob": "work_researcher.providers.govuk_workhub",
}

# Browser-only / restricted boards are part of the coverage contract even
# though the HTTP server does not fetch them itself. They get an explicit
# status per search_id; the agent performs the browser pass with browser_* tools.
BROWSER_BOARDS: dict[str, dict[str, str]] = {
    "indeed": {
        "status": "browser_required",
        "fallback": "paced visible Edge: browser_open https://uk.indeed.com/jobs?q=<keywords>&l=<location> → extract_cards → submit_job_observations(search_id=...); stop on challenge",
    },
    "cv-library": {
        "status": "browser_required",
        "fallback": "paced visible Edge: browser_open https://www.cv-library.co.uk/<query>-jobs-in-<place>?distance=<radius> → extract_cards (all offsets + next_url) → submit_job_observations(search_id=...); full JD via fetch_job_description; stop on challenge",
    },
    "glassdoor": {
        "status": "browser_required",
        "fallback": "paced visible Edge: browser_open https://www.glassdoor.co.uk/Job/jobs.htm?sc.keyword=<q>&sc.location=<place> (MCP resolves canonical SERP) → extract_cards → submit with source_page_url; full JD via fetch_job_description (SERP ?jl= pane, never direct /job-listing/); stop on challenge",
    },
    "linkedin": {
        "status": "skipped_by_domain",
        "fallback": "LinkedIn ToS restrict automated applying; manual/read-only links via submit_job_observations only",
    },
}

# Sources whose prior failure must not be re-requested for every synonym in the
# same search_id run (prevents repeated blocked/not-configured HTTP calls).
# skipped_by_domain is query-dependent (Earthworks skips non-geoscience queries),
# so it must be re-evaluated on each unrelated query of the same run.
NON_RETRYABLE_PRIOR = frozenset({
    "blocked", "browser_required", "not_configured",
})

BROWSER_ONLY_NOTES = {
    "indeed": "Indeed blocks non-browser clients. Use the paced visible Edge "
              "work-researcher browser tools, stop on challenge, submit_job_observations.",
    "cv-library": "CV-Library blocks non-browser clients. Use paced visible Edge; stop on challenge.",
    "linkedin": "LinkedIn aggressively blocks automation and its ToS forbid it. "
                "Manual or careful browser use only.",
    "glassdoor": "Glassdoor blocks non-browser clients. Use paced visible Edge with "
                 "browser_open https://www.glassdoor.co.uk/Job/jobs.htm?sc.keyword=<q>&sc.location=<place> "
                 "(MCP resolves the UK location to the canonical SERP URL); never open /job-listing/ "
                 "directly (Cloudflare 403) — full JDs come from fetch_job_description via selected SERP pane.",
    "findajob": "GOV.UK Work Hub (jobs.service.gov.uk/jobs/search?keywords=...) renders results as "
                "a JS SPA — HTTP returns a shell. Search with browser_open on "
                "https://www.jobs.service.gov.uk/jobs/search?keywords=<query>&locationId=&location=<place> "
                "(or open /jobs, fill #keywordsInput, click Search) → run the "
                "SCRAPE_LINKS_JS from providers/govuk_workhub.py via "
                "browser_eval → submit_job_observations. Filters: "
                "REMOTE/ONSITE/HYBRID/FIELD_BASED checkboxes map to work_mode. "
                "Apply: 'Apply for this job' → 'Before you apply' → "
                "'Continue to the employer\\'s website' (Work Hub does NOT "
                "host its own application form). Login: GOV.UK One Login "
                "(email + confirmation code, NOT Google SSO).",
}


def _method_for(name: str, settings: Settings) -> str:
    if name == "reed":
        return "api" if settings.secret("reed", "api_key") else "html"
    if name in ("adzuna", "jooble"):
        return "api"
    if name == "earthworks":
        return "html"
    if name in ("findajob",) or name in BROWSER_BOARDS:
        return "browser"
    return "html"


def _cv_library_search_url(query: SearchQuery) -> str:
    from urllib.parse import quote_plus

    from ..textutils import slugify

    kw = slugify(query.query) or "jobs"
    loc = (query.location or "").strip()
    distance = int(query.radius_miles or 50)
    if loc and loc.lower() not in ("uk", "united kingdom", "remote", "anywhere", "nationwide"):
        loc_slug = slugify(loc)
        if loc_slug:
            return f"https://www.cv-library.co.uk/{quote_plus(kw)}-jobs-in-{loc_slug}?distance={distance}"
    return f"https://www.cv-library.co.uk/{quote_plus(kw)}-jobs?distance={distance}"


def _glassdoor_search_url(query: SearchQuery) -> str:
    from urllib.parse import quote_plus

    kw = quote_plus((query.query or "").strip())
    loc = (query.location or "").strip()
    url = f"https://www.glassdoor.co.uk/Job/jobs.htm?sc.keyword={kw}"
    if loc and loc.lower() not in ("uk", "united kingdom", "remote", "anywhere", "nationwide"):
        url += f"&sc.location={quote_plus(loc)}"
    return url


def _fallback_for(name: str, query: SearchQuery) -> str | None:
    if name == "glassdoor":
        return (
            f"paced visible Edge: browser_open {_glassdoor_search_url(query)} "
            "→ browser_extract_cards → submit_job_observations(search_id=...)"
        )
    if name == "cv-library":
        return (
            f"paced visible Edge: browser_open {_cv_library_search_url(query)} "
            "→ browser_extract_cards → submit_job_observations(search_id=...)"
        )
    if name in BROWSER_BOARDS:
        return BROWSER_BOARDS[name]["fallback"]
    if name == "findajob":
        from .govuk_workhub import search_url

        return (
            "browser_open "
            + search_url(query.query, query.location)
            + " → extract job links → submit_job_observations(search_id=...)"
        )
    if name == "totaljobs":
        from ..textutils import slugify

        loc = query.location.strip()
        suffix = (
            f"/in-{slugify(loc)}"
            if loc and loc.upper() not in ("UK", "UNITED KINGDOM", "ENGLAND", "GREAT BRITAIN")
            else ""
        )
        return (
            f"browser_open https://www.totaljobs.com/jobs/{slugify(query.query)}{suffix} "
            "→ browser_extract_cards (all offsets + next_url) → submit_job_observations(search_id=...)"
        )
    if name == "earthworks":
        return "browser_open https://www.earthworks-jobs.com/ → submit_job_observations(search_id=...)"
    return None


def provider_modules(settings: Settings) -> dict[str, Any]:
    out = {}
    for name, modpath in REGISTRY.items():
        if not settings.provider_enabled(name):
            continue
        try:
            out[name] = importlib.import_module(modpath)
        except Exception:
            continue
    return out


async def run_search(
    settings: Settings,
    params_dict: dict[str, Any],
    prior_reports: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, list[JobCard]], list[ProviderReport]]:
    """Run all enabled providers in parallel with per-provider timeout.

    `prior_reports` (provider -> last report in this search_id) prevents
    repeating blocked/not-configured/browser-required sources for every synonym.
    """
    query = SearchQuery(params_dict)
    modules = provider_modules(settings)
    requested = params_dict.get("sources")
    requested_l = {s.lower() for s in requested} if requested else None
    if requested_l:
        modules = {k: v for k, v in modules.items() if k in requested_l}
    prior_reports = prior_reports or {}

    async def _run_one(name: str, mod) -> tuple[str, list[JobCard], ProviderReport]:
        start = time.monotonic()
        method = _method_for(name, settings)
        fallback = _fallback_for(name, query)
        prior = prior_reports.get(name)
        if isinstance(prior, dict) and prior.get("status") in NON_RETRYABLE_PRIOR:
            rep = ProviderReport(
                provider=name,
                ok=bool(prior.get("ok", False)),
                status=str(prior.get("status")),
                jobs=int(prior.get("jobs") or 0),
                new_jobs=0,
                error=prior.get("error"),
                fetched_url=prior.get("fetched_url"),
                duration_ms=0,
                method=str(prior.get("method") or method),
                query=query.query,
                browser_required=prior.get("status") == "browser_required",
                browser_fallback=prior.get("browser_fallback") or fallback,
                reused=True,
            )
            return name, [], rep
        pacing_cfg = (settings.browser or {}).get("pacing") or {}
        browser_first = {
            str(x).strip().lower() for x in pacing_cfg.get("browser_first_sources") or []
            if str(x).strip()
        }
        if name in browser_first and getattr(mod, "__name__", "") == REGISTRY.get(name):
            # Totaljobs HTTP is consistently blocked by Akamai challenge; route
            # the real provider straight to the paced visible Edge browser pass.
            return name, [], ProviderReport(
                provider=name, ok=True, status="browser_required", jobs=0,
                error=("browser-first policy: HTTP anti-bot challenge risk — use the paced "
                       "visible Edge browser via browser_open and submit_job_observations"),
                duration_ms=0, method="browser", query=query.query,
                browser_required=True, browser_fallback=fallback,
            )
        if not hasattr(mod, "fetch") and not callable(getattr(mod, "fetch_with_meta", None)):
            return name, [], ProviderReport(
                provider=name, ok=True, status="browser_required", jobs=0,
                error="browser-only source — search via browser_* tools and submit_job_observations",
                duration_ms=0, method=method, query=query.query,
                browser_required=True, browser_fallback=fallback,
            )
        try:
            cfg = dict(settings.provider_cfg(name))
            for secret_key in ("api_key", "app_id", "app_key"):
                val = settings.secret(name, secret_key)
                if val:
                    cfg[secret_key] = val
            fetch_meta = getattr(mod, "fetch_with_meta", None)
            if callable(fetch_meta):
                jobs, meta = await asyncio.wait_for(
                    fetch_meta(query, cfg), timeout=settings.provider_timeout_s
                )
            else:
                jobs = await asyncio.wait_for(
                    mod.fetch(query, cfg), timeout=settings.provider_timeout_s
                )
                meta = {}
            meta = meta if isinstance(meta, dict) else {}
            dur = int((time.monotonic() - start) * 1000)
            if jobs:
                status = "partial" if meta.get("partial") else "ok"
            else:
                status = "error" if meta.get("partial") else "empty"
            return name, jobs, ProviderReport(
                provider=name, ok=not (status == "error"), status=status,
                jobs=len(jobs), duration_ms=dur,
                method=method, query=query.query, browser_fallback=None,
                fetched_url=meta.get("fetched_url"),
                stop_reason=meta.get("stop_reason"),
                pages_fetched=meta.get("pages_fetched"),
                agency_filtered=meta.get("agency_filtered"),
                error=meta.get("stop_detail") if status in ("partial", "error") else None,
            )
        except ProviderSkip as exc:
            dur = int((time.monotonic() - start) * 1000)
            st = getattr(exc, "status", "skipped_by_domain")
            return name, [], ProviderReport(
                provider=name, ok=st in ("ok", "empty", "skipped_by_domain", "not_configured", "browser_required"),
                status=st, jobs=0, duration_ms=dur,
                error=str(exc)[:300], method=method, query=query.query,
                browser_required=(st == "browser_required"),
                browser_fallback=fallback if st in ("blocked", "browser_required") else None,
            )
        except (ProviderError, asyncio.TimeoutError, Exception) as exc:  # noqa: BLE001
            dur = int((time.monotonic() - start) * 1000)
            msg = f"{type(exc).__name__}: {exc}"
            st = "blocked" if "blocked" in msg.lower() or "403" in msg or "429" in msg else "error"
            return name, [], ProviderReport(
                provider=name, ok=False, status=st, error=msg[:300], duration_ms=dur,
                method=method, query=query.query,
                browser_required=False,
                browser_fallback=fallback if st == "blocked" else None,
            )

    results = await asyncio.gather(*[_run_one(n, m) for n, m in modules.items()])
    cards_by_provider = {name: jobs for name, jobs, _ in results}
    reports = [rep for _, _, rep in results]

    # Explicit status for browser-only boards in the same search_id coverage.
    browser_names = (
        [n for n in BROWSER_BOARDS if n in requested_l]
        if requested_l else list(BROWSER_BOARDS)
    )
    for name in browser_names:
        if name in modules:
            continue
        spec = BROWSER_BOARDS[name]
        st = spec["status"]
        reports.append(ProviderReport(
            provider=name,
            ok=(st == "skipped_by_domain"),
            status=st,
            jobs=0,
            new_jobs=0,
            error=(
                "browser pass required — search via browser_* tools and submit_job_observations"
                if st == "browser_required"
                else spec["fallback"]
            ),
            duration_ms=0,
            method="browser",
            query=query.query,
            browser_required=(st == "browser_required"),
            browser_fallback=spec["fallback"],
        ))
    if requested_l:
        for name in sorted(requested_l - set(REGISTRY) - set(BROWSER_BOARDS)):
            reports.append(ProviderReport(
                provider=name, ok=False, status="skipped_by_domain", jobs=0,
                error="unknown source (not configured) — check get_status source_plan",
                duration_ms=0, method="none", query=query.query,
            ))
    return cards_by_provider, reports
