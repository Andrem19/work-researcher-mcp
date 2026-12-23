"""Strict, evidence-based hard-gate evaluation and ranking (v0.3.1).

Every applicable gate returns one of:
  verified_match | verified_fail | unknown
with a short reason, source URL and check date. Unknown is never promoted to
match or fail; "suitable now" requires every applicable gate verified_match.
Facts are re-derived from the stored job text/URL on every evaluation rather
than trusting old cached derived fields, while confirmed facts (agency
classification, requirements) keep explicit provenance and freshness.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any

from . import geo
from . import persistence as db
from . import requirements as req_mod
from . import seller
from .textutils import annualise, clean, now_iso, parse_dt, parse_salary

MATCH = "verified_match"
FAIL = "verified_fail"
UNKNOWN = "unknown"

_FULL_DESC_MIN = 350

_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11,
    "december": 12, "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}

_GBP_RE = re.compile(r"£\s*([0-9][0-9,]*(?:\.\d+)?)(?:\s*(?:-|–|to)\s*£?\s*([0-9][0-9,]*(?:\.\d+)?))?")

_CLOSED_RE = re.compile(
    r"\b(no longer accepting|can no longer apply|vacancy has been closed|"
    r"position has been filled|closing date has passed|this job has expired|"
    r"applications? (?:are )?closed|role (?:is )?closed)\b",
    re.I,
)

_TRAINING_RE = re.compile(
    r"\b(training course|course fee|pay for (?:your |the )?training|"
    r"guaranteed job (?:after|upon)|bootcamp|funded training|"
    r"learn to drive with|paid training programme fee)\b",
    re.I,
)

_ENTRY_MARKERS_RE = re.compile(
    r"\b(graduate(?: programme| scheme| role| opportunity)?|entry[- ]level|junior|"
    r"trainee|apprentice(?:ship)?|assistant|no experience(?: required| needed)?|"
    r"no prior experience|previous (?:industry )?experience (?:isn't|is not|not) essential|"
    r"experience (?:is )?not essential|early[- ]career|early stages of your career|"
    r"recent graduate|kick[- ]start your career|ready to build your career|"
    r"some experience[^.]{0,40}desirable but not mandatory|"
    r"study support|training provided|first role|looking to start your career)\b",
    re.I,
)

_HIGH_SENIORITY_RE = re.compile(
    r"\b(senior|lead|principal|associate director|director|head of|"
    r"mid[- ]level|intermediate|chief|deputy manager|engineering manager)\b",
    re.I,
)

_YEARS_RE = re.compile(
    r"\b(\d{1,2})(?:\s*(?:[-–]|\bto\b)\s*(\d{1,2}))?\s*(?:\+\s*)?years?(?:'|\u2019)?\s*"
    r"(?:of\s+)?(?:relevant\s+|industry\s+|practical\s+|post[- ]graduate\s+)?(?:experience|industry|background)",
    re.I,
)

_UK_EXP_RE = re.compile(
    r"\b(?:previous\s+|prior\s+|demonstrable\s+|proven\s+|hands[- ]on\s+)?"
    r"UK\s+(?:ground\s+investigation|GI|geotechnical|site\s+investigation|geological)?\s*experience\b|"
    r"\bexperience\s+(?:of\s+)?(?:working\s+)?in\s+the\s+UK\b|"
    r"\bUK\s+experience\b",
    re.I,
)


def _clip(text: str | None, limit: int = 260) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()[:limit]


def clean_description(text: str | None) -> str:
    """Strip aggregator nav junk while preserving real JD prose."""
    raw = (text or "").strip()
    if not raw:
        return ""
    marker = raw.lower().find("back to last search")
    if marker >= 0:
        raw = raw[marker + len("back to last search"):]
    raw = re.sub(r"\bApply for this job\b", " ", raw, flags=re.I)
    raw = re.sub(r"\bAdd to favourites\b", " ", raw, flags=re.I)
    return clean(raw)


def _gate(name: str, status: str, reason: str, *, source: str | None,
          checked_at: str, facts: dict[str, Any] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "gate": name,
        "status": status,
        "reason": _clip(reason, 320),
        "source": source,
        "checked_at": checked_at,
    }
    if facts:
        out["facts"] = facts
    return out


def _fresh(iso: str | None, days: int = 14) -> bool:
    if not iso:
        return False
    dt = parse_dt(iso)
    if dt is None:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return (datetime.now(tz=UTC) - dt) <= timedelta(days=days)


def _extract_salary(job: dict[str, Any], desc: str) -> dict[str, Any]:
    extra = {}
    try:
        extra = json.loads(job.get("extra") or "{}")
    except (TypeError, ValueError):
        extra = {}
    raw = (job.get("salary_raw") or "").strip()
    min_v = job.get("salary_min")
    max_v = job.get("salary_max")
    period = job.get("salary_period")
    extra_source = str(extra.get("salary_source") or "").lower()
    source = "unknown"
    evidence = ""
    if min_v is None and max_v is None and raw and re.search(r"\d", raw):
        p_min, p_max, p_period = parse_salary(raw)
        if p_min is not None:
            min_v, max_v, period = p_min, p_max, (period or p_period)
    if min_v is not None or max_v is not None or raw:
        if extra_source == "aggregator_estimate" or "estimate" in raw.lower():
            source = "aggregator_estimate"
            evidence = f"provider salary: {_clip(raw, 80) or min_v} (estimate)"
        elif min_v is not None or max_v is not None:
            source = "advertised"
            evidence = f"provider salary: {_clip(raw, 80)}"
        elif re.search(r"\d", raw):
            source = "advertised"
            evidence = f"provider salary: {_clip(raw, 80)}"
        else:
            evidence = f"advertised text: {_clip(raw, 80)}"

    # Look for a stated amount in the description. Ignore aggregator commentary
    # ranges ("middle half of advertised pay ... £32,000 to £50,000, from 51 adverts").
    desc_candidates: list[dict[str, Any]] = []
    for m in _GBP_RE.finditer(desc):
        lo = float(m.group(1).replace(",", ""))
        if lo < 1000:
            continue
        hi = float(m.group(2).replace(",", "")) if m.group(2) else None
        before = desc[max(0, m.start() - 70):m.start()].lower()
        after = desc[m.end():m.end() + 70].lower()
        ctx = f"{before} {after}"
        if any(x in before for x in (
            "middle half", "other jobs", "similar jobs", "advertised pay for",
            "salary range:",
        )) or re.search(r"\bfrom\s+\d+\s+adverts?\b", after):
            continue
        is_est = ("estimate" in before or "estimated" in before
                  or "estimate" in after[:30] or "estimated" in after[:30])
        stated = any(x in ctx for x in (
            "they state", "salary", "per annum", "a year", "per year",
            "paid", "pay", "£",
        ))
        if not stated:
            continue
        p = "year"
        if re.search(r"per\s+day|a\s+day|daily", ctx):
            p = "day"
        elif re.search(r"per\s+hour|an\s+hour|hourly", ctx):
            p = "hour"
        desc_candidates.append({
            "lo": lo, "hi": hi, "period": p, "estimate": is_est,
            "snippet": _clip(desc[max(0, m.start() - 30):m.end() + 40], 120),
        })
    if desc_candidates:
        # Prefer a non-estimate candidate; otherwise the first estimate.
        chosen = next((c for c in desc_candidates if not c["estimate"]), desc_candidates[0])
        if source == "unknown" or (source == "aggregator_estimate" and not chosen["estimate"] and min_v is None):
            min_v, max_v, period = chosen["lo"], chosen["hi"], chosen["period"]
            source = "aggregator_estimate" if chosen["estimate"] else "advertised"
            evidence = f"description text: {chosen['snippet']}"
            raw = raw or f"£{int(chosen['lo']):,}" + (f" - £{int(chosen['hi']):,}" if chosen["hi"] else "")
        elif source == "aggregator_estimate" and chosen["estimate"] and min_v is None:
            min_v, max_v, period = chosen["lo"], chosen["hi"], chosen["period"]

    annual_min = annualise(min_v, period or "year") if min_v is not None else None
    annual_max = annualise(max_v, period or "year") if max_v is not None else None
    return {
        "raw": raw or None,
        "min": min_v,
        "max": max_v,
        "period": period,
        "annual_min": int(annual_min) if annual_min else None,
        "annual_max": int(annual_max) if annual_max else None,
        "source": source,
        "evidence": _clip(evidence, 160),
    }


def _parse_date_token(token: str) -> date | None:
    """Parse common UK date tokens: 14.01.2027, 14/01/2027, 14 January 2027, January 2027."""
    t = clean(token).replace("st", "").replace("nd", "").replace("rd", "").replace("th", "")
    iso = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", t)
    if iso:
        try:
            return date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
        except ValueError:
            return None
    m = re.search(r"\b(\d{1,2})[./](\d{1,2})[./](\d{2,4})\b", t)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        y = y + 2000 if y < 100 else y
        try:
            return date(y, mo, d)
        except ValueError:
            return None
    m = re.search(r"\b(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})\b", t)
    if m and m.group(2).lower() in _MONTHS:
        try:
            return date(int(m.group(3)), _MONTHS[m.group(2).lower()], int(m.group(1)))
        except ValueError:
            return None
    m = re.search(r"\b([A-Za-z]+)\s+(\d{1,2}),?\s+(\d{4})\b", t)
    if m and m.group(1).lower() in _MONTHS:
        try:
            return date(int(m.group(3)), _MONTHS[m.group(1).lower()], int(m.group(2)))
        except ValueError:
            return None
    m = re.search(r"\b([A-Za-z]+)\s+(\d{4})\b", t)
    if m and m.group(1).lower() in _MONTHS:
        return date(int(m.group(2)), _MONTHS[m.group(1).lower()], 1)
    return None


def _extract_dates(title: str, desc: str, now: datetime) -> dict[str, Any]:
    start_raw = None
    start_date = None
    start_precision = None
    start_m = re.search(
        r"\b(?:start(?:ing)?(?:\s+date)?|intake|commenc\w*|beginning)\b[^.]{0,55}?"
        r"(?:(\d{1,2})\s+)?(january|february|march|april|may|june|july|august|september|october|november|december)\s+(\d{4})\b",
        desc, re.I,
    )
    if not start_m:
        start_m = re.search(
            r"\b(january|february|march|april|may|june|july|august|september|october|november|december)\s+(\d{4})\b"
            r"[^.]{0,25}\b(?:start|intake|programme|program)\b", desc, re.I,
        )
        if start_m:
            month_i = _MONTHS[start_m.group(1).lower()]
            year_i = int(start_m.group(2))
            start_raw = start_m.group(0).strip()
            start_date = date(year_i, month_i, 1)
            start_precision = "month"
    else:
        month_i = _MONTHS[start_m.group(2).lower()]
        year_i = int(start_m.group(3))
        day_i = int(start_m.group(1)) if start_m.group(1) else 1
        try:
            start_date = date(year_i, month_i, day_i)
        except ValueError:
            start_date = date(year_i, month_i, 1)
        start_raw = start_m.group(0).strip()
        start_precision = "day" if start_m.group(1) else "month"
    if start_date is None:
        year_m = re.search(
            r"\b(?:start(?:ing)?(?:\s+date)?|intake|commenc\w*|programme|program)\b"
            r"[^.]{0,45}\b(20\d{2})\b", desc, re.I,
        )
        if not year_m:
            year_m = re.search(r"\b(20\d{2})\s+(?:intake|start|graduate programme|programme)\b", desc, re.I)
        if not year_m:
            year_m = re.search(r"\b(20\d{2})\b", title)
        if year_m:
            start_raw = year_m.group(0).strip()
            start_date = date(int(year_m.group(1)), 12, 31)
            start_precision = "year"

    deadline_raw = None
    deadline_date = None
    dl_m = re.search(
        r"\b(?:deadline|closing date|closes|apply by|applications close|applications close on)\b"
        r"[^.\n]{0,40}?", desc, re.I,
    )
    if dl_m:
        tail = desc[dl_m.start():dl_m.start() + 120]
        dm = re.search(r"\b\d{1,2}[./]\d{1,2}[./]\d{2,4}\b|\b\d{1,2}\s+[A-Za-z]+\s+\d{4}\b|\b[A-Za-z]+\s+\d{1,2},?\s+\d{4}\b", tail)
        if dm:
            deadline_date = _parse_date_token(dm.group(0))
            deadline_raw = dm.group(0)
    return {
        "start_raw": start_raw,
        "start_date": start_date.isoformat() if start_date else None,
        "start_precision": start_precision,
        "deadline_raw": deadline_raw,
        "deadline_date": deadline_date.isoformat() if deadline_date else None,
    }


def _entry_signal(title: str, desc: str) -> dict[str, Any]:
    text = f"{title} {desc}"
    entry_hits = sorted({m.group(0).lower() for m in _ENTRY_MARKERS_RE.finditer(text)})
    # Seniority is judged from the advert title / explicit role-level phrasing;
    # "working with senior engineers" inside prose describes colleagues, not the role.
    high_src = title or ""
    high_m = re.search(
        r"\b(?:senior|lead|principal|associate director|director|head of|mid[- ]level|intermediate)\s+"
        r"(?:level\s+|position\s+|role\s+)?(?:role|position)?\b",
        desc[:500], re.I,
    )
    high_hits = sorted({m.group(0).lower() for m in _HIGH_SENIORITY_RE.finditer(high_src)})
    if high_m and not high_hits and re.search(r"\b(?:senior|lead|principal)[- ](?:level|role|position)\b", desc[:500], re.I):
        high_hits = [high_m.group(0).lower()]
    years_low: list[int] = []
    years_high: list[int] = []
    for m in _YEARS_RE.finditer(desc):
        lo = int(m.group(1))
        hi = int(m.group(2)) if m.group(2) else lo
        years_low.append(lo)
        years_high.append(hi)
    required_years = max(years_low) if years_low else None
    required_years_high = max(years_high) if years_high else None
    return {
        "entry_markers": entry_hits[:4],
        "seniority_markers": high_hits[:4],
        "required_years_min": required_years,
        "required_years_max": required_years_high,
    }


def _cv_has_uk_experience(cv_text: str) -> bool:
    low = (cv_text or "").lower()
    if not any(k in low for k in ("ground investigation", "geotechnical", "site investigation", "geology", "borehole")):
        return False
    return bool(re.search(r"\b(?:uk|united kingdom)\b", low))


def _cv_has_degree(cv_text: str, *tokens: str) -> bool:
    low = (cv_text or "").lower()
    return any(t.lower() in low for t in tokens)


async def _gate_location(
    job: dict[str, Any], constraints: dict[str, Any], settings,
    conn, work_mode: str | None, office_days: int | None,
    field_travel: bool, field_gates: dict[str, str],
    home_geo: dict[str, Any] | None, checked_at: str, source_url: str | None,
) -> dict[str, Any]:
    extra = {}
    try:
        extra = json.loads(job.get("extra") or "{}")
    except (TypeError, ValueError):
        extra = {}
    home_location = (
        constraints.get("home_location")
        or (settings.applicant.get("home_location") if settings else None)
        or "home"
    )
    daily = int(constraints.get("daily_commute_miles", settings.daily_commute_miles if settings else 25))
    occasional = int(constraints.get("occasional_commute_miles", settings.occasional_commute_miles if settings else 50))
    max_office_days = int(constraints.get("max_office_days_far", 2))
    home_lat = constraints.get("home_lat")
    home_lon = constraints.get("home_lon")
    if home_lat is None and home_geo:
        home_lat, home_lon = home_geo.get("lat"), home_geo.get("lon")
    job_lat = extra.get("latitude")
    job_lon = extra.get("longitude")
    if job_lat is None or job_lon is None:
        # Stored straight-line distance from a prior verified geocode may be reused.
        if extra.get("distance_miles") is not None and extra.get("distance_type") in ("straight_line", "region_estimate"):
            job_lat = job_lon = None
            stored_dist = float(extra["distance_miles"])
            stored_type = extra.get("distance_type")
        else:
            stored_dist = stored_type = None
            loc_text = job.get("location_text") or ""
            try:
                from . import geo as geo_mod

                g = await geo_mod.geocode(settings, loc_text, conn) if settings and loc_text else None
                if isinstance(g, dict):
                    job_lat, job_lon = g.get("lat"), g.get("lon")
            except Exception:  # noqa: BLE001
                pass
    else:
        stored_dist = stored_type = None
    geocoded_job = (job_lat is not None and job_lon is not None)
    if geocoded_job:
        ev = geo.evaluate_location(
            work_mode=work_mode if work_mode is not None else ("field" if field_travel else None),
            job_lat=job_lat, job_lon=job_lon,
            job_location=job.get("location_text"),
            home_lat=home_lat, home_lon=home_lon,
            home_location=home_location,
            max_commute_miles=int(constraints.get("max_commute_miles", settings.applicant.get("max_commute_miles", 40) if settings else 40)),
            willing_to_relocate=bool(constraints.get("willing_to_relocate", settings.applicant.get("willing_to_relocate", False) if settings else False)),
            relocate_areas=list(constraints.get("relocate_areas") or (settings.applicant.get("relocate_areas") if settings else []) or []),
            location_policy=str(constraints.get("location_policy") or "auto"),
            daily_commute_miles=daily,
            occasional_commute_miles=occasional,
            office_days_per_week=office_days,
            max_office_days_far=max_office_days,
        )
    else:
        # No coordinates: try region hint; otherwise unknown (never guess ok).
        dist_hint = geo.region_distance_hint(job.get("location_text") or "", [home_location])
        if work_mode == "remote":
            ev = {"work_mode": "remote", "distance_miles": None, "distance_type": None,
                  "office_days_per_week": office_days, "expenses_paid": None,
                  "location_status": "ok", "reason": "remote — distance irrelevant"}
        elif dist_hint is not None:
            ev = geo.evaluate_location(
                work_mode=work_mode if work_mode is not None else ("field" if field_travel else None),
                job_lat=None, job_lon=None, job_location=job.get("location_text"),
                home_lat=None, home_lon=None, home_location=home_location,
                max_commute_miles=int(constraints.get("max_commute_miles", settings.applicant.get("max_commute_miles", 40) if settings else 40)),
                willing_to_relocate=bool(constraints.get("willing_to_relocate", False)),
                relocate_areas=[], location_policy=str(constraints.get("location_policy") or "auto"),
                daily_commute_miles=daily, occasional_commute_miles=occasional,
                office_days_per_week=office_days, max_office_days_far=max_office_days,
            )
        elif work_mode == "remote":
            ev = {"location_status": "ok", "reason": "remote — distance irrelevant"}
        else:
            return _gate(
                "location_commute", UNKNOWN,
                f"Could not verify distance from {home_location} to {job.get('location_text') or 'unknown location'}; confirm actual office location and commute",
                source=source_url, checked_at=checked_at,
                facts={"work_mode": work_mode, "office_days_per_week": office_days},
            )

    distance = ev.get("distance_miles")
    dist_type = ev.get("distance_type")
    if work_mode == "remote":
        return _gate(
            "location_commute", MATCH, f"Remote role — location/commute condition satisfied ({ev.get('reason')})",
            source=source_url, checked_at=checked_at,
            facts={"work_mode": "remote", "distance_miles": distance, "distance_type": dist_type},
        )
    if field_travel and constraints.get("field_min_salary") is not None:
        status = "match" if all(v == MATCH for v in field_gates.values() if v) else (
            "fail" if any(v == FAIL for v in field_gates.values()) else UNKNOWN
        )
        if status == "match":
            return _gate(
                "location_commute", MATCH,
                f"Field/travel role allowed: salary > threshold and expenses verified ({distance or 'distance'} mi from {home_location})",
                source=source_url, checked_at=checked_at,
                facts={"work_mode": work_mode or "field", "distance_miles": distance, "distance_type": dist_type},
            )
        if status == "fail":
            return _gate(
                "location_commute", FAIL,
                f"Field/travel role {distance or '?'} mi from {home_location} does not meet the required pay/expenses condition",
                source=source_url, checked_at=checked_at,
                facts={"work_mode": work_mode or "field", "distance_miles": distance, "distance_type": dist_type},
            )
        return _gate(
            "location_commute", UNKNOWN,
            f"Field/travel role {distance or '?'} mi from {home_location}: confirm strict >£{constraints.get('field_min_salary'):,} salary and paid travel expenses",
            source=source_url, checked_at=checked_at,
            facts={"work_mode": work_mode or "field", "distance_miles": distance, "distance_type": dist_type},
        )
    status = ev.get("location_status")
    reason = ev.get("reason") or ""
    facts = {
        "work_mode": ev.get("work_mode", work_mode),
        "distance_miles": distance,
        "distance_type": dist_type,
        "office_days_per_week": office_days,
        "max_office_days_far": max_office_days,
        "daily_commute_miles": daily,
        "occasional_commute_miles": occasional,
    }
    if status == "ok":
        return _gate("location_commute", MATCH, reason or f"Within commute limits from {home_location}", source=source_url, checked_at=checked_at, facts=facts)
    if status == "mismatch":
        return _gate("location_commute", FAIL, reason or "Outside commute limits and not remote", source=source_url, checked_at=checked_at, facts=facts)
    # caution / unknown -> clarify with a concrete question
    if work_mode == "hybrid" and office_days is None:
        reason = f"Hybrid role {distance or '?'} mi from {home_location}: office days/week not stated — confirm 1-{max_office_days} office days"
    elif work_mode is None and distance is not None and distance > daily:
        reason = f"{distance} mi from {home_location}, work mode/office days unknown — confirm remote/hybrid and office days"
    return _gate("location_commute", UNKNOWN, reason or "Location/work mode needs clarification", source=source_url, checked_at=checked_at, facts=facts)


def _evaluate_requirements(
    desc: str, cv_text: str, is_full: bool, source_url: str | None, checked_at: str,
    entry_facts: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    if not is_full:
        req_obj = {
            "status": UNKNOWN,
            "hard": [],
            "met": [],
            "unmet": [],
            "uncertain": [],
            "reason": "Full job description not loaded (short excerpt/stub) — call fetch_job_description first",
        }
        return _gate(
            "requirements", UNKNOWN,
            "Full JD not loaded (short excerpt/stub) — cannot verify mandatory requirements; call fetch_job_description",
            source=source_url, checked_at=checked_at,
            facts={"description_length": len(desc)},
        ), req_obj

    reqs = req_mod.extract_requirements(desc)
    matched = req_mod.match_requirements(reqs, cv_text)
    hard_values = [r["value"] for r in (reqs.get("hard") or [])]
    met_values = [r["value"] for r in (matched.get("met") or [])]
    unmet_values = [r["value"] for r in (matched.get("unmet") or [])]
    uncertain_values = [r["value"] for r in (matched.get("uncertain") or [])]
    extra_unknowns: list[str] = []

    # Mandatory UK experience phrase (appears in geology/ground investigation ads)
    uk_m = _UK_EXP_RE.search(desc)
    if uk_m:
        ctx = desc[max(0, uk_m.start() - 90):uk_m.end() + 90].lower()
        desirable_only = bool(re.search(r"\b(desirable|preferred|advantageous|nice to have|beneficial)\b", ctx)) and not bool(
            re.search(r"\b(essential|required|must have|mandatory)\b", ctx)
        )
        if not desirable_only:
            if _cv_has_uk_experience(cv_text):
                met_values.append(uk_m.group(0))
            else:
                extra_unknowns.append("UK ground investigation experience required but not evidenced in the selected CV")

    # Explicit years-of-experience requirement (kept as unknown unless proven)
    if entry_facts.get("required_years_min"):
        yrs = entry_facts["required_years_min"]
        if yrs >= 3 and cv_text and not re.search(rf"\b(?:{yrs - 1}|{yrs}|{yrs + 1})\+?\s*years", cv_text.lower()):
            extra_unknowns.append(f"{yrs}+ years experience required — verify candidate's relevant years")
        elif yrs >= 3:
            extra_unknowns.append(f"{yrs}+ years experience required — confirm relevance to the advertised level")

    if matched["status"] == "gap" or unmet_values:
        reason = "CV lacks mandatory requirement(s): " + "; ".join(v[:80] for v in unmet_values[:4])
        status = FAIL
    elif not hard_values and not met_values:
        status = UNKNOWN
        reason = "No explicit hard requirements parsed from full JD — review essential criteria manually"
    elif matched["status"] == "unknown" or uncertain_values or extra_unknowns:
        status = UNKNOWN
        parts = [v[:80] for v in (uncertain_values + extra_unknowns)[:4]]
        reason = "Mandatory requirements not fully verified: " + ("; ".join(parts) if parts else "ambiguous/eligibility criteria")
    elif matched["status"] == "match":
        status = MATCH
        reason = "Mandatory requirements verified in CV: " + "; ".join(v[:60] for v in (met_values or hard_values)[:4])
    else:
        status = UNKNOWN
        reason = "Requirements status unknown"

    req_obj = {
        "status": status,
        "hard": [v[:100] for v in hard_values[:8]],
        "met": [v[:100] for v in met_values[:8]],
        "unmet": [v[:100] for v in unmet_values[:8]],
        "uncertain": [v[:100] for v in (uncertain_values + extra_unknowns)[:8]],
        "reason": reason,
    }
    return _gate("requirements", status, reason, source=source_url, checked_at=checked_at, facts={
        "hard_count": len(hard_values), "unmet": req_obj["unmet"], "uncertain": req_obj["uncertain"],
    }), req_obj


async def evaluate_job(
    conn,
    settings,
    job: dict[str, Any],
    constraints: dict[str, Any] | None,
    cv_text: str,
    *,
    cv_id: str | None = None,
    cv_filename: str | None = None,
    search_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate one job with strict hard gates; return compact card + group."""
    constraints = dict(constraints or {})
    extra = {}
    try:
        extra = json.loads(job.get("extra") or "{}")
    except (TypeError, ValueError):
        extra = {}
    now = datetime.now(tz=UTC)
    checked_at = now_iso()
    source_url = job.get("apply_url") or job.get("url")
    jid = job["id"]
    desc = clean_description(job.get("description"))
    is_full = len(desc) >= _FULL_DESC_MIN and not req_mod.is_stub_or_cookie_text(desc)
    gates: list[dict[str, Any]] = []

    # --- recomputed work mode / office days / salary / dates ----------------
    work_mode = geo.classify_work_mode(job.get("title"), desc) or None
    office_days = geo.extract_office_days(desc)
    expenses_paid = geo.has_paid_expenses(desc)
    salary = _extract_salary(job, desc)
    dates = _extract_dates(job.get("title") or "", desc, now)
    entry_facts = _entry_signal(job.get("title") or "", desc)
    field_travel = bool(
        work_mode == "field"
        or (
            work_mode not in ("on_site", "remote", "hybrid")
            and re.search(
                r"\b(nationwide travel|travel nationwide|travel(?:ling)? (?:across|throughout) (?:the )?uk|"
                r"uk[- ]wide travel|field[- ]based|fieldwork|overnight stays?|working away)\b",
                desc, re.I,
            )
        )
    )

    # --- 1. vacancy open -----------------------------------------------------
    closed_marker = bool(_CLOSED_RE.search(desc))
    vacancy_closed = extra.get("vacancy_closed")
    closed_checked_at = extra.get("closed_checked_at")
    if vacancy_closed is True or closed_marker:
        gates.append(_gate(
            "vacancy_open", FAIL,
            "Vacancy is closed/filled" if vacancy_closed is True else f"Page says: {_clip(_CLOSED_RE.search(desc).group(0), 60)}",
            source=source_url, checked_at=closed_checked_at or checked_at,
            facts={"vacancy_closed": True, "closed_checked_at": closed_checked_at},
        ))
        vacancy_status = FAIL
    elif vacancy_closed is False and _fresh(closed_checked_at, 14):
        gates.append(_gate(
            "vacancy_open", MATCH,
            f"Verified open on {str(closed_checked_at)[:10]} (closed check completed)",
            source=source_url, checked_at=closed_checked_at,
            facts={"vacancy_closed": False, "closed_checked_at": closed_checked_at},
        ))
        vacancy_status = MATCH
    else:
        reason = (
            "Open-status check is stale (>14 days) — re-check the live advert"
            if closed_checked_at else "Vacancy open/closed status not verified — check live advert"
        )
        gates.append(_gate(
            "vacancy_open", UNKNOWN, reason,
            source=source_url, checked_at=checked_at,
            facts={"vacancy_closed": vacancy_closed, "closed_checked_at": closed_checked_at},
        ))
        vacancy_status = UNKNOWN

    # --- 2. history / prior application -------------------------------------
    cat = await db.find_applications_categorized(conn, job_id=jid, url=source_url,
                                                 title=job.get("title"), company=job.get("company"),
                                                 source=job.get("source"))
    confirmed = cat.get("confirmed") or []
    evidence_matches = cat.get("evidence") or []
    all_matches = confirmed + evidence_matches
    positives = ("submitted", "interview", "offer")
    drafts = ("planned", "applying")
    prior_positive = [m for m in all_matches if (m.get("status") or "") in positives]
    prior_draft = [m for m in all_matches if (m.get("status") or "") in drafts]
    prior_other = [m for m in all_matches if m not in prior_positive and m not in prior_draft]
    history_status = "none"
    if prior_positive:
        first = prior_positive[0]
        history_status = "already_applied"
        gates.append(_gate(
            "already_applied", FAIL,
            f"Prior application on record: {first.get('id')} status={first.get('status')} "
            f"(match={first.get('match_reason')}, id={first.get('job_id')})",
            source=source_url, checked_at=first.get("submitted_at") or first.get("updated_at") or checked_at,
            facts={"application_id": first.get("id"), "status": first.get("status"),
                   "match_reason": first.get("match_reason"), "evidence_source": first.get("evidence_source")},
        ))
    elif prior_draft:
        first = prior_draft[0]
        history_status = "application_in_progress"
        gates.append(_gate(
            "already_applied", FAIL,
            f"Application already in progress: {first.get('id')} status={first.get('status')} — do not start another",
            source=source_url, checked_at=first.get("updated_at") or checked_at,
            facts={"application_id": first.get("id"), "status": first.get("status")},
        ))
    else:
        note = ""
        if prior_other:
            note = " (earlier failed/withdrawn attempt: " + ", ".join(
                f"{m.get('id')}:{m.get('status')}" for m in prior_other[:2]
            ) + ")"
            history_status = "prior_failed_or_withdrawn"
        gates.append(_gate(
            "already_applied", MATCH, "No active prior application on record" + note,
            source="db:applications", checked_at=checked_at,
            facts={"prior_attempts": len(prior_other)},
        ))

    # --- 3. requirements -----------------------------------------------------
    req_gate, req_obj = _evaluate_requirements(
        desc, cv_text, is_full, source_url, checked_at, entry_facts,
    )
    gates.append(req_gate)

    # --- 4. entry threshold / mandatory requirements level -------------------
    if constraints.get("entry_level"):
        if entry_facts["seniority_markers"]:
            status = FAIL
            reason = "Seniority/level marker not compatible with low entry threshold: " + ", ".join(entry_facts["seniority_markers"][:3])
        elif (entry_facts.get("required_years_min") or 0) >= 3:
            status = FAIL
            reason = f"Requires {entry_facts['required_years_min']}+ years experience (not a low-entry threshold)"
        elif entry_facts["entry_markers"]:
            status = MATCH
            reason = "Explicit entry-level signal: " + ", ".join(entry_facts["entry_markers"][:3])
        elif (entry_facts.get("required_years_min") or 0) in (1, 2):
            status = UNKNOWN
            reason = f"Requires {entry_facts['required_years_min']}–{entry_facts.get('required_years_max') or entry_facts['required_years_min']} years experience — confirm whether minimal experience is acceptable"
        else:
            status = UNKNOWN
            reason = "Experience threshold not explicitly entry-level — confirm whether low/minimal experience is accepted"
        gates.append(_gate("entry_level", status, reason, source=source_url, checked_at=checked_at,
                           facts=entry_facts))

    # --- 5. direct employer vs agency ---------------------------------------
    posted_by, posted_reason, posted_conf = seller.classify_detailed(
        job.get("company"), desc, extra.get("recruiter"), source_url,
    )
    if constraints.get("direct_employer_only") or constraints.get("exclude_agencies"):
        if posted_by == "agency":
            gates.append(_gate(
                "direct_employer", FAIL, f"Posting is an agency/recruiter: {posted_reason}",
                source=source_url, checked_at=checked_at,
                facts={"posted_by": posted_by, "confidence": posted_conf},
            ))
        elif posted_by == "employer" and posted_conf == "confirmed":
            gates.append(_gate(
                "direct_employer", MATCH, f"Direct employer confirmed: {posted_reason}",
                source=source_url, checked_at=checked_at,
                facts={"posted_by": posted_by, "confidence": posted_conf},
            ))
        else:
            gates.append(_gate(
                "direct_employer", UNKNOWN,
                f"Direct employer not verified on this advert ({posted_reason}) — check employer careers page/ATS",
                source=source_url, checked_at=checked_at,
                facts={"posted_by": posted_by, "confidence": posted_conf},
            ))

    # --- 6. salary / field pay + expenses -----------------------------------
    field_gate_status: dict[str, str] = {}
    if field_travel and constraints.get("field_min_salary") is not None:
        threshold = int(constraints["field_min_salary"])
        src = salary["source"]
        annual = salary["annual_min"]
        if src == "aggregator_estimate":
            status = UNKNOWN
            if annual:
                reason = (
                    f"Only aggregator salary estimate (£{annual:,}) is available; it does not prove "
                    f"the required >£{threshold:,} employer-stated salary"
                )
            else:
                reason = f"Only aggregator salary estimate available — does not prove >£{threshold:,} employer salary"
        elif src == "advertised" and annual is not None:
            strict_gt = constraints.get("field_strict_gt", True)
            ok_salary = annual > threshold if strict_gt else annual >= threshold
            if ok_salary:
                status = MATCH
                op = ">" if strict_gt else ">="
                reason = f"Employer/advertised salary £{annual:,} meets {op}£{threshold:,} ({salary['evidence']})"
            else:
                status = FAIL
                op = ">" if strict_gt else ">="
                reason = f"Employer/advertised salary £{annual:,} is below required {op}£{threshold:,} ({salary['evidence']})"
        else:
            status = UNKNOWN
            reason = f"Field/travel role salary is not stated as a number — confirm employer-stated pay exceeds £{threshold:,}"
        field_gate_status["field_salary"] = status
        gates.append(_gate("field_salary", status, reason, source=source_url, checked_at=checked_at,
                           facts={"salary": salary, "threshold": threshold, "strict_gt": bool(constraints.get("field_strict_gt", True))}))

        if constraints.get("field_requires_expenses"):
            if expenses_paid is True:
                field_gate_status["field_expenses"] = MATCH
                gates.append(_gate(
                    "field_expenses", MATCH,
                    "Paid travel expenses/subsistence explicitly stated: " + _clip(geo.EXPENSES_PAT.search(desc).group(0), 80),
                    source=source_url, checked_at=checked_at,
                ))
            else:
                field_gate_status["field_expenses"] = UNKNOWN
                gates.append(_gate(
                    "field_expenses", UNKNOWN,
                    "Paid travel expenses/subsistence not stated — confirm before applying (field travel condition)",
                    source=source_url, checked_at=checked_at,
                ))
    elif constraints.get("min_salary") is not None and not field_travel:
        threshold = int(constraints["min_salary"])
        strict_gt = bool(constraints.get("salary_strict_gt", False))
        src = salary["source"]
        annual = salary["annual_min"]
        if src == "aggregator_estimate":
            status = UNKNOWN
            reason = f"Only aggregator salary estimate available (£{annual:,}) — does not prove £{threshold:,}+" if annual else f"Only aggregator salary estimate — does not prove £{threshold:,}+"
        elif src == "advertised" and annual is not None:
            ok_salary = annual > threshold if strict_gt else annual >= threshold
            status = MATCH if ok_salary else FAIL
            op = ">" if strict_gt else ">="
            reason = f"Advertised salary £{annual:,} {'meets' if ok_salary else 'is below'} required {op}£{threshold:,}"
        else:
            status = UNKNOWN
            reason = f"Salary not stated as a number — confirm it meets £{threshold:,} ({'strictly' if strict_gt else 'at least'})"
        gates.append(_gate("salary", status, reason, source=source_url, checked_at=checked_at,
                           facts={"salary": salary, "threshold": threshold}))

    # --- 7. location / office days / field travel condition -----------------
    home_geo = None
    if not constraints.get("ignore_location"):
        loc_constrained = bool(
            constraints.get("home_location") or constraints.get("home_lat") is not None
            or constraints.get("location_policy") or settings is not None
        )
        if loc_constrained:
            if constraints.get("home_lat") is None and settings is not None:
                try:
                    from . import geo as geo_mod
                    home_geo = await geo_mod.home_geo(settings, conn)
                except Exception:  # noqa: BLE001
                    home_geo = None
            gate = await _gate_location(
                job, constraints, settings, conn, work_mode, office_days,
                field_travel, field_gate_status, home_geo, checked_at, source_url,
            )
            gates.append(gate)

    # --- 8. start date vs availability --------------------------------------
    avail_from_raw = constraints.get("available_from")
    max_start_months = constraints.get("max_start_months") or constraints.get("start_within_months")
    if avail_from_raw or max_start_months:
        base_date = _parse_date_token(str(avail_from_raw)) if avail_from_raw else now.date()
        max_months = int(max_start_months or 0)
        limit_date = None
        if base_date and max_months:
            # month arithmetic without dateutil
            y = base_date.year + (base_date.month - 1 + max_months) // 12
            mo = (base_date.month - 1 + max_months) % 12 + 1
            limit_date = date(y, mo, min(base_date.day, 28))
        if dates["start_date"]:
            sd = date.fromisoformat(dates["start_date"])
            if limit_date and sd > limit_date:
                gates.append(_gate(
                    "start_date", FAIL,
                    f"Role starts {dates['start_raw'] or dates['start_date']} ({dates['start_precision']}), after availability window ending {limit_date.isoformat()}",
                    source=source_url, checked_at=checked_at,
                    facts={"start_date": dates["start_date"], "limit_date": limit_date.isoformat(), "deadline": dates["deadline_date"]},
                ))
            else:
                gates.append(_gate(
                    "start_date", MATCH,
                    f"Start date {dates['start_raw'] or dates['start_date']} fits availability window"
                    + (f"; application deadline {dates['deadline_date']}" if dates["deadline_date"] else ""),
                    source=source_url, checked_at=checked_at,
                    facts={"start_date": dates["start_date"], "limit_date": limit_date.isoformat() if limit_date else None, "deadline": dates["deadline_date"]},
                ))
        else:
            gates.append(_gate(
                "start_date", UNKNOWN,
                f"Start date not stated — confirm it fits availability"
                + (f" (deadline {dates['deadline_date']})" if dates["deadline_date"] else ""),
                source=source_url, checked_at=checked_at,
                facts={"start_date": None, "limit_date": limit_date.isoformat() if limit_date else None, "deadline": dates["deadline_date"]},
            ))

    # --- 9. training ad guard ------------------------------------------------
    if extra.get("training_offer") or _TRAINING_RE.search(desc):
        gates.append(_gate(
            "not_training_ad", FAIL, "Paid training/course advert rather than a real job",
            source=source_url, checked_at=checked_at,
        ))

    # --- grouping ------------------------------------------------------------
    failed = [g for g in gates if g["status"] == FAIL]
    unknowns = [g for g in gates if g["status"] == UNKNOWN]
    if failed:
        group = "excluded"
    elif unknowns:
        group = "needs_clarification"
    else:
        group = "suitable_now"

    questions = []
    for g in unknowns:
        gate = g["gate"]
        if gate == "vacancy_open":
            questions.append("Confirm the vacancy is still open on the live advert")
        elif gate == "requirements":
            questions.append(f"Confirm mandatory requirements: {g['reason']}")
        elif gate == "entry_level":
            questions.append(f"Confirm experience level accepted: {g['reason']}")
        elif gate == "direct_employer":
            questions.append("Confirm on the employer careers page/ATS that this is a direct employer, not an agency")
        elif gate == "location_commute":
            questions.append(f"Confirm location/office frequency: {g['reason']}")
        elif gate == "field_salary":
            questions.append(f"Confirm employer-stated salary: {g['reason']}")
        elif gate == "field_expenses":
            questions.append("Confirm paid travel expenses/subsistence are provided")
        elif gate == "salary":
            questions.append(f"Confirm salary: {g['reason']}")
        elif gate == "start_date":
            questions.append(f"Confirm start date vs your availability: {g['reason']}")
        else:
            questions.append(g["reason"])

    # --- ranking reasons (no false numeric precision) ------------------------
    points = 0
    rank_reasons: list[str] = []
    gate_by = {g["gate"]: g["status"] for g in gates}
    if gate_by.get("requirements") == MATCH:
        points += 3
        rank_reasons.append("CV/qualification requirements verified matched")
    if gate_by.get("entry_level") == MATCH:
        points += 2
        rank_reasons.append("explicit entry-level/low-threshold signal")
    if gate_by.get("direct_employer") == MATCH:
        points += 2
        rank_reasons.append("direct employer confirmed on the advert")
    if gate_by.get("location_commute") == MATCH:
        points += 2
        rank_reasons.append("location/office-days condition verified")
    if gate_by.get("field_salary") == MATCH or gate_by.get("salary") == MATCH:
        points += 1
        rank_reasons.append("salary condition verified")
    if gate_by.get("already_applied") == MATCH:
        points += 1
        rank_reasons.append("no active prior application")
    if gate_by.get("vacancy_open") == MATCH:
        points += 1
        rank_reasons.append("vacancy recently verified open")
    posted = parse_dt(job.get("posted_at")) or parse_dt(job.get("last_seen"))
    if posted is not None:
        if posted.tzinfo is None:
            posted = posted.replace(tzinfo=UTC)
        if (now - posted).days <= 14:
            points += 1
            rank_reasons.append("posted/re-seen within 14 days")

    search_context = search_context or {}
    first_seen = job.get("first_seen")
    is_new_in_search = search_context.get("is_new")
    seen_before = bool(search_context.get("seen_before") is True or is_new_in_search is False)
    # A job is only "new" when the current search run marked it new; an earlier
    # found/re-found vacancy stays seen_before even if re-imported.
    if is_new_in_search is None:
        is_new_in_search = False
        seen_before = bool(first_seen and job.get("last_seen") and first_seen < job.get("last_seen"))

    card: dict[str, Any] = {
        "job_id": jid,
        "title": job.get("title"),
        "company": job.get("company"),
        "url": source_url,
        "apply_url": job.get("apply_url"),
        "source": job.get("source"),
        "location_text": job.get("location_text"),
        "work_mode": work_mode,
        "office_days_per_week": office_days,
        "expenses_paid": expenses_paid,
        "salary_raw": salary["raw"],
        "salary_min": salary["min"],
        "salary_max": salary["max"],
        "salary_period": salary["period"],
        "salary_annual_min": salary["annual_min"],
        "salary_annual_max": salary["annual_max"],
        "salary_source": salary["source"],
        "salary_evidence": salary["evidence"],
        "requirements_status": req_obj["status"],
        "requirements": req_obj,
        "posted_at": job.get("posted_at"),
        "start_date": dates["start_date"],
        "start_raw": dates["start_raw"],
        "application_deadline": dates["deadline_date"],
        "first_seen": first_seen,
        "last_seen": job.get("last_seen"),
        "is_new_in_search": bool(is_new_in_search),
        "seen_before": bool(seen_before),
        "posted_by": posted_by,
        "posted_by_confidence": posted_conf,
        "posted_by_reason": posted_reason,
        "history_status": history_status,
        "history_matches": [
            {"id": m.get("id"), "job_id": m.get("job_id"), "status": m.get("status"),
             "match_reason": m.get("match_reason"), "evidence_source": m.get("evidence_source")}
            for m in all_matches[:3]
        ],
        "group": group,
        "rank_points_components": rank_reasons,
        "rank_reasons": rank_reasons,
        "gates": gates,
        "unknowns": [g["reason"] for g in unknowns],
        "questions": questions,
        "excluded_reasons": [f"{g['gate']}: {g['reason']}" for g in failed],
        "description_loaded": is_full,
        "description_length": len(desc),
        "cv_id": cv_id,
        "cv_filename": cv_filename,
        "provenance": {
            "url": source_url,
            "checked_at": checked_at,
            "source_date": job.get("posted_at") or job.get("last_seen"),
            "description_chars": len(desc),
        },
    }
    return {"_points": points, "card": card}


def rank_and_group(evaluated: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Rank within each group deterministically (points then fewer unknowns)."""
    groups: dict[str, list[dict[str, Any]]] = {
        "suitable_now": [], "needs_clarification": [], "excluded": [],
    }
    for item in evaluated:
        card = item["card"]
        card["_points"] = item.get("_points", 0)
        groups.setdefault(card["group"], []).append(card)
    for name, items in groups.items():
        if name == "suitable_now":
            items.sort(key=lambda c: (-c["_points"], c["title"] or ""))
        elif name == "needs_clarification":
            items.sort(key=lambda c: (len(c["unknowns"]), -c["_points"], c["title"] or ""))
        else:
            items.sort(key=lambda c: (-c["_points"], c["title"] or ""))
        for i, card in enumerate(items, 1):
            card["rank"] = i
            card.pop("_points", None)
    return groups
