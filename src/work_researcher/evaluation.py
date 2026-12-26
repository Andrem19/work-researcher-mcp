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

from . import evidence_match as evidence_mod
from . import geo
from . import persistence as db
from . import requirements as req_mod
from . import selection as selection_mod
from . import seller
from .textutils import (
    annualise, clean, currency_code, detect_currency, is_salary_estimate_text,
    now_iso, parse_dt, parse_salary,
)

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
_CUR_TOKEN = (
    r"(?:(?:US|CA|AU|NZ|SG|HK|C|A|S)\$|£|€|\$|\b(?:GBP|USD|EUR|CAD|AUD|NZD|SGD|HKD|"
    r"CHF|NOK|SEK|DKK|AED|SAR|QAR|KWD|OMR|BHD|INR|JPY|CNY|ZAR|PLN)\b)"
)
_SALARY_DESC_RE = re.compile(
    rf"(?P<cur>{_CUR_TOKEN})\s*(?P<lo>[0-9][0-9,]*(?:\.\d+)?)\s*(?P<lok>[kK])?"
    rf"(?:\s*(?:-|–|to)\s*(?:(?P<cur2>{_CUR_TOKEN})\s*)?"
    r"(?P<hi>[0-9][0-9,]*(?:\.\d+)?)\s*(?P<hik>[kK])?)?",
    re.I,
)

_CLOSED_RE = re.compile(
    r"\b(no longer accepting|can no longer apply|vacancy has been closed|"
    r"position has been filled|closing date has passed|this job has expired|"
    r"applications? (?:are )?closed|role (?:is )?closed)\b",
    re.I,
)

_TRAINING_RE = re.compile(
    r"\b(training course|course fee|pay for (?:your |the )?training|"
    r"guaranteed job (?:after|upon)|funded training(?:\s+course)?|"
    r"learn to drive with|paid training programme fee|"
    r"bootcamp (?:fee|cost|price|payment plan))\b",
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
    r"UK\s+(?:ground\s+investigation|GI|geotechnical|site\s+investigation|geological)?"
    r"(?:\s+(?:site|field|industry|practical|relevant))?\s*experience\b|"
    r"\bexperience\s+(?:of\s+)?(?:working\s+)?in\s+the\s+UK\b|"
    r"\bUK\s+experience\b",
    re.I,
)


def _clip(text: str | None, limit: int = 260) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()[:limit]


def clean_description(text: str | None) -> str:
    """Strip aggregator/LinkedIn nav junk while preserving real JD prose."""
    raw = (text or "").strip()
    if not raw:
        return ""
    marker = raw.lower().find("back to last search")
    if marker >= 0:
        raw = raw[marker + len("back to last search"):]
    low = raw.lower()
    linkedin_like = any(k in low for k in (
        "promoted by hirer", "responses managed off linkedin", "clicked apply",
        "use ai to assess how you fit", "easy apply", "requirements added by the job poster",
    ))
    if linkedin_like:
        m = re.search(r"[Aa]bout\s+(?:[Tt]he\s+)?(?:[Jj]ob|[Rr]ole)(?![a-z])", raw)
        if m and m.start() < 7000:
            raw = raw[m.start():]
        # Drop LinkedIn related-jobs / insights chrome after the real posting.
        tails = [
            r"set alert for similar jobs", r"unlock hiring insights",
            r"similar jobs\s+[A-Z]",
        ]
        cut_at = None
        for pat in tails:
            mm = re.search(pat, raw, re.I)
            if mm and (cut_at is None or mm.start() < cut_at):
                cut_at = mm.start()
        mc = re.search(r"about the company.{0,220}?followers", raw, re.I | re.S)
        if mc and (cut_at is None or mc.start() < cut_at):
            cut_at = mc.start()
        if cut_at is not None and cut_at > 300:
            raw = raw[:cut_at]
        raw = re.sub(r"\s*(?:…|\.\.\.)\s*more\s*$", "", raw, flags=re.I)
        raw = re.sub(r"\s*(?:…|\.\.\.)\s*more\b", " ", raw, flags=re.I)
        # LinkedIn job-poster skill requirements are part of the advert; make them a sentence.
        raw = re.sub(
            r"requirements added by the job poster\s*[•·\-:]\s*",
            ". Requirements added by the job poster: ", raw, flags=re.I,
        )
    # Restore boundaries before glued aggregator UI labels (HTML flattening can
    # turn "a yearRelated jobs" or "£43kHybrid" into one word) without altering
    # ordinary prose or technology names.
    raw = re.sub(
        r"(?<=[a-z0-9])(?=(?:Related\s+jobs|Similar\s+jobs|Browse\s+more\s+jobs|"
        r"Report\s+this\s+job|Apply\s+for\s+this\s+job|Add\s+to\s+favourites|"
        r"Save\s+this\s+job|Share\s+Hide\s+Add\s+skills|Hybrid|Remote|On-site|"
        r"Location|Salary|Company|Hours|Full-time|Permanent|Posting\s+date|"
        r"Closing\s+date|Job\s+type|Working\s+pattern)\b)",
        " ", raw,
    )
    # Aggregator keyword/equal-opportunity/cookie trailers are not part of the role advert.
    kw = re.search(r"Keywords\s*:", raw)
    if kw and kw.start() > 300:
        raw = raw[:kw.start()]
    # Related/other jobs, salary widgets, navigation and foreign cards must not
    # contribute skills, locations or money to this vacancy. Strong markers are
    # also detected when HTML flattening removed newlines/bullets between cards;
    # ordinary lower-case prose ("related jobs in the team") is not cut.
    nm = re.search(
        r"(?im)(?:"
        r"(?:related|similar|recommended|other|more)\s+jobs(?=\s*(?:[-:•·]|"
        r"(?-i:[A-Z£0-9])|\s+from\b|\s*$))|"
        r"recommended\s+for\s+you(?=\s*(?:[-:•·]|(?-i:[A-Z£0-9])|\s*$))|"
        r"browse\s+more\s+jobs|report\s+this\s+job|people\s+also\s+viewed|"
        r"you\s+might\s+also\s+like|salary\s+comparison|stats\s+for\s+this\s+job|"
        r"share\s+this\s+job|apply\s+for\s+this\s+job\s+apply\s+for\s+this\s+job|"
        r"get\s+(?:similar\s+)?job\s+alerts?|create\s+job\s+alert|"
        r"jobs\s+you\s+may\s+(?:like|be\s+interested))"
        r"(?=\s*(?:[-:•·]|(?-i:[A-Z£0-9])|\s+from\b|\s*$))?",
        raw,
    )
    if nm and nm.start() > 120:
        raw = raw[:nm.start()]
    # Remove a leading board navigation preamble before the real heading.
    raw = re.sub(
        r"^(?:\s*(?:What\?|Where\?|Search|Advanced|Back\s+to\s+last\s+search|Full\s+job\s+description|"
        r"Back\s+to\s+search\s+results)\b[^\n]{0,20}\s*)+",
        "",
        raw,
        flags=re.I,
    )
    for tail_pat in (
        r"Your\s+choice\s+regarding\s+cookies", r"We\s+use\s+cookies",
        r"Share\s+Hide\s+Add\s+skills", r"Add\s+skills\s+to\s+your\s+profile",
        r"Similar\s+Jobs\s+Easy",
    ):
        tm = re.search(tail_pat, raw, re.I)
        if tm and tm.start() > 300:
            raw = raw[:tm.start()]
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


def _applicant_with_owner_profile(settings) -> dict[str, Any]:
    """Merge confirmed owner-profile standing facts over legacy config values.

    The permanent applicant profile is the authoritative source for current
    confirmations (e.g. available_night_shifts=false, current master's status);
    config.toml remains the legacy fallback. Only matching-relevant keys are
    carried into evaluation so no unrelated personal data leaks into scoring.
    """
    app = dict(getattr(settings, "applicant", {}) or {})
    if settings is None:
        return app
    try:
        from . import applicant_profile as profile_mod

        profile = profile_mod.load_profile(settings)
        if profile.get("exists") and not profile_mod._is_profile_empty(profile):
            vals, _meta = profile_mod.resolved_values(profile, settings=settings)
            for key in (
                "available_night_shifts", "available_weekends", "willing_to_travel",
                "max_travel_percentage", "willing_to_relocate",
                "relocation_requires_employer_assistance", "masters_status",
                "masters_in_progress", "has_masters_degree", "still_in_education",
                "salary_expectation", "own_vehicle",
                "uk_residence_start_year", "uk_residence_years",
                "country_of_residence", "resident_uk_or_european",
                "resident_mainland_china", "right_to_work_uk",
            ):
                val = vals.get(key)
                if val not in (None, "", [], {}):
                    app[key] = val
    except Exception:  # noqa: BLE001 - profile must not break job evaluation
        pass
    return app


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
    provider_was_estimate = extra_source == "aggregator_estimate" or is_salary_estimate_text(raw)
    source = "unknown"
    evidence = ""
    currency = detect_currency(raw) or currency_code(str(extra.get("salary_currency") or "")) or None
    if min_v is None and max_v is None and raw and re.search(r"\d", raw):
        p_min, p_max, p_period = parse_salary(raw)
        if p_min is not None:
            min_v, max_v, period = p_min, p_max, (period or p_period)
    # "Negotiable"/"Competitive"/"Not disclosed" without any digits must stay
    # UNKNOWN — stale derived min/max fields from an old parser are not pay.
    if raw and not re.search(r"\d", raw) and extra_source != "aggregator_estimate" and not is_salary_estimate_text(raw):
        min_v = None
        max_v = None
        period = None
        currency = detect_currency(raw) or None
    if min_v is not None or max_v is not None or raw:
        if extra_source == "aggregator_estimate" or is_salary_estimate_text(raw):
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
    compensation_mentions: dict[str, list[str]] = {
        "bonus": [], "training_budget": [], "benefits": [],
        "travel_compensation": [], "day_rate": [],
    }
    for m in _SALARY_DESC_RE.finditer(desc):
        lo_raw = float(m.group("lo").replace(",", ""))
        if m.group("lok"):
            lo_raw *= 1000
        hi_raw = float(m.group("hi").replace(",", "")) if m.group("hi") else None
        if hi_raw is not None and m.group("hik"):
            hi_raw *= 1000
        before = desc[max(0, m.start() - 70):m.start()].lower()
        after = desc[m.end():m.end() + 70].lower()
        after_immediate = desc[m.end():m.end() + 35]
        ctx = f"{before} {after}"
        if any(x in before for x in (
            "middle half", "other jobs", "similar jobs", "advertised pay for",
            "salary range:",
        )) or re.search(r"\bfrom\s+\d+\s+adverts?\b", after):
            continue
        p = "year"
        # Period must be attached closely to THIS amount; a following sentence
        # such as "Daily expenses ..." must not turn the previous salary into a day rate.
        period_ctx = before[-30:] + " " + after[:25]
        if re.search(r"per\s+day|a\s+day|daily|day\s+rate", period_ctx):
            p = "day"
        elif re.search(r"per\s+hour|an\s+hour|hourly|hour\s+rate", period_ctx):
            p = "hour"
        elif re.search(r"per\s+week|a\s+week|weekly|week\s+rate", period_ctx):
            p = "week"
        elif re.search(r"per\s+month|a\s+month|monthly|month\s+rate", period_ctx):
            p = "month"
        if lo_raw < (50 if p in ("day", "hour") else 300):
            continue
        snippet = _clip(desc[max(0, m.start() - 35):m.end() + 45], 130)
        before_clause = re.split(r"[.;\n]", before)[-1]
        # Separate non-salary money: bonuses, training budgets, benefits,
        # expenses/subsistence and contractor day rates are not base salary.
        if re.search(r"\b(?:bonus|equity|commission)\b", before_clause):
            compensation_mentions["bonus"].append(snippet)
            continue
        if re.search(
            r"\b(?:training|learning|development|personal\s+development)\s+(?:budget|allowance|fund|courses?)\b",
            before_clause + " " + after_immediate.lower(),
        ):
            compensation_mentions["training_budget"].append(snippet)
            continue
        if re.search(r"^\s*(?:project\s+|daily\s+|travel\s+|car\s+|fuel\s+|relocation\s+)?(?:allowance|expenses?|subsistence|accommodation|fuel\s+card|mileage|relocation|bonus|training\s+(?:budget|allowance)|health(?:care)?|pension)\b", after_immediate, re.I):
            if re.search(r"expenses?|allowance|subsistence|accommodation|fuel|mileage|travel|project", after_immediate, re.I):
                compensation_mentions["travel_compensation"].append(snippet)
            elif re.search(r"training|learning|budget", after_immediate, re.I):
                compensation_mentions["training_budget"].append(snippet)
            elif re.search(r"bonus", after_immediate, re.I):
                compensation_mentions["bonus"].append(snippet)
            else:
                compensation_mentions["benefits"].append(snippet)
            continue
        if re.search(r"\b(?:pension|healthcare|health\s+insurance|private\s+medical|life\s+insurance|holiday|annual\s+leave|cycle\s+to\s+work|perkbox|voucher|discount|savings?)\b", before_clause):
            compensation_mentions["benefits"].append(snippet)
            continue
        if re.search(
            r"\b(?:bonus|car\s+allowance|allowance|relocation|referral|sign[- ]?on|discount|savings?|"
            r"training\s+budget|training\s+allowance|expenses?|subsistence|accommodation)\b[^.]{0,20}$",
            before_clause,
        ):
            compensation_mentions["travel_compensation"].append(snippet)
            continue
        is_est = (
            is_salary_estimate_text(before)
            or is_salary_estimate_text(after[:30])
        )
        cur = currency_code(m.group("cur")) or currency_code(m.group("cur2"))
        stated = bool(cur) or any(x in ctx for x in (
            "they state", "salary", "per annum", "a year", "per year",
            "paid", "pay", "£",
        ))
        if not stated:
            continue
        if p == "day":
            compensation_mentions["day_rate"].append(snippet)
        desc_candidates.append({
            "lo": lo_raw, "hi": hi_raw, "period": p, "estimate": is_est,
            "currency": cur,
            "snippet": _clip(desc[max(0, m.start() - 30):m.end() + 40], 120),
        })
    conflict = None
    if desc_candidates:
        non_est = next((c for c in desc_candidates if not c["estimate"]), None)
        est = desc_candidates[0]
        if provider_was_estimate:
            if non_est is not None:
                conflict = {
                    "kind": "salary_source",
                    "provider_source": "aggregator_estimate",
                    "provider_value": min_v,
                    "description_candidate": {
                        "lo": non_est["lo"], "hi": non_est["hi"],
                        "period": non_est["period"], "snippet": non_est["snippet"],
                    },
                    "message": "Provider/aggregator estimate conflicts with an advertised amount stated in the description — re-check the live advert before relying on either figure",
                }
            elif min_v is None:
                chosen = est
                min_v, max_v, period = chosen["lo"], chosen["hi"], chosen["period"]
                currency = chosen.get("currency") or currency
                evidence = f"description estimate text: {est['snippet']}"
            source = "aggregator_estimate"
            if not evidence:
                evidence = f"provider salary estimate: {_clip(raw, 80) or min_v}"
        else:
            # Prefer a non-estimate candidate; otherwise the first estimate.
            chosen = non_est or est
            if source == "unknown":
                min_v, max_v, period = chosen["lo"], chosen["hi"], chosen["period"]
                currency = chosen.get("currency") or currency
                source = "aggregator_estimate" if chosen["estimate"] else "advertised"
                evidence = f"description text: {chosen['snippet']}"
                raw = raw or f"{currency or ''}{int(chosen['lo']):,}" + (
                    f" - {currency or ''}{int(chosen['hi']):,}" if chosen["hi"] else ""
                )
            elif source == "advertised" and chosen.get("currency") and currency and chosen["currency"] != currency:
                conflict = {
                    "kind": "salary_currency",
                    "provider_currency": currency,
                    "provider_value": min_v,
                    "description_candidate": {
                        "lo": chosen["lo"], "hi": chosen["hi"],
                        "period": chosen["period"], "currency": chosen["currency"],
                        "snippet": chosen["snippet"],
                    },
                    "message": f"Provider salary currency {currency} conflicts with description currency {chosen['currency']} — re-check the live advert before relying on either figure",
                }
            # keep provider advertised salary; a description estimate cannot override it

    def _annual_pair(c: dict[str, Any]) -> tuple[float | None, float | None]:
        lo_a = annualise(c["lo"], c.get("period") or "year")
        hi_a = annualise(c["hi"], c.get("period") or "year") if c.get("hi") is not None else lo_a
        return (
            float(lo_a) if lo_a is not None else None,
            float(hi_a if hi_a is not None else lo_a) if (hi_a is not None or lo_a is not None) else None,
        )

    non_est_desc = [
        c for c in desc_candidates
        if not c["estimate"] and c.get("period") != "day"
    ]
    # Conflicting pay statements inside the same advert (e.g. a range
    # £30k–£40k and a separate "up to £35k" cap) must be surfaced, not silently
    # resolved in favour of the higher provider number.
    if not conflict and len(non_est_desc) >= 2:
        pairs = [(c, _annual_pair(c)) for c in non_est_desc]
        caps = [hi for _c, (_lo, hi) in pairs if hi is not None]
        if caps:
            cap_span = max(caps) - min(caps)
            if cap_span > max(1500.0, 0.08 * max(caps)):
                conflict = {
                    "kind": "salary_description",
                    "description_candidates": [
                        {"lo": c["lo"], "hi": c["hi"], "period": c["period"],
                         "snippet": c.get("snippet")}
                        for c in non_est_desc[:4]
                    ],
                    "message": (
                        "Advert description contains conflicting salary figures — "
                        "re-check the live advert before relying on any pay figure"
                    ),
                }
    # A provider range that contradicts an explicit "up to" cap in the advert
    # is also a data conflict requiring primary-source verification.
    if not conflict and source == "advertised" and min_v is not None and non_est_desc:
        prov_lo, prov_hi = _annual_pair({"lo": min_v, "hi": max_v, "period": period or "year"})
        if prov_lo is not None and prov_hi is not None:
            for c in non_est_desc:
                clo, chi = _annual_pair(c)
                if clo is None or chi is None:
                    continue
                if re.search(r"\b(?:up\s+to|maximum(?:\s+of)?|max\.?|capped\s+at)\b", c.get("snippet") or "", re.I):
                    if prov_lo <= chi < prov_hi - max(1000.0, 0.05 * prov_hi):
                        conflict = {
                            "kind": "salary_description_cap",
                            "provider_value": {"min": min_v, "max": max_v, "period": period},
                            "description_candidate": {
                                "lo": c["lo"], "hi": c["hi"], "period": c["period"],
                                "snippet": c.get("snippet"),
                            },
                            "message": (
                                "Provider salary range conflicts with an 'up to' figure stated in the "
                                "advert — re-check the live advert before relying on either figure"
                            ),
                        }
                        break

    annual_min = annualise(min_v, period or "year") if min_v is not None else None
    annual_max = annualise(max_v, period or "year") if max_v is not None else None
    period_l = str(period or "year").lower()
    is_day_rate = period_l == "day"
    base_annual_min = annual_min if period_l not in ("day", "hour") else None
    base_annual_max = annual_max if period_l not in ("day", "hour") else None
    # Equal lower/upper bounds are one fixed amount, not a conflict range.
    fixed_amount = bool(
        min_v is not None and max_v is not None and abs(float(min_v) - float(max_v)) < 0.01
    )
    compensation_breakdown = {
        "base_salary": {
            "confirmed": bool(source in ("advertised", "employer") and base_annual_min is not None and currency == "GBP"),
            "min": min_v if not is_day_rate else None,
            "max": max_v if not is_day_rate else None,
            "period": "day" if is_day_rate else period,
            "currency": currency,
            "fixed_amount": fixed_amount,
            "annual_min": base_annual_min,
            "annual_max": base_annual_max,
            "source": source,
            "evidence": _clip(evidence, 160),
        },
        "day_rate": {
            "present": bool(compensation_mentions.get("day_rate") or (is_day_rate and min_v)),
            "amount_min": min_v if period_l == "day" else None,
            "amount_max": max_v if period_l == "day" else None,
            "currency": currency,
            "annual_equivalent_min": annual_min if period_l == "day" else None,
            "annual_equivalent_max": annual_max if period_l == "day" else None,
            "evidence": (compensation_mentions.get("day_rate") or [evidence])[0],
        },
        "bonus": compensation_mentions.get("bonus") or [],
        "training_budget": compensation_mentions.get("training_budget") or [],
        "benefits": compensation_mentions.get("benefits") or [],
        "travel_compensation": compensation_mentions.get("travel_compensation") or [],
    }
    return {
        "raw": raw or None,
        "min": min_v,
        "max": max_v,
        "period": period,
        "currency": currency,
        "annual_min": int(annual_min) if annual_min else None,
        "annual_max": int(annual_max) if annual_max else None,
        "base_annual_min": int(base_annual_min) if base_annual_min else None,
        "base_annual_max": int(base_annual_max) if base_annual_max else None,
        "base_salary_confirmed": bool(compensation_breakdown["base_salary"]["confirmed"]),
        "is_day_rate": is_day_rate,
        "fixed_amount": fixed_amount,
        "source": source,
        "evidence": _clip(evidence, 160),
        "conflict": conflict,
        "compensation_breakdown": compensation_breakdown,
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


def _clip(text: str | None, limit: int = 260) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()[:limit]


def _sentence_around(text: str, start: int, end: int, pad: int = 120) -> str:
    left = text[max(0, start - pad):start]
    right = text[end:min(len(text), end + pad)]
    cut_l = max(left.rfind("."), left.rfind(";"), left.rfind("\n"))
    if cut_l >= 0:
        left = left[cut_l + 1:]
    cuts_r = [p for p in (right.find("."), right.find(";"), right.find("\n")) if p >= 0]
    if cuts_r:
        right = right[:min(cuts_r)]
    return re.sub(r"\s+", " ", (left + text[start:end] + right)).strip()


_TECHNICAL_DEFAULT_KEYS = frozenset({
    "daily_commute_miles", "occasional_commute_miles", "max_start_months",
    "start_within_months", "max_office_days_far",
})
# Keys the evaluation/evidence/ranking layer actually consumes. Supplying any of
# these through `preferences` must not silently disappear (v0.5.4 regression:
# min_salary/field_min_salary/field_requires_expenses were dropped from
# constraints_used while still visible in constraints_split.preferences).
_SUPPORTED_CONSTRAINT_KEYS = frozenset({
    "available_from", "daily_commute_miles", "direct_employer_only",
    "entry_level", "exclude_agencies", "field_min_salary",
    "field_requires_expenses", "field_strict_gt", "home_lat", "home_location",
    "home_lon", "ignore_location", "location_policy", "max_commute_miles",
    "max_office_days_far", "max_start_months", "min_salary",
    "occasional_commute_miles", "prefer_remote", "relocate_areas",
    "salary_strict_gt", "start_within_months", "willing_to_relocate",
    # Threshold overrides accepted by evaluate_job.
    "excellent_match", "strong_match", "strategic_min_match",
    "strategic_min_opportunity", "low_match_threshold",
    # Optional user-defined secondary ranking weights, applied ONLY after the
    # evidence-based Candidate Match / Opportunity Value / hard gates are computed.
    "user_ranking_weights",
})
_PREFERENCE_EFFECTIVE_KEYS = _SUPPORTED_CONSTRAINT_KEYS


def normalize_constraints(constraints: dict[str, Any] | None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Separate mandatory user constraints, preferences and defaults.

    Nested form:
      {"mandatory": {...}, "preferences": {...}, "defaults": {...}}
    Flat legacy keys remain accepted as explicit mandatory constraints.
    Technical defaults (commute caps / 3-month start window) are recorded but
    never imposed as hard limits when supplied only in the defaults layer.
    Every supported preference key is passed through to the evaluator (so
    constraints_used reflects it honestly); unsupported keys are reported in
    meta['ignored'] / meta['ignored_preferences'] instead of being silently lost.
    """
    raw = dict(constraints or {})
    structured = any(
        isinstance(raw.get(k), dict)
        for k in ("mandatory", "user_constraints", "hard_constraints",
                  "preferences", "preferred", "soft", "defaults", "technical_defaults")
    )
    mandatory: dict[str, Any] = {}
    preferences: dict[str, Any] = {}
    defaults: dict[str, Any] = {}
    for k in ("mandatory", "user_constraints", "hard_constraints", "requirements"):
        v = raw.pop(k, None)
        if isinstance(v, dict):
            mandatory.update(v)
    for k in ("preferences", "preferred", "preference", "soft"):
        v = raw.pop(k, None)
        if isinstance(v, dict):
            preferences.update(v)
    for k in ("defaults", "technical_defaults"):
        v = raw.pop(k, None)
        if isinstance(v, dict):
            defaults.update(v)
    # Remaining flat keys are explicit user constraints (backward compatible).
    explicit = raw
    pref_effective = {k: v for k, v in preferences.items() if k in _PREFERENCE_EFFECTIVE_KEYS}
    default_effective = {
        k: v for k, v in defaults.items()
        if k not in _TECHNICAL_DEFAULT_KEYS and k in _SUPPORTED_CONSTRAINT_KEYS
    }
    ignored_defaults = {k: v for k, v in defaults.items() if k in _TECHNICAL_DEFAULT_KEYS}
    mandatory_supported = {k: v for k, v in mandatory.items() if k in _SUPPORTED_CONSTRAINT_KEYS}
    explicit_supported = {k: v for k, v in explicit.items() if k in _SUPPORTED_CONSTRAINT_KEYS}
    mandatory_all = {**mandatory_supported, **explicit_supported}
    ignored: list[str] = sorted(set(mandatory) - set(_SUPPORTED_CONSTRAINT_KEYS))
    ignored_preferences: list[str] = sorted(set(preferences) - set(_SUPPORTED_CONSTRAINT_KEYS))
    ignored_defaults_unsupported: list[str] = sorted(
        set(defaults) - set(_SUPPORTED_CONSTRAINT_KEYS) - set(_TECHNICAL_DEFAULT_KEYS)
    )
    effective = {**default_effective, **pref_effective, **mandatory_all}
    effective_from: dict[str, str] = {}
    for k in defaults:
        if k in default_effective:
            effective_from[k] = "defaults"
    for k in preferences:
        if k in pref_effective:
            effective_from[k] = "preferences"
    for k in mandatory:
        if k in mandatory_supported:
            effective_from[k] = "mandatory"
    for k in explicit:
        if k in explicit_supported:
            effective_from[k] = "explicit"
    meta = {
        "structured": structured,
        "mandatory": mandatory_all,
        "preferences": preferences,
        "defaults": defaults,
        "technical_defaults_ignored": ignored_defaults,
        "effective_from": effective_from,
        "ignored": ignored,
        "ignored_preferences": ignored_preferences,
        "ignored_defaults_unsupported": ignored_defaults_unsupported,
    }
    return effective, meta


def _cv_has_uk_experience(cv_text: str) -> bool:
    low = (cv_text or "").lower()
    if not any(k in low for k in ("ground investigation", "geotechnical", "site investigation", "geology", "borehole")):
        return False
    # Require UK to appear near the relevant work/experience context; a bare
    # "UK driving licence" / "UK NARIC" mention is not UK industry experience.
    return bool(re.search(
        r"(?:\buk\b|united kingdom)[^.]{0,90}"
        r"(?:experience|ground investigation|geotechnical|site investigation|borehole|site lead|geologist)"
        r"|(?:experience|ground investigation|geotechnical|site investigation|borehole|site lead|geologist)"
        r"[^.]{0,90}(?:\buk\b|united kingdom)",
        low,
    ))


def _cv_has_degree(cv_text: str, *tokens: str) -> bool:
    low = (cv_text or "").lower()
    return any(t.lower() in low for t in tokens)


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
    entry_extra: list[str] = []
    for m in _YEARS_RE.finditer(desc):
        clause = req_mod.classify_clause(desc, m.start(), m.end())
        if clause == "desirable":
            continue
        lo = int(m.group(1))
        hi = int(m.group(2)) if m.group(2) else lo
        ctx = _sentence_around(desc, m.start(), m.end(), 120).lower()
        # "Graduate to 2 year experience", "up to 2 years", "0-2 years" are
        # entry-level bands, NOT a mandatory minimum years requirement.
        if lo == 0 and hi <= 5:
            entry_extra.append(f"0-{hi} years experience band")
            continue
        if re.search(r"\b(?:graduate\s+to|up\s+to|no\s+more\s+than|less\s+than|under)\b[^.]{0,30}\b(?:year|years)\b", ctx):
            entry_extra.append("graduate/up-to years experience band")
            continue
        years_low.append(lo)
        years_high.append(hi)
    required_years = max(years_low) if years_low else None
    if entry_extra:
        entry_hits = sorted(set(entry_hits + entry_extra))
    required_years_high = max(years_high) if years_high else None
    return {
        "entry_markers": entry_hits[:4],
        "seniority_markers": high_hits[:4],
        "required_years_min": required_years,
        "required_years_max": required_years_high,
    }


_NEG_EXPENSES_RE = re.compile(
    r"\b(?:no|not|without|unpaid|does\s+not\s+(?:pay|cover|reimburse)|won't\s+(?:pay|cover|reimburse))\b"
    r"[^.;]{0,55}\b(?:expenses?|subsistence|travel|accommodation|mileage|overnight)\b|"
    r"\b(?:expenses?|subsistence|travel|accommodation|mileage)\b[^.;]{0,30}"
    r"\b(?:are\s+|is\s+)?not\s+(?:paid|covered|reimbursed|provided)\b",
    re.I,
)
_EXPENSE_UNCERTAIN_RE = re.compile(
    r"\b(?:may|might|could|possibly|potential(?:ly)?|depending\s+on|where\s+applicable|"
    r"if\s+required|subject\s+to|not\s+guaranteed|available\s+depending|discretionary|up\s+to)\b",
    re.I,
)


def _expenses_status(desc: str | None) -> dict[str, Any]:
    """True = paid expenses affirmatively stated; False = explicitly not paid;
    None = not stated or conditional/uncertain."""
    if not desc:
        return {"status": None, "evidence": None, "uncertain": False}
    neg = _NEG_EXPENSES_RE.search(desc)
    if neg:
        return {
            "status": False,
            "evidence": _clip(_sentence_around(desc, neg.start(), neg.end()), 160),
            "uncertain": False,
        }
    uncertain_ev = None
    for m in geo.EXPENSES_PAT.finditer(desc):
        sent = _sentence_around(desc, m.start(), m.end(), 140)
        if _NEG_EXPENSES_RE.search(sent):
            return {"status": False, "evidence": _clip(sent, 160), "uncertain": False}
        if _EXPENSE_UNCERTAIN_RE.search(sent):
            uncertain_ev = sent
            continue
        return {"status": True, "evidence": _clip(sent or m.group(0), 160), "uncertain": False}
    if uncertain_ev:
        return {"status": None, "evidence": _clip(uncertain_ev, 160), "uncertain": True}
    return {"status": None, "evidence": None, "uncertain": False}


_PERMANENT_TRAVEL_RE = re.compile(
    r"\b(?:primarily|predominantly|mainly|mostly|fully|100%)\s+field[\s-]?based\b|"
    r"\b(?:the\s+)?role\s+is\s+field[\s-]?based\b|"
    r"\bfield[\s-]?based\s+(?:role|position)\b|"
    r"\ba\s+field\s+role\b|"
    r"\b(?:logging|log)\s+(?:of\s+)?(?:soils?\s+and\s+rocks?|soil|rock)\b|"
    r"\bin[-\s]?situ\s+(?:testing|tests?)\b|"
    r"\b(?:planning\s+and\s+)?supervision\s+of\s+ground\s+investigation(?:\s+projects?)?\b|"
    r"\b(?:role\s+)?requires?\s+(?:regular\s+)?(?:nationwide|uk[\s-]?wide|across\s+the\s+uk|throughout\s+the\s+uk)\s+travel\b|"
    r"\b(?:nationwide|uk[\s-]?wide)\s+travel\s+(?:is\s+)?(?:required|essential)\b|"
    r"\btravel\s+(?:across|throughout)\s+(?:the\s+)?uk\b|"
    r"\b(?:working\s+away|overnight\s+stays?)\b",
    re.I,
)
_POSSIBLE_TRAVEL_RE = re.compile(
    r"\b(?:willing(?:ness)?\s+to\s+travel|willing\s+to\s+travel|"
    r"occasional(?:ly)?\s+(?:travel|site\s+visits?|fieldwork|site\s+work)|"
    r"some\s+travel|possible\s+(?:travel|site\s+visits?)|"
    r"travel\s+(?:may\s+be\s+required|as\s+required)|"
    r"site\s+visits?\s+(?:as\s+required|occasionally)|"
    r"flexible\s+(?:to|with)\s+travel|ad[\s-]?hoc\s+travel)\b",
    re.I,
)
_TRAVEL_OPTIONAL_RE = re.compile(
    r"\b(?:occasional(?:ly)?|ad[\s-]?hoc|possible|possibly|some|optional|may|might|"
    r"willing(?:ness)?|as\s+required|where\s+duties\s+allow|flexible|up\s+to)\b",
    re.I,
)
_FIELD_TITLE_RE = re.compile(
    r"\b(?:field|site)\s+(?:technician|engineer|geologist|surveyor|scientist|worker|assistant|officer)\b|"
    r"\bfield[\s-]?based\b",
    re.I,
)


def _travel_profile(title: str | None, desc: str | None, work_mode: str | None,
                    explicit_mode: str | None) -> dict[str, Any]:
    title = title or ""
    text = desc or ""
    title_field = bool(_FIELD_TITLE_RE.search(title))
    if work_mode == "offshore" or explicit_mode == "offshore":
        return {
            "field_travel": False,
            "travel_basis": "offshore",
            "travel_evidence": "offshore working arrangement — daily commute limits do not apply; confirm rotation/travel terms",
            "title_field": title_field,
        }
    strong_ev = None
    for m in _PERMANENT_TRAVEL_RE.finditer(text):
        sent = _sentence_around(text, m.start(), m.end(), 110)
        strong_primary = bool(re.search(
            r"\b(?:primarily|predominantly|mainly|fully|100%)\s+field[\s-]?based\b|"
            r"\b(?:the\s+)?role\s+is\s+field[\s-]?based\b|\ba\s+field\s+role\b|"
            r"\brequires?\s+(?:regular\s+)?(?:nationwide|uk[\s-]?wide|across\s+the\s+uk|throughout\s+the\s+uk)\s+travel\b",
            sent, re.I,
        ))
        if _TRAVEL_OPTIONAL_RE.search(sent) and not strong_primary:
            continue
        strong_ev = sent
        break
    pm = _POSSIBLE_TRAVEL_RE.search(text)
    possible_ev = _sentence_around(text, pm.start(), pm.end(), 100) if pm else None
    if explicit_mode == "field":
        basis, ev = "permanent", strong_ev or "work_mode=field explicitly observed in browser payload"
    elif strong_ev:
        basis, ev = "permanent", strong_ev
    elif title_field:
        basis, ev = "permanent", f"job title '{title}' is a field role"
    elif pm or re.search(r"\b(fieldwork|site\s+visits?|travel)\b", text, re.I):
        basis, ev = "possible", possible_ev or _clip(text, 140)
    else:
        basis, ev = None, None
    return {
        "field_travel": basis == "permanent",
        "travel_basis": basis,
        "travel_evidence": _clip(ev, 160) if ev else None,
        "title_field": title_field,
    }


def _salary_threshold_result(annual_min: int | None, annual_max: int | None,
                             threshold: int, strict_gt: bool) -> dict[str, Any]:
    """Boundary-aware advertised-salary comparison.

    - guaranteed minimum above/at threshold -> match (depending on strictness)
    - maximum not above/below required threshold -> fail
    - a range straddling the threshold -> unknown (confirm actual offer)
    """
    op = ">" if strict_gt else ">="
    if annual_min is None:
        return {"status": UNKNOWN, "reason": f"Advertised salary is not stated as a number — confirm it meets {op}£{threshold:,}"}
    upper = annual_max if annual_max is not None else annual_min
    if strict_gt:
        if annual_min > threshold:
            return {"status": MATCH, "reason": f"Guaranteed advertised minimum £{annual_min:,} is strictly above £{threshold:,}"}
        if upper <= threshold:
            return {"status": FAIL, "reason": f"Advertised salary maximum £{upper:,} is below required {op}£{threshold:,} (must be strictly above)"}
    else:
        if annual_min >= threshold:
            return {"status": MATCH, "reason": f"Guaranteed advertised minimum £{annual_min:,} meets {op}£{threshold:,}"}
        if upper < threshold:
            return {"status": FAIL, "reason": f"Advertised salary maximum £{upper:,} is below required {op}£{threshold:,}"}
    rng = f"£{annual_min:,}–£{upper:,}" if upper != annual_min else f"£{annual_min:,}"
    return {
        "status": UNKNOWN,
        "reason": f"Advertised salary range {rng} straddles required {op}£{threshold:,} — confirm the guaranteed minimum/actual offer before relying on pay",
    }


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
    # Offshore/international rotational roles are not daily commutes from Blackpool.
    loc_policy = str(constraints.get("location_policy") or "auto").lower()
    desc_low = (job.get("description") or "").lower()
    loc_title = f"{job.get('title') or ''} {job.get('location_text') or ''}".lower()
    offshore_context = bool(re.search(
        r"\b(?:offshore|worldwide|international|seabed|survey\s+vessels?|rotational|rotation|"
        r"three\s+weeks\s+on|sea\s+days?|offshore\s+days?|fly[-\s]?in[-\s]?fly[-\s]?out|"
        r"globally\s+mobile|onboard\s+multi[-\s]?role)\b", loc_title + " " + desc_low, re.I,
    ))
    mobile_work = bool(re.search(
        r"\b(?:full[-\s]?time\s+offshore|work(?:ing)?\s+(?:in\s+(?:an?\s+)?)?(?:primarily\s+)?offshore(?:\s+environment)?|offshore\s+role|"
        r"travel\s+offshore|offshore\s+work|offshore\s+seabed|while\s+onboard|rotational\s+basis|"
        r"rotational\s+work|locations\s+around\s+the\s+world|worldwide\s+offshore|"
        r"offshore\s+survey\s+vessels?|globally\s+mobile|sea\s+days?|offshore\s+days?)\b",
        loc_title + " " + desc_low, re.I,
    ))
    offshore_role = work_mode == "offshore" or (offshore_context and mobile_work)
    rotation_pattern = geo.classify_rotation_pattern(
        job.get("title") or "", job.get("description") or ""
    )
    rotational_role = rotation_pattern in ("rotation", "fifo")
    if (
        (offshore_role or rotational_role)
        and loc_policy not in ("commute_only", "local_only", "onsite_only")
        and not re.search(r"\boffice[-\s]?based\b", loc_title + " " + desc_low[:300], re.I)
        and not (field_travel and constraints.get("field_min_salary") is not None)
    ):
        return _gate(
            "location_commute", MATCH,
            "Offshore/international rotational or mobile role — daily commute limit from home does not apply; confirm travel/rotation terms",
            source=source_url, checked_at=checked_at,
            facts={"work_mode": work_mode or "field", "international_rotational": True,
                   "rotation_pattern": rotation_pattern or ("rotation" if work_mode == "offshore" else None),
                   "willing_to_relocate": bool(constraints.get("willing_to_relocate", False)),
                   "note": "Daily commute limits are not applied to rotational/offshore/mobile roles"},
        )

    non_uk_countries = (
        r"australia|canada|united\s+states|\busa\b|united\s+arab\s+emirates|\buae\b|saudi\s+arabia|"
        r"norway|denmark|netherlands|germany|france|malaysia|indonesia|brazil|argentina|ghana|"
        r"ivory\s+coast|c[oô]te\s+d['’]ivoire|qatar|oman|kuwait|bahrain|iraq|india|singapore|"
        r"new\s+zealand|south\s+africa|angola|namibia|guyana|mexico|romania|turkey|t[uü]rkiye|"
        r"egypt|nigeria|kenya|tanzania|mozambique|thailand|vietnam|philippines|china|japan|"
        r"korea|azerbaijan|kazakhstan|trinidad|suriname|algeria|tunisia|libya|colombia|peru|chile"
    )
    international_location = bool(
        re.search(r"\b(?:" + non_uk_countries + r")\b", job.get("location_text") or "", re.I)
        or re.search(r"\b(?:" + non_uk_countries + r")\b", desc_low[:400], re.I)
    )
    if international_location and work_mode not in ("remote", "offshore") and not rotational_role:
        # A non-rotational international on-site role requires relocation/visa;
        # Blackpool daily-commute distance must not turn it into a false mismatch.
        willing = bool(constraints.get("willing_to_relocate", False))
        return _gate(
            "location_commute", UNKNOWN,
            f"International non-rotational role ({job.get('location_text') or 'abroad'}) — "
            f"relocation/visa/mobility terms must be confirmed; daily commute limits from "
            f"{constraints.get('home_location') or 'home'} do not apply "
            f"(willing_to_relocate={willing})",
            source=source_url, checked_at=checked_at,
            facts={"work_mode": work_mode, "international": True,
                   "willing_to_relocate": willing,
                   "note": "Confirm relocation/visa/sponsorship; UK right to work does not grant local work rights"},
        )
    home_location = (
        constraints.get("home_location")
        or (settings.applicant.get("home_location") if settings else None)
        or "home"
    )
    explicit_daily = constraints.get("daily_commute_miles")
    if explicit_daily is not None:
        near_limit = int(explicit_daily)
    else:
        near_limit = int(
            constraints.get("max_commute_miles")
            or (settings.applicant.get("max_commute_miles", 40) if settings else 40)
        )
    occasional = int(constraints.get("occasional_commute_miles") or max(near_limit, 40))
    max_office_days = int(constraints.get("max_office_days_far", 2))
    home_lat = constraints.get("home_lat")
    home_lon = constraints.get("home_lon")
    if home_lat is None and home_geo:
        home_lat, home_lon = home_geo.get("lat"), home_geo.get("lon")
    job_lat = extra.get("latitude")
    job_lon = extra.get("longitude")
    geocode_precision = "observed_coordinates" if (job_lat is not None and job_lon is not None) else None
    location_options = extract_location_options(job.get("description"), job.get("location_text"))
    chosen_location_text = job.get("location_text") or ""
    selected_location_option = None
    # Multiple offices: use the best-commutable explicitly listed workplace,
    # not a headquarters address or a broad "North West"/"UK" region.
    if location_options:
        try:
            from . import geo as geo_mod
            option_rows = []
            for opt in location_options:
                gopt = await geo_mod.geocode(settings, opt, conn) if settings else None
                olat = gopt.get("lat") if isinstance(gopt, dict) else None
                olon = gopt.get("lon") if isinstance(gopt, dict) else None
                if olat is not None and olon is not None:
                    dist_opt = (
                        geo_mod._haversine(home_lat, home_lon, olat, olon)
                        if home_lat is not None and home_lon is not None else 0.0
                    )
                    option_rows.append((dist_opt, opt, olat, olon, gopt.get("precision")))
            if option_rows:
                option_rows.sort(key=lambda x: (x[0], x[1]))
                _d, selected_location_option, job_lat, job_lon, opt_prec = option_rows[0]
                geocode_precision = opt_prec or "option_geocode"
                chosen_location_text = selected_location_option
        except Exception:  # noqa: BLE001
            location_options = []
            selected_location_option = None
    if job_lat is None or job_lon is None:
        # Old derived distances in jobs.extra may come from a wrong cache entry
        # or an outdated region guess; never reuse them to exclude a vacancy.
        job_lat = job_lon = None
        loc_text = chosen_location_text
        try:
            from . import geo as geo_mod

            g = await geo_mod.geocode(settings, loc_text, conn) if settings and loc_text else None
            if isinstance(g, dict):
                job_lat, job_lon = g.get("lat"), g.get("lon")
                geocode_precision = g.get("precision") or geocode_precision
        except Exception:  # noqa: BLE001
            pass
    geocoded_job = (job_lat is not None and job_lon is not None)
    eval_kwargs = dict(
        job_location=chosen_location_text,
        home_lat=home_lat, home_lon=home_lon, home_location=home_location,
        max_commute_miles=int(constraints.get("max_commute_miles", settings.applicant.get("max_commute_miles", 40) if settings else 40)),
        willing_to_relocate=bool(constraints.get("willing_to_relocate", settings.applicant.get("willing_to_relocate", False) if settings else False)),
        relocate_areas=list(constraints.get("relocate_areas") or (settings.applicant.get("relocate_areas") if settings else []) or []),
        location_policy=str(constraints.get("location_policy") or "auto"),
        daily_commute_miles=near_limit,
        occasional_commute_miles=occasional,
        office_days_per_week=office_days,
        max_office_days_far=max_office_days,
        geocode_precision=geocode_precision,
    )
    if geocoded_job:
        ev = geo.evaluate_location(
            work_mode=work_mode if work_mode is not None else ("field" if field_travel else None),
            job_lat=job_lat, job_lon=job_lon, **eval_kwargs,
        )
    else:
        dist_hint = geo.region_distance_hint(chosen_location_text, [home_location])
        if work_mode == "remote":
            ev = {"work_mode": "remote", "distance_miles": None, "distance_type": None,
                  "office_days_per_week": office_days, "expenses_paid": None,
                  "location_status": "ok", "reason": "remote — distance irrelevant"}
        elif dist_hint is not None:
            ev = geo.evaluate_location(
                work_mode=work_mode if work_mode is not None else ("field" if field_travel else None),
                job_lat=None, job_lon=None, **eval_kwargs,
            )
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
                f"Field/travel role allowed: verified pay condition and expenses ({distance or 'distance'} mi from {home_location})",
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
    facts = {
        "work_mode": ev.get("work_mode", work_mode),
        "distance_miles": distance,
        "distance_type": dist_type,
        "straight_line_miles": ev.get("straight_line_miles"),
        "estimated_journey_miles": ev.get("estimated_journey_miles"),
        "journey_distance_type": ev.get("journey_distance_type"),
        "distance_precision": ev.get("distance_precision") or geocode_precision,
        "office_days_per_week": office_days,
        "max_office_days_far": max_office_days,
        "near_commute_miles": near_limit,
        "occasional_commute_miles": occasional,
        "journey_note": (
            "straight-line is measured from the resolved UK place; estimated_journey_miles is a "
            "labelled 1.27x road estimate, not a routing result; gates fail only on straight-line facts"
        ),
        "location_options": location_options,
        "selected_location_option": selected_location_option,
    }
    if work_mode == "hybrid":
        # Regular hybrid office attendance uses the daily-commute radius to
        # decide near vs far; the wider max/occasional radius is for rare trips,
        # not for 2-3 office days every week.
        hybrid_near_limit = int(
            constraints.get("daily_commute_miles")
            or getattr(settings, "daily_commute_miles", None)
            or near_limit
        )
        if distance is None:
            return _gate(
                "location_commute", UNKNOWN,
                "Hybrid role: could not verify distance/commute — confirm office location and office days frequency",
                source=source_url, checked_at=checked_at, facts=facts,
            )
        if office_days is not None and office_days <= max_office_days:
            if distance <= hybrid_near_limit:
                reason = (f"Hybrid role {distance} mi straight-line from {home_location}, {office_days} office day(s)/week "
                          f"— within near commute (estimated road ≈{ev.get('estimated_journey_miles')} mi)")
            else:
                reason = (f"Hybrid role {distance} mi straight-line from {home_location}, {office_days} office day(s)/week — "
                          f"meets accepted ≤{max_office_days} office days for a far commute")
            return _gate("location_commute", MATCH, reason, source=source_url, checked_at=checked_at, facts=facts)
        if office_days is not None and office_days > max_office_days:
            if distance <= hybrid_near_limit:
                return _gate(
                    "location_commute", MATCH,
                    f"Hybrid role {distance} mi straight-line from {home_location} within near commute "
                    f"({office_days} office days/week; estimated road ≈{ev.get('estimated_journey_miles')} mi)",
                    source=source_url, checked_at=checked_at, facts=facts,
                )
            return _gate(
                "location_commute", FAIL,
                f"Hybrid role {distance} mi straight-line from {home_location} requires {office_days} office days/week, "
                f"exceeding the accepted {max_office_days} office days for a far commute "
                f"(estimated road ≈{ev.get('estimated_journey_miles')} mi)",
                source=source_url, checked_at=checked_at, facts=facts,
            )
        # Office days not stated: hybrid/WFH benefit never proves frequency.
        if distance <= hybrid_near_limit:
            return _gate(
                "location_commute", MATCH,
                f"Hybrid role {distance} mi straight-line from {home_location} within near commute; office days/week not stated "
                "(a hybrid label or work-from-home benefit does not prove office frequency)",
                source=source_url, checked_at=checked_at, facts=facts,
            )
        return _gate(
            "location_commute", UNKNOWN,
            f"Hybrid role {distance} mi straight-line from {home_location}: office days/week not stated — "
            f"confirm 1-{max_office_days} office days; a hybrid label or work-from-home benefit does not prove office frequency",
            source=source_url, checked_at=checked_at, facts=facts,
        )
    status = ev.get("location_status")
    reason = ev.get("reason") or ""
    if status == "ok":
        return _gate("location_commute", MATCH, reason or f"Within near commute from {home_location}", source=source_url, checked_at=checked_at, facts=facts)
    if status == "mismatch":
        return _gate("location_commute", FAIL, reason or "Outside commute limits and not remote", source=source_url, checked_at=checked_at, facts=facts)
    if work_mode is None and distance is not None and distance > near_limit:
        reason = f"{distance} mi from {home_location}, work mode/office days unknown — confirm remote/hybrid and office days"
    elif work_mode is None:
        reason = f"Work mode not stated for {distance or '?'} mi from {home_location} — confirm office/home pattern"
    return _gate("location_commute", UNKNOWN, reason or "Location/work mode needs clarification", source=source_url, checked_at=checked_at, facts=facts)


def _evaluate_requirements(
    desc: str, cv_text: str, is_full: bool, source_url: str | None, checked_at: str,
    entry_facts: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    if not is_full:
        req_obj = {
            "status": UNKNOWN,
            "hard": [], "desirable": [], "met": [], "unmet": [], "uncertain": [],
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
    cv_years = req_mod.cv_experience_years(cv_text)
    hard_values = [r["value"] for r in (reqs.get("hard") or [])]
    desirable_values = [r["value"] for r in (reqs.get("desirable") or [])]
    met_values = [r["value"] for r in (matched.get("met") or [])]
    unmet_values = [r["value"] for r in (matched.get("unmet") or [])]
    uncertain_values = [r["value"] for r in (matched.get("uncertain") or [])]
    extra_unknowns: list[str] = []

    # Mandatory UK experience phrase (appears in geology/ground investigation ads)
    uk_m = _UK_EXP_RE.search(desc)
    if uk_m:
        clause = req_mod.classify_clause(desc, uk_m.start(), uk_m.end())
        if clause != "desirable":
            sent = _sentence_around(desc, uk_m.start(), uk_m.end(), 110).lower()
            mandatory_ctx = bool(re.search(r"\b(essential|required|must have|mandatory|requirements?|minimum)\b", sent))
            if _cv_has_uk_experience(cv_text):
                met_values.append(uk_m.group(0))
            elif clause == "mandatory" or mandatory_ctx:
                unmet_values.append("previous UK ground investigation/site experience")
            else:
                extra_unknowns.append("UK ground investigation experience required but not evidenced in the selected CV")

    # Explicit experience requirement, checked against years stated in the CV
    yrs = entry_facts.get("required_years_min")
    if yrs:
        already_checked = any(re.search(r"\byears?\b", v, re.I) for v in (met_values + unmet_values + uncertain_values))
        if not already_checked:
            if cv_years is not None:
                if cv_years >= yrs:
                    met_values.append(f"{yrs}+ years experience (CV shows ~{cv_years})")
                else:
                    unmet_values.append(f"{yrs}+ years experience required (CV shows ~{cv_years})")
            else:
                extra_unknowns.append(f"{yrs}+ years experience required — CV does not state years; confirm")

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
    elif matched["status"] == "match" or (met_values and not uncertain_values and not extra_unknowns):
        status = MATCH
        reason = "Mandatory requirements verified in CV: " + "; ".join(v[:60] for v in (met_values or hard_values)[:4])
    else:
        status = UNKNOWN
        reason = "Requirements status unknown"

    req_obj = {
        "status": status,
        "hard": [v[:100] for v in hard_values[:8]],
        "desirable": [v[:100] for v in desirable_values[:6]],
        "met": [v[:100] for v in met_values[:8]],
        "unmet": [v[:100] for v in unmet_values[:8]],
        "uncertain": [v[:100] for v in (uncertain_values + extra_unknowns)[:8]],
        "cv_experience_years": cv_years,
        "reason": reason,
    }
    return _gate("requirements", status, reason, source=source_url, checked_at=checked_at, facts={
        "hard_count": len(hard_values),
        "unmet": req_obj["unmet"],
        "uncertain": req_obj["uncertain"],
        "desirable_count": len(desirable_values),
        "cv_experience_years": cv_years,
    }), req_obj


# ---------------------------------------------------------------------------
# v0.5.1: requirement categories, Candidate Match, Opportunity Value
# ---------------------------------------------------------------------------

_CRITICAL_CERT_RE = re.compile(
    r"\b(CGeol|CEng|IEng|CSci|chartered(?:\s+(?:geologist|engineer))?|"
    r"P\.?Eng|PE\s+licen[cs]e|professional\s+(?:engineer|geologist|registration)|"
    r"licensed\s+(?:engineer|geologist)|registered\s+(?:engineer|geologist)|"
    r"engineering\s+licen[cs]e)\b", re.I,
)
_ALT_RE = re.compile(
    r"\b(?:or|and)\s+(?:an?\s+)?(?:equivalent|related|similar|relevant|acceptable)|"
    r"equivalent\s+(?:experience|qualification|degree)|or\s+equivalent|or\s+higher|"
    r"or\s+above|or\s+related\s+(?:field|discipline|subject)|or\s+similar|"
    r"related\s+(?:field|discipline|subject)\s+accepted|desirable|preferred|advantageous|"
    r"training\s+(?:provided|given|supported)|full\s+training|funded\s+training|"
    r"will\s+(?:put\s+you\s+through|sponsor)|would\s+sponsor",
    re.I,
)
_OBTAINABLE_CERT_RE = re.compile(
    r"\b(CSCS|DBS|first\s+aid|IPAF|SMSTS|SSSTS|forklift|white\s+card|safe\s+pass|"
    r"counterbalance|rigger|banksman|confined\s+space)\b", re.I,
)
_OBTAIN_CLEARANCE_RE = re.compile(
    r"\b(willing\s+to\s+undergo|eligible\s+to\s+(?:obtain|apply)|able\s+to\s+obtain|"
    r"obtain(?:ed|able)?\s+(?:through|via|with)|apply\s+for|"
    r"sponsor(?:ed|ship)?\s+(?:for\s+)?(?:the\s+|a\s+)?clearance|training\s+provided|"
    r"we\s+will\s+put\s+you\s+through)\b", re.I,
)
_LANG_NAMES = (
    "English", "German", "French", "Spanish", "Arabic", "Mandarin", "Chinese",
    "Dutch", "Norwegian", "Portuguese", "Russian", "Polish", "Ukrainian",
    "Italian", "Swedish", "Danish",
)
_LANG_REQ_RE = re.compile(
    r"\b(fluent|native|proficien\w*|speak(?:ing)?|spoken|written|communication|language)\b"
    r"[^.\n]{0,70}\b(" + "|".join(_LANG_NAMES) + r")\b|"
    r"\b(" + "|".join(_LANG_NAMES) + r")\b[^.\n]{0,50}\b(required|essential|mandatory|"
    r"fluent|native|proficien\w*)\b", re.I,
)
_NO_SPONSOR_RE = re.compile(
    r"\b(?:no|not\s+(?:able\s+to\s+)?(?:offer|provide)|unable\s+to\s+(?:offer|provide)|"
    r"without|cannot\s+(?:offer|provide))\s+(?:visa\s+)?sponsorship\b", re.I,
)
_RTW_RE = re.compile(
    r"\b(?:must\s+(?:have|hold)\s+(?:the\s+)?)?right\s+to\s+work\s+in\s+"
    r"(?:the\s+)?([A-Z][A-Za-z ]{2,24})\b|"
    r"\bmust\s+be\s+(?:authori[sz]ed|eligible)\s+to\s+work\s+in\s+(?:the\s+)?([A-Z][A-Za-z ]{2,24})\b|"
    r"\bvisa\s+sponsorship\b", re.I,
)
_AGENCY_REF_RE = re.compile(
    r"(?<!pre)(?:ref(?:erence)?)\s*[:#]\s*([A-Z0-9][A-Z0-9-]{3,24})\b", re.I,
)

_LANG_NAME_ANY = re.compile(r"\b(" + "|".join(_LANG_NAMES) + r")\b", re.I)


def _agency_reference(text: str | None) -> str | None:
    for m in _AGENCY_REF_RE.finditer(text or ""):
        val = m.group(1).upper()
        if any(ch.isdigit() for ch in val) and not val.startswith(("HTTP",)):
            return val
    return None


def cv_years_estimate(cv_text: str | None) -> int | None:
    """Estimate experience years from explicit statements and date ranges.

    Education ranges (MSc/BSc/university) are excluded so an in-progress
    Master's never inflates commercial experience.
    """
    if not cv_text:
        return None
    nums: list[int] = []
    explicit = req_mod.cv_experience_years(cv_text)
    if explicit:
        nums.append(explicit)
    text = re.sub(r"\s+", " ", cv_text)
    month = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
             r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
    range_re = re.compile(
        rf"(?:(?:{month})\s+)?((?:19|20)\d{{2}})\s*[–—-]\s*"
        rf"(?:(?:{month})\s+)?((?:19|20)\d{{2}}|present|now|current)", re.I,
    )
    now_year = datetime.now(tz=UTC).year
    intervals: list[tuple[int, int]] = []
    for m in range_re.finditer(text):
        after = text[m.end():m.end() + 140].lower()
        before = text[max(0, m.start() - 70):m.start()].lower()
        edu_after = bool(re.search(
            r"\b(education|university|college|bachelor|master|msc|bsc|degree|school)\b", after
        ))
        role_after = bool(re.search(
            r"\b(experience|engineer|geologist|geotechnical|developer|software|analyst|"
            r"manager|lead|consultant|operator|specialist|technician|scientist|worked)\b",
            after[:100],
        ))
        if edu_after and not role_after:
            continue
        if "education" in before[-35:] and not role_after:
            continue
        start_year = int(m.group(1))
        end_raw = m.group(2).lower()
        end_year = now_year if end_raw in ("present", "now", "current") else int(end_raw)
        if end_year < start_year:
            continue
        # Current-year "present" range still represents at least part of a year.
        span = (end_year - start_year) + (1 if end_raw in ("present", "now", "current") else 0)
        if span > 0:
            intervals.append((start_year, start_year + span))
    if intervals:
        intervals.sort()
        merged: list[list[int]] = []
        for s, e in intervals:
            if merged and s < merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], e)
            elif merged and s == merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        nums.append(sum(e - s for s, e in merged))
    return max(nums) if nums else None


def _user_words(text: str | None) -> set[str]:
    stop = {
        "the", "and", "for", "with", "you", "your", "our", "will", "are", "this",
        "that", "from", "have", "has", "been", "into", "their", "they", "them",
        "role", "job", "work", "working", "experience", "requirements", "required",
        "essential", "desirable", "preferred", "must", "have", "years", "year",
        "ability", "strong", "good", "knowledge", "understanding", "skills",
    }
    return {
        w for w in re.findall(r"[a-z0-9+#]{3,}", (text or "").lower())
        if w not in stop
    }


def _requirement_tokens(value: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9+#]{3,}", (value or "").lower())
            if w not in ("the", "and", "for", "with", "years", "year", "experience", "degree", "in")]


def _requirement_category(req: dict[str, Any], desc: str) -> tuple[str, str]:
    rtype = str(req.get("type") or "")
    value = str(req.get("value") or "")
    snippet = str(req.get("evidence_snippet") or "")
    ctx = snippet + " " + value
    if rtype in ("experience", "experience_years"):
        return "substantial", "experience is typically compensable through transferable skills/education"
    if rtype == "licence":
        return "critical", "licence/legal requirement must be valid at the start"
    if rtype == "clearance":
        if "dbs" in value.lower() or _OBTAIN_CLEARANCE_RE.search(ctx):
            return "substantial", "clearance/DBS can be obtained through employer-sponsored process"
        return "critical", "existing security clearance is required"
    if rtype == "qualification":
        if _OBTAINABLE_CERT_RE.search(value):
            return "substantial", "practical certificate/card is obtainable"
        if _CRITICAL_CERT_RE.search(value):
            return "critical", "mandatory professional registration/licence"
        if _ALT_RE.search(ctx):
            return "substantial", "degree requirement has an alternative/equivalent route"
        return "critical", "strictly mandatory academic qualification without alternatives"
    if rtype == "eligibility":
        return "unknown", "recent-graduate/grade eligibility needs review"
    return "substantial", "potential requirement that may be compensable"


def _desirable_present(value: str, cv_text: str) -> bool:
    toks = _requirement_tokens(value)
    if not toks:
        return False
    cv = (cv_text or "").lower()
    return any(t in cv for t in toks)


def _cv_experience_for_requirement(value: str, cv_text: str) -> tuple[int | None, int | None]:
    m = re.search(r"\b(\d{1,2})\b", value or "")
    req_years = int(m.group(1)) if m else None
    return req_years, cv_years_estimate(cv_text)


def _extract_extra_desirable_items(desc: str) -> list[str]:
    out: list[str] = []
    for m in re.finditer(
        r"\b(?:desirable|desired|preferred|nice\s+to\s+have|advantageous|beneficial)\b"
        r"\s*:?\s*([^.\n]{4,320})", desc or "", re.I,
    ):
        chunk = m.group(1)
        chunk = re.split(r"\b(?:essential|required|requirements?|salary|benefits?)\b", chunk, 1, flags=re.I)[0]
        for part in re.split(r"[,;]|\band\b", chunk):
            item = re.sub(r"\s+", " ", part).strip(" .:-")
            if 2 <= len(item) <= 90 and item.lower() not in ("etc", "and so on"):
                out.append(item)
    return out


def _extract_extra_substantial_items(
    desc: str, cv_text: str, existing_values: set[str],
) -> list[dict[str, Any]]:
    """Catch mandatory skill/experience phrases not covered by generic regexes."""
    cv_low = (cv_text or "").lower()
    out: list[dict[str, Any]] = []
    seen = {v.lower() for v in existing_values}
    pat = re.compile(
        r"(?:proven\s+|hands[- ]on\s+|demonstrable\s+|practical\s+)?"
        r"(?:experience\s+(?:with|in|of)|proficiency\s+(?:with|in)|"
        r"knowledge\s+of|familiarity\s+with|working\s+with)\s+"
        r"([A-Za-z0-9+#.,/() -]{3,55}?)"
        r"(?=\s*(?:[.;,\n]|\bis\s+(?:required|essential|desirable|preferred)\b|"
        r"\b(?:is\s+)?required\b|\bessential\b|$))", re.I,
    )
    for m in pat.finditer(desc or ""):
        phrase = re.sub(r"\s+", " ", m.group(1)).strip(" .,;:-")
        if not (3 <= len(phrase) <= 60):
            continue
        low = phrase.lower()
        if low in seen:
            continue
        # Skip generic filler phrases and pure years statements.
        if re.fullmatch(r"(?:\d+\+?\s+years?.*|the\s+role|this\s+role|a\s+team)", low):
            continue
        if re.search(r"\b(desirable|preferred|advantageous|beneficial|nice to have)\b", low):
            continue
        if req_mod.classify_clause(desc, m.start(), m.end()) == "desirable":
            continue
        toks = _requirement_tokens(phrase)
        present = bool(toks and any(t in cv_low for t in toks))
        if present:
            out.append({"value": phrase[:160], "type": "skill", "category": "substantial",
                        "state": "met", "why": "skill/experience mentioned in CV"})
        else:
            out.append({"value": phrase[:160], "type": "skill", "category": "substantial",
                        "state": "unmet",
                        "why": "skill/equipment experience gap — may be compensable via transferable skills/training"})
        seen.add(low)
        existing_values.add(phrase)
    return out


def _extra_critical_checks(desc: str, cv_text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Language and work-authorization checks not always caught by regex extractors."""
    items: list[dict[str, Any]] = []
    unknowns: list[dict[str, Any]] = []
    cv_low = (cv_text or "").lower()
    # Language requirements
    for m in _LANG_REQ_RE.finditer(desc):
        lang = (m.group(2) or m.group(3) or "").strip()
        if not lang:
            continue
        if lang.lower() == "english":
            # CV states English working proficiency; a "fluent/native" demand is
            # flagged as unknown level rather than a language-absence hard block.
            if re.search(r"\b(fluent|native|c1|c2)\b", m.group(0), re.I) and re.search(
                r"\b(working proficiency|b2)\b", cv_low
            ):
                unknowns.append({
                    "value": f"{lang} at fluent/native level", "category": "critical",
                    "state": "unknown", "reason": "CV states working proficiency (B2); confirm level",
                })
            continue
        if lang.lower() in cv_low:
            continue
        items.append({
            "value": f"{lang} language requirement", "category": "critical",
            "state": "unmet", "reason": f"mandatory {lang} language not evidenced in CV",
        })
    # Work authorization
    for m in _RTW_RE.finditer(desc):
        country = (m.group(1) or m.group(2) or "").strip()
        matched_text = m.group(0).lower()
        local = desc[max(0, m.start() - 90):m.end() + 90]
        if country.lower().startswith(("the uk", "uk", "united kingdom")):
            if re.search(r"right to work|authori[sz]ed to work|eligible to work|work authori[sz]ation", cv_low):
                continue
            items.append({
                "value": "right to work in the UK", "category": "critical",
                "state": "unmet", "reason": "advert requires UK right to work; CV does not evidence it",
            })
        elif _NO_SPONSOR_RE.search(local):
            # Only a hard block when the advert explicitly excludes sponsorship.
            if country and country.lower() in cv_low:
                continue
            items.append({
                "value": "work authorization without visa sponsorship",
                "category": "critical", "state": "unmet",
                "reason": "advert requires local work authorization with no visa sponsorship",
            })
        elif "visa sponsorship" in matched_text or country:
            if country and country.lower() in cv_low and re.search(r"right to work|authori[sz]ed to work|eligible to work", cv_low):
                continue
            if re.search(r"sponsor(?:ship)?\s+(?:is\s+)?(?:available|provided|offered)|relocation support|visa support", desc, re.I):
                unknowns.append({
                    "value": f"right to work in {country}" if country else "visa sponsorship",
                    "category": "unknown", "state": "unknown",
                    "reason": "sponsorship/relocation referenced — confirm terms",
                })
            elif country:
                unknowns.append({
                    "value": f"right to work in {country}", "category": "critical",
                    "state": "unknown",
                    "reason": f"advert requests work authorization in {country}; CV evidences UK only",
                })
    return items, unknowns


def _assess_requirements_v2(
    desc: str,
    cv_text: str,
    is_full: bool,
    source_url: str | None,
    checked_at: str,
    entry_facts: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Classify requirements A/B/C/D and compute Candidate Match (0..100)."""
    if not is_full:
        req_obj = {
            "status": UNKNOWN,
            "hard": [], "desirable": [], "met": [], "unmet": [], "uncertain": [],
            "categories": {"critical": [], "substantial": [], "desirable": [], "unknown": []},
            "reason": "Full job description not loaded (short excerpt/stub) — call fetch_job_description first",
        }
        score = 55
        match = {
            "candidate_match": score,
            "confidence": "low",
            "confidence_reason": "Full job description not loaded",
            "categories": req_obj["categories"],
            "matches": [], "missing": [], "compensable": [], "unknown_conditions": [
                "Full job description not loaded — requirements cannot be verified",
            ],
            "hard_block": False, "hard_block_reasons": [],
            "reason": "Incomplete job description: low-confidence estimate only",
        }
        gate = _gate(
            "requirements", UNKNOWN,
            "Full JD not loaded (short excerpt/stub) — cannot verify mandatory requirements; call fetch_job_description",
            source=source_url, checked_at=checked_at,
            facts={"description_length": len(desc), "candidate_match": score, "confidence": "low"},
        )
        return gate, req_obj, match

    reqs = req_mod.extract_requirements(desc)
    matched = req_mod.match_requirements(reqs, cv_text)
    etc = req_mod.cv_experience_years(cv_text)
    cv_years = cv_years_estimate(cv_text)
    met_keys = {str(r.get("value") or "").strip().lower() for r in matched.get("met") or []}
    unmet_keys = {str(r.get("value") or "").strip().lower() for r in matched.get("unmet") or []}
    uncertain_keys = {str(r.get("value") or "").strip().lower() for r in matched.get("uncertain") or []}

    items: list[dict[str, Any]] = []
    critical_unmet: list[dict[str, Any]] = []
    missing_substantial: list[dict[str, Any]] = []
    unknown_cond: list[dict[str, Any]] = []
    met_items: list[dict[str, Any]] = []
    missing_desirable: list[dict[str, Any]] = []
    matched_desirable: list[dict[str, Any]] = []

    for req in reqs.get("hard") or []:
        value = str(req.get("value") or "").strip()
        low = value.lower()
        rtype = str(req.get("type") or "")
        if low in unmet_keys:
            state = "unmet"
        elif low in uncertain_keys:
            state = "unknown"
        elif low in met_keys:
            state = "met"
        else:
            state = "unknown"
        # Experience years are checked against the richer date-range estimate
        # (education ranges excluded).
        if rtype in ("experience", "experience_years"):
            req_years, cv_yrs = _cv_experience_for_requirement(value, cv_text)
            if req_years is not None:
                if cv_yrs is not None and cv_yrs >= req_years:
                    state = "met"
                elif cv_yrs is not None and cv_yrs < req_years:
                    state = "unmet"
                elif state == "met":
                    state = "unknown"
        cat, why = _requirement_category(req, desc)
        if rtype == "clearance":
            ctx = str(req.get("evidence_snippet") or "") + " " + str(req.get("value") or "")
            obtainable = bool(_OBTAIN_CLEARANCE_RE.search(ctx)) or "dbs" in low
            if not obtainable:
                cv_low = (cv_text or "").lower()
                has_clearance = bool(re.search(r"\b(sc|dv|ctc)\s+clearance\b", cv_low)) and any(
                    tok in cv_low
                    for tok in _requirement_tokens(value)
                    if tok in ("sc", "dv", "ctc")
                )
                state = "met" if has_clearance else "unmet"
        if rtype == "qualification" and state == "met":
            cat, why = ("critical", "mandatory qualification matched") if _CRITICAL_CERT_RE.search(value) else ("substantial", "qualification matched")
        item = {
            "value": value[:160], "type": rtype, "category": cat, "state": state,
            "why": why,
        }
        items.append(item)
        if state == "met":
            met_items.append(item)
        elif state == "unmet":
            if cat == "critical":
                critical_unmet.append(item)
            else:
                missing_substantial.append(item)
        else:
            unknown_cond.append(item)

    existing_values = {str(i.get("value") or "") for i in items}
    for extra in _extract_extra_substantial_items(desc, cv_text, existing_values):
        items.append(extra)
        if extra["state"] == "met":
            met_items.append(extra)
        elif extra["state"] == "unmet":
            missing_substantial.append(extra)
        else:
            unknown_cond.append(extra)

    # Mandatory UK experience phrase (substantial, transferable — not hard block)
    uk_m = _UK_EXP_RE.search(desc)
    if uk_m:
        clause = req_mod.classify_clause(desc, uk_m.start(), uk_m.end())
        if clause != "desirable":
            sent = _sentence_around(desc, uk_m.start(), uk_m.end(), 110).lower()
            mandatory_ctx = bool(re.search(
                r"\b(essential|required|must have|mandatory|requirements?|minimum)\b", sent
            ))
            if not _cv_has_uk_experience(cv_text) and (clause == "mandatory" or mandatory_ctx):
                uk_item = {
                    "value": "previous UK ground investigation/site experience",
                    "type": "experience", "category": "substantial", "state": "unmet",
                    "why": "UK/industry experience gap — transferable ground investigation experience may compensate",
                }
                items.append(uk_item)
                missing_substantial.append(uk_item)
            elif _cv_has_uk_experience(cv_text):
                items.append({
                    "value": "previous UK ground investigation/site experience",
                    "type": "experience", "category": "substantial", "state": "met",
                    "why": "UK/ground investigation experience evidenced",
                })
                met_items.append(items[-1])

    # Extra language / work-authorization checks
    extra_items, extra_unknowns = _extra_critical_checks(desc, cv_text)
    for item in extra_items:
        items.append(item)
        if item["state"] == "met":
            met_items.append(item)
        elif item["category"] == "critical":
            critical_unmet.append(item)
        else:
            missing_substantial.append(item)
    for item in extra_unknowns:
        unknown_cond.append(item)
        items.append(item)

    # Desirable requirements
    desirable_values: list[str] = []
    seen_des: set[str] = set()
    for req in reqs.get("desirable") or []:
        value = str(req.get("value") or "").strip()
        if value and value.lower() not in seen_des:
            desirable_values.append(value)
            seen_des.add(value.lower())
    for value in _extract_extra_desirable_items(desc):
        if value.lower() not in seen_des:
            desirable_values.append(value)
            seen_des.add(value.lower())
    for value in desirable_values:
        item = {"value": value[:160], "type": "desirable", "category": "desirable"}
        if _desirable_present(value, cv_text):
            matched_desirable.append(item)
        else:
            missing_desirable.append(item)

    # Deductions -> Candidate Match
    score = 100.0
    reasons: list[str] = []
    for item in critical_unmet:
        score -= 20
    for item in missing_substantial:
        rtype = item.get("type")
        if rtype in ("experience", "experience_years"):
            req_years, cv_yrs = _cv_experience_for_requirement(item["value"], cv_text)
            if req_years and cv_yrs is not None:
                shortage = max(0, req_years - cv_yrs)
                deduct = min(12.0, 12.0 * shortage / max(1, req_years))
            elif req_years and cv_yrs is None:
                deduct = 4.0
            else:
                deduct = 6.0
            item["deduction"] = round(deduct, 1)
            reasons.append(f"experience shortfall ({item['value']}) — partly compensable via transferable experience")
        elif rtype == "experience":
            d = 7.0 if not _desirable_present(item["value"], cv_text) else 3.0
            item["deduction"] = d
            reasons.append(f"domain/equipment experience gap ({item['value']}) — transferable skills may compensate")
        elif rtype == "qualification":
            d = 6.0
            item["deduction"] = d
            reasons.append(f"qualification gap ({item['value']}) — alternative/transferable route may compensate")
        elif rtype == "skill":
            d = 6.0
            item["deduction"] = d
            reasons.append(f"skill/equipment gap ({item['value']}) — transferable skills/training may compensate")
        elif rtype == "clearance":
            d = 2.0
            item["deduction"] = d
            reasons.append("obtainable clearance/training requirement")
        else:
            d = 4.0
            item["deduction"] = d
            reasons.append(f"requirement gap ({item['value']}) — potentially compensable")
        score -= item.get("deduction", 4.0)
    unknown_deduction = min(12.0, 2.5 * len(unknown_cond))
    score -= unknown_deduction
    desirable_deduction = min(8.0, 1.5 * len(missing_desirable))
    score -= desirable_deduction

    hard_count = len(reqs.get("hard") or [])
    if hard_count == 0 and not items:
        # No explicit criteria parsed: do not claim excellent match without evidence.
        score = min(score, 85.0)
    score = max(0.0, min(100.0, score))

    hard_block = bool(critical_unmet)
    if hard_block:
        score = min(score, 35.0)

    # Confidence: incomplete description / few parsed requirements lower trust.
    if not is_full:
        confidence, conf_reason = "low", "job description incomplete"
    elif hard_count == 0 and not items:
        confidence, conf_reason = "low", "no explicit mandatory requirements parsed"
    elif len(unknown_cond) >= 3:
        confidence, conf_reason = "low", f"{len(unknown_cond)} unknown condition(s)"
    elif hard_count >= 2 and len(unknown_cond) <= 1:
        confidence, conf_reason = "high", "full description with clear mandatory requirements"
    else:
        confidence, conf_reason = "medium", "full description but some requirements need confirmation"

    categories_payload = {
        "critical": [f"{i['value']}: {i['state']}" for i in items if i.get("category") == "critical"][:6],
        "substantial": [f"{i['value']}: {i['state']}" for i in items if i.get("category") == "substantial"][:6],
        "desirable": [f"{i['value']}: {'met' if i in matched_desirable else 'missing'}"
                      for i in [*matched_desirable, *missing_desirable]][:6],
        "unknown": [f"{i['value']}: unknown" for i in unknown_cond][:6],
    }
    req_values_all = [i["value"] for i in items]
    req_obj = {
        "status": "gap" if hard_block else ("unknown" if (missing_substantial or unknown_cond or not items) else "match"),
        "hard": [str(r.get("value"))[:100] for r in (reqs.get("hard") or [])[:8]],
        "desirable": [str(r.get("value"))[:100] for r in (reqs.get("desirable") or [])[:6]],
        "met": [i["value"] for i in met_items][:8],
        "unmet": [i["value"] for i in [*critical_unmet, *missing_substantial]][:8],
        "uncertain": [i["value"] for i in unknown_cond][:8],
        "categories": categories_payload,
        "cv_experience_years": cv_years,
        "reason": (
            "Hard block: " + "; ".join(i["value"] for i in critical_unmet[:3])
            if hard_block else (
                "Substantial requirements missing but potentially compensable: "
                + "; ".join(i["value"] for i in missing_substantial[:3])
                if missing_substantial else (
                    "Mandatory requirements not fully verified: "
                    + "; ".join(i["value"] for i in unknown_cond[:3])
                    if unknown_cond else (
                        "Mandatory requirements verified in CV: "
                        + "; ".join(i["value"] for i in met_items[:4])
                        if met_items else "No explicit hard requirements parsed — review essential criteria manually"
                    )
                )
            )
        ),
    }
    if met_items:
        req_obj["reason"] = (
            ("Hard block: " + "; ".join(i["value"] for i in critical_unmet[:3]) + ". ")
            if hard_block else ""
        ) + (
            "Compensable gaps: " + "; ".join(i["value"] for i in missing_substantial[:3])
            if missing_substantial else req_obj["reason"]
        )

    if hard_block:
        gate_status = FAIL
        gate_reason = "Hard block (critical requirement not met): " + "; ".join(
            i["value"] for i in critical_unmet[:3]
        )
    elif missing_substantial:
        gate_status = UNKNOWN
        gate_reason = "Compensable requirement gap(s) — assess transferable skills/education: " + "; ".join(
            i["value"] for i in missing_substantial[:3]
        )
    elif unknown_cond:
        gate_status = UNKNOWN
        gate_reason = "Mandatory requirements not fully verified: " + "; ".join(
            i["value"] for i in unknown_cond[:3]
        )
    elif met_items:
        gate_status = MATCH
        gate_reason = "Mandatory requirements verified in CV: " + "; ".join(
            i["value"] for i in met_items[:4]
        )
    else:
        gate_status = UNKNOWN
        gate_reason = "No explicit hard requirements parsed from full JD — review essential criteria manually"

    gate = _gate(
        "requirements", gate_status, gate_reason, source=source_url, checked_at=checked_at,
        facts={
            "hard_count": hard_count,
            "unmet": req_obj["unmet"],
            "uncertain": req_obj["uncertain"],
            "desirable_count": len(reqs.get("desirable") or []),
            "cv_experience_years": cv_years,
            "hard_block": hard_block,
            "candidate_match": round(score, 1),
            "confidence": confidence,
        },
    )
    match = {
        "candidate_match": int(round(score)),
        "confidence": confidence,
        "confidence_reason": conf_reason,
        "categories": categories_payload,
        "matches": [i["value"] for i in met_items][:6],
        "missing": [i["value"] for i in [*critical_unmet, *missing_substantial]][:6],
        "missing_desirable": [i["value"] for i in missing_desirable][:5],
        "compensable": [
            {"requirement": i["value"], "reason": i.get("why") or "transferable skills/education may compensate",
             "deduction": i.get("deduction")}
            for i in missing_substantial[:5]
        ],
        "unknown_conditions": [i["value"] for i in unknown_cond][:6],
        "hard_block": hard_block,
        "hard_block_reasons": [i["value"] for i in critical_unmet][:5],
        "reason": reasons[:4],
        "requirement_count": len(items),
        "cv_experience_years": cv_years,
    }
    return gate, req_obj, match


def _salary_opportunity_points(annual: float | None) -> float:
    # Confirmed GBP salary remains the largest single confirmed factor, but
    # modest early-career pay no longer dominates the whole opportunity score.
    table = [
        (15000, 10), (20000, 25), (25000, 36), (30000, 50), (35000, 60),
        (40000, 68), (45000, 78), (50000, 86), (55000, 91), (60000, 95),
        (70000, 98), (85000, 100), (100000, 100),
    ]
    if not annual:
        return 45.0
    if annual <= table[0][0]:
        return float(table[0][1])
    if annual >= table[-1][0]:
        return float(table[-1][1])
    for (x1, y1), (x2, y2) in zip(table, table[1:]):
        if x1 <= annual <= x2:
            ratio = (annual - x1) / (x2 - x1)
            return round(y1 + ratio * (y2 - y1), 1)
    return 45.0


_OPP_NEG_RE = re.compile(
    r"\b(?:not|no|never|without|unpaid|isn'?t|aren'?t|won'?t|cannot|can'?t|"
    r"unknown|tbd|tbc|to\s+be\s+confirmed|not\s+stated|not\s+specified|"
    r"not\s+disclosed|not\s+published|not\s+provided|not\s+included|"
    r"not\s+mentioned|not\s+offered|unable\s+to\s+offer)\b",
    re.I,
)


def _opp_find(pattern: str, text: str) -> re.Match[str] | None:
    """First match whose immediate context does not negate it."""
    for m in re.finditer(pattern, text, re.I):
        pre = text[max(0, m.start() - 55):m.start()]
        post = text[m.end():m.end() + 75]
        if _OPP_NEG_RE.search(pre + " " + post):
            continue
        return m
    return None


_KNOWN_UK_PLACES = (
    "warrington", "manchester", "shrewsbury", "liverpool", "preston", "blackpool",
    "lancaster", "blackburn", "bolton", "wigan", "chorley", "leyland", "fleetwood",
    "cleveleys", "lytham", "st annes", "kirkham", "poulton", "crewe", "chester",
    "leeds", "sheffield", "birmingham", "coventry", "warwickshire", "leicester",
    "nottingham", "derby", "stoke", "newcastle", "sunderland", "durham", "york",
    "bristol", "exeter", "plymouth", "cardiff", "swansea", "newport", "london",
    "reading", "oxford", "cambridge", "southampton", "portsmouth", "brighton",
    "norwich", "ipswich", "hull", "grimsby", "scunthorpe", "doncaster", "rotherham",
    "barnsley", "wakefield", "huddersfield", "halifax", "bradford", "keighley",
    "skipton", "harrogate", "ripon", "northallerton", "middlesbrough", "darlington",
    "stockton", "carlisle", "penrith", "kendal", "barrow", "workington",
    "east acton", "acton", "croydon", "watford", "slough", "luton", "milton keynes",
    "northampton", "bedford", "peterborough", "chelmsford", "colchester", "basildon",
    "glasgow", "edinburgh", "aberdeen", "dundee", "inverness", "belfast", "bangor",
)


def extract_location_options(desc: str | None, location_text: str | None = None) -> list[str]:
    """Extract explicit office/workplace options from the advert text.

    Distinguishes work locations from a company HQ address. Returns only
    settlements mentioned as office/location options, not every city in the
    company description.
    """
    text = re.sub(r"\s+", " ", str(desc or ""))
    options: list[str] = []
    for m in re.finditer(
        r"\b(?:offices?|hubs?|locations?|bases?|based|working)\b[^.;]{0,35}?"
        r"\b(?:in|at|across|from|covering|our)\b\s*([^.;\n]{4,180})",
        text, re.I,
    ):
        seg = m.group(1).lower()
        if not re.search(r",|\bor\b|\band\b|/", seg):
            continue
        if not re.search(r"\b(?:office|hubs?|locations?|based|working|covering)\b", m.group(0), re.I):
            continue
        for place in _KNOWN_UK_PLACES:
            if re.search(r"\b" + re.escape(place) + r"\b", seg):
                pretty = " ".join(w.capitalize() for w in place.split())
                if pretty not in options:
                    options.append(pretty)
    # Explicit "Location: A (B) / C" header (multi-office adverts). Prefer a
    # precise place inside parentheses (East Acton) over a broad region (London).
    for m in re.finditer(
        r"\bLocation\s*[:|]\s*([^\n]{3,150}?)(?=\s*(?:Type|Salary|Contract|Hours|"
        r"Job\s+type|Posting\s+date|Closing\s+date|Working\s+pattern|About\s+Us|"
        r"Role\s*:|Reports?\s+to)\b|$)",
        text, re.I,
    ):
        seg = m.group(1)
        parts = [p.strip(" ,.-") for p in re.split(r"\s*[/|;]\s*|\s+or\s+", seg, flags=re.I) if p.strip(" ,.-")]
        for part in parts:
            parentheticals = re.findall(r"\(([^)]+)\)", part)
            chosen: list[str] = []
            for inner in parentheticals:
                for place in sorted(_KNOWN_UK_PLACES, key=len, reverse=True):
                    if re.search(r"\b" + re.escape(place) + r"\b", inner, re.I):
                        chosen.append(" ".join(w.capitalize() for w in place.split()))
                        break
            if not chosen:
                for place in sorted(_KNOWN_UK_PLACES, key=len, reverse=True):
                    if re.search(r"\b" + re.escape(place) + r"\b", part, re.I):
                        chosen.append(" ".join(w.capitalize() for w in place.split()))
                        break
            for pretty in chosen:
                if pretty not in options:
                    options.append(pretty)
    # Structured location text such as "West London (East Acton) / Coventry".
    loc = str(location_text or "")
    if re.search(r"[/|;]|\bor\b", loc, re.I):
        for part in re.split(r"[/|;]|\bor\b", loc, flags=re.I):
            p = re.sub(r"\(.*?\)", "", part).strip(" ,.-")
            p = re.sub(r"\b(?:uk|england)\b", "", p, flags=re.I).strip(" ,.-")
            if 2 <= len(p) <= 40 and p.lower() not in ("north west", "united kingdom", "remote"):
                if p not in options:
                    options.append(p)
    # If the saved location is one specific office but the advert lists several,
    # keep all explicit offices (the gate can score the best feasible one).
    return options[:6]


def _opp_factor_text(text: str, m: re.Match[str], limit: int = 150) -> str:
    start = max(0, m.start() - 35)
    end = min(len(text), m.end() + 55)
    return re.sub(r"\s+", " ", text[start:end]).strip()[:limit]


def classification_contradiction(title: str | None, desc: str | None) -> tuple[bool, str]:
    """Detect title/duties/programme-category conflict needing semantic review."""
    t = str(title or "").lower()
    d = str(desc or "")[:5000].lower()
    duty = _duty_evidence_text(desc or "") or d
    title_proc = bool(selection_mod.PROCUREMENT_RE.search(t))
    duty_proc = bool(selection_mod.PROCUREMENT_RE.search(duty[:2500]))
    title_data = bool(selection_mod.DATA_RE.search(title or ""))
    # A dual-track contradiction needs a genuinely geological/geotechnical
    # title. Broad boundary wording such as "Environmental Data Scientist" is a
    # supported geology+data role, not a contradiction, on its own.
    title_geo = bool(re.search(
        r"\b(?:geolog\w*|geotechnical|geoenvironmental|geo[-\s]?environmental|"
        r"geoscientist|geophysic\w*|hydrogeolog\w*|ground\s+engineering|"
        r"engineering\s+geologist)\b",
        t,
    ))
    duty_data = bool(selection_mod.DATA_RE.search(duty[:2500]))
    duty_geo = bool(selection_mod.GEO_RE.search(duty[:2500])) or bool(
        selection_mod.GEO_RE.search(d[:5000])
    )
    if title_proc and (duty_data or duty_geo):
        return True, "заголовок указывает на закупки/коммерцию, а обязанности — на техническую/данные-роль"
    if (title_data or title_geo) and duty_proc and not duty_data and not duty_geo:
        return True, "заголовок технический, но основные обязанности — закупки/коммерческое администрирование"
    if title_data and title_geo and not (duty_data and duty_geo):
        return True, "междисциплинарный заголовок не подтверждён задачами в обеих областях"
    return False, ""


_DUTY_HEADING_RE = re.compile(
    r"(?:your\s+key\s+responsibilities(?:\s+will\s+include)?|key\s+responsibilities|"
    r"\bresponsibilities\b|what\s+you(?:'ll|\s+will)\s+do|what\s+will\s+you\s+do|"
    r"day[-\s]to[-\s]day(?:\s+(?:look\s+like|duties|responsibilities|work))?|"
    r"main\s+duties|key\s+duties|\bthe\s+role\s+will\s+involve|role\s+overview|"
    r"job\s+purpose|accountabilities)\s*[:\-]?",
    re.I,
)
_DUTY_END_RE = re.compile(
    r"\b(?:requirements?|essential|qualifications?|skills?|about\s+you|do\s+you\s+have|"
    r"does\s+this\s+sound\s+like\s+you|what\s+we(?:'re|\s+are)\s+looking\s+for|"
    r"benefits?|what\s+we\s+offer|salary|how\s+to\s+apply|apply\s+now|"
    r"equal\s+opportunit|about\s+(?:us|the\s+company)|why\s+join)\b",
    re.I,
)
_DUTY_SENT_RE = re.compile(
    r"\b(?:you(?:'ll|\s+will)|your\s+(?:role|responsibilities|duties|day[-\s]to[-\s]day)|"
    r"responsible\s+for|day[-\s]to[-\s]day|key\s+responsibilities|"
    r"will\s+(?:include|involve)|help\s+(?:to\s+)?(?:manage|analyse|analyze|build|maintain|"
    r"support|prepare|deliver|develop|monitor|track|improve|ensure)|"
    r"work\s+(?:as\s+part|as\s+a|with|alongside))\b",
    re.I,
)
_REQUIREMENT_SENT_RE = re.compile(
    r"\b(?:entry\s+requirements?|essential(?:\s+criteria)?|requirements?|qualifications?|"
    r"you(?:'ll|\s+will)\s+need|must\s+have|do\s+you\s+have|does\s+this\s+sound\s+like\s+you|"
    r"what\s+we(?:'re|\s+are)\s+looking\s+for|skills\s+required|experience\s+required|"
    r"benefits?|equal\s+opportunit|salary)\b",
    re.I,
)


def _duty_evidence_text(desc: str | None) -> str:
    """Return the advert's day-to-day duties/responsibilities evidence.

    Requirements, company prose and benefits are excluded so incidental tool
    mentions (e.g. "Power BI is desirable" in a procurement advert) cannot
    masquerade as the everyday role. Empty means no clear duty section was
    found; callers then fall back to the full advert text.
    """
    if not desc:
        return ""
    text = re.sub(r"\s+", " ", str(desc)).strip()
    parts: list[str] = []
    for m in _DUTY_HEADING_RE.finditer(text):
        tail = text[m.end(): m.end() + 1800]
        end_m = _DUTY_END_RE.search(tail)
        seg = tail[:end_m.start()] if end_m and end_m.start() > 30 else tail
        if seg.strip():
            parts.append(seg.strip()[:1200])
    for chunk in re.split(r"(?<=[.!?])\s+|\n+|\s*[•·]\s*|\s*;\s*", str(desc)):
        s = re.sub(r"\s+", " ", chunk).strip()
        if len(s) < 12:
            continue
        if _REQUIREMENT_SENT_RE.search(s):
            continue
        if _DUTY_SENT_RE.search(s):
            parts.append(s[:600])
    seen: set[str] = set()
    kept: list[str] = []
    for p in parts:
        key = re.sub(r"\W+", " ", p.lower()).strip()[:120]
        if key and key not in seen:
            seen.add(key)
            kept.append(p)
    return " ".join(kept)[:3600]


def _opp_direction_rating(title: str | None, desc: str) -> tuple[int, str, str]:
    """Confirmed career-direction/transferable-domain signal from the advert.

    Uses the advert's everyday duties/responsibilities first: a procurement or
    commercial-administration role is not a data/engineering direction merely
    because it mentions IT, numbers or analytical admin duties. Generic
    training/progression wording is weighted by this domain relevance in the
    Potential Opportunity calculation.
    """
    full_text = f"{title or ''} {desc or ''}"
    duty = _duty_evidence_text(desc)
    scope = f"{title or ''} {duty}".strip() if duty else full_text
    low = scope.lower()
    title_low = (title or "").lower()
    duty_mode = bool(duty)

    geo_pat = (
        r"\b(?:geolog\w*|geoscience|geophysical|subsurface|geotechnical|seabed|"
        r"ground\s+investigation|soil\s+sampling|earth\s+scienc\w*|petrophysic\w*|"
        r"reservoir|well\s+planning|drilling|mwd|lwd|measurement[-\s]?while[-\s]?drilling|"
        r"logging[-\s]?while[-\s]?drilling|directional\s+drilling|mud\s+logging|"
        r"wellsite|wireline|oilfield|drillops|offshore\s+(?:geotechnical|surveys?|"
        r"investigations?|wind)|subsea|\brov\b)\b"
    )
    data_pat = (
        r"\b(?:software\s+(?:engineer|developer|development|platforms?|products?)|"
        r"data\s+(?:engineer|engineering|analytics|platforms?|science)|cloud[-\s]native|"
        r"saas|machine\s+learning|agentic\s+ai|\bai\b|automation|programming|"
        r"developer|devops|aws|azure|python|sql|modern\s+technologies)\b"
    )
    strong_data_tools = bool(re.search(
        r"\b(?:sql|python|power\s*bi|tableau|looker|databricks|snowflake|etl|"
        r"data\s+pipelines?|data\s+warehous(?:e|ing)|databases?|machine\s+learning|"
        r"data\s+model(?:ling|ling)|data\s+visuali[sz]ation|visuali[sz]ation|"
        r"dashboards?|sas|spark|query(?:ing)?\s+databases?)\b", low,
    ))
    engineering_work = bool(re.search(
        r"\b(?:data\s+pipelines?|etl|data\s+engineer(?:ing)?|software\s+(?:engineer|developer|development)|"
        r"\bdeveloper\b|devops|apis?|cloud|machine\s+learning|data\s+warehous(?:e|ing)|"
        r"data\s+platforms?|build\s+(?:and\s+maintain\s+|reusable\s+)?(?:data\s+)?pipelines?)\b", low,
    ))
    analytics_work = bool(re.search(
        r"\b(?:data\s+(?:analysis|analytics|insights?|quality|reporting|visuali[sz]ation|modelling)|"
        r"analyse|analyze|analysing|analyzing|insight|kpis?|reports?|reporting|dashboards?|"
        r"business\s+intelligence|query(?:ing)?\s+databases?)\b", low,
    ))
    procurement_title = bool(re.search(
        r"\b(?:procurement|purchasing|buyer|vendor|contracts?\s+(?:administrator|manager)|"
        r"supply\s+chain|commercial\s+administrator|category\s+manager)\b", title_low,
    ))
    # Only genuine buying/contracting actions count. Incidental words such as
    # "supplier", "licence" or "driving licence" in an engineering advert must
    # never turn the role into procurement.
    procurement_terms = set(re.findall(
        r"(?:purchase\s+orders?|procurement|purchasing|supplier\s+management|"
        r"vendor\s+management|tender(?:ing|s)?|category\s+management|"
        r"invoice\s+(?:processing|approval)|commercial\s+decisions?|"
        r"sourcing\s+strategy|contract\s+negotiation|supplier\s+selection|"
        r"supply\s+chain\s+management)", low,
    ))
    technical_delivery_duty = bool(re.search(
        r"\b(?:geolog\w*|geotechnical|ground\s+investigation|site\s+investigation|"
        r"soil\s+(?:logging|sampling)|borehole|drilling|engineering\s+design|"
        r"site\s+supervision|technical\s+reports?|data\s+pipelines?|software\s+development)\b",
        low,
    ))
    if (
        (procurement_title or len(procurement_terms) >= 2)
        and not strong_data_tools and not engineering_work
        and not technical_delivery_duty
    ):
        m = re.search(
            r"\b(?:purchase\s+orders?|procurement|purchasing|supplier\s+selection|"
            r"commercial\s+decisions?|tender(?:ing|s)?)\b", low,
        )
        ev = _opp_factor_text(scope, m) if m else ""
        return (
            30, ev,
            "day-to-day duties: procurement/commercial administration — limited transition to data/engineering",
        )

    # The title itself is explicit role evidence and must not be negated by an
    # unrelated nearby sentence such as "No previous coding experience needed".
    title_geo_m = re.search(geo_pat, title_low)
    title_data_m = re.search(data_pat, title_low)
    if title_geo_m and title_data_m:
        return 100, title_low.strip()[:120], "explicit geology/subsoil + data/software domain synergy in role title"
    if title_geo_m:
        gm = title_geo_m.group(0).lower()
        if re.search(r"mwd|lwd|drilling|well|drillops|wireline|mud\s+logging|oilfield|reservoir|petrophysic", gm):
            return 85, gm, "oil & gas drilling/well-services career direction"
        if re.search(r"offshore|seabed|geotechnical|subsea|rov|survey", gm):
            return 82, gm, "offshore geotechnical/marine career direction"
        return 78, gm, "geoscience career direction"
    if title_data_m:
        return 80, title_low.strip()[:120], "data/software career direction"

    geo = _opp_find(geo_pat, low)
    data = _opp_find(data_pat, low)
    analytics_title = bool(re.search(
        r"\b(?:insight|analytics?|analyst|business\s+intelligence|\bbi\b|strategy|reporting)\b",
        title_low,
    ) and not re.search(
        r"\b(?:data\s+entry|clerk|assistant|administrator|coordinator)\b", title_low,
    ))
    analytics_hit = _opp_find(
        r"\b(?:data\s+(?:analysis|analytics|insights?|quality|reporting|visuali[sz]ation)|"
        r"analyse|analyze|analysing|analyzing|insight\s+analyst|business\s+intelligence|"
        r"kpis?|reports?|reporting|dashboards?)\b", low,
    )
    if geo and data:
        return 100, scope[max(0, geo.start() - 20): geo.end() + 30].strip()[:120], (
            "explicit geology/subsoil + data/software domain synergy in role duties"
            if duty_mode else "explicit geology/subsoil + data/software domain synergy"
        )
    if geo:
        gm = geo.group(0).lower()
        if re.search(r"mwd|lwd|drilling|well|drillops|wireline|mud\s+logging|oilfield|reservoir|petrophysic", gm):
            return 85, gm, "oil & gas drilling/well-services career direction"
        if re.search(r"offshore|seabed|geotechnical|subsea|rov|survey", gm):
            return 82, gm, "offshore geotechnical/marine career direction"
        return 78, gm, "geoscience career direction"
    if data or strong_data_tools or (analytics_hit and analytics_title):
        evidence_m = strong_data_tools and analytics_hit or data or analytics_hit
        ev = _opp_factor_text(scope, evidence_m) if evidence_m else ""
        if (strong_data_tools or engineering_work) and analytics_work and not engineering_work:
            return 84, ev, (
                "day-to-day duties: hands-on data analysis/BI reporting (SQL/Power BI/dashboards)"
                if duty_mode else "data analysis/BI reporting career direction"
            )
        if strong_data_tools or engineering_work:
            return 80, ev, "data/software career direction"
        if analytics_hit and analytics_title:
            return 72, ev, (
                "day-to-day duties: data insight/reporting (analysis, KPIs, Excel/CRM)"
                if duty_mode else "data insight/reporting career direction"
            )
    field_match = _opp_find(
        r"\b(?:field\s+(?:specialist|engineer|professional|technician)|trainee|graduate|"
        r"engineering\s+technician|technician)\b", low,
    )
    if field_match:
        return 70, field_match.group(0), "field technical services / graduate entry direction"
    return 45, "", "general role — no confirmed target-domain career direction"


def _opportunity_assessment(
    *,
    title: str | None,
    desc: str,
    salary: dict[str, Any],
    work_mode: str | None,
    location_status: str | None,
    is_full: bool,
    constraints: dict[str, Any] | None = None,
    rotation_pattern: str | None = None,
    desc_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Confirmed / Potential Opportunity + Opportunity Confidence.

    Confirmed Opportunity uses only explicit, non-negated job facts (pay,
    benefits, training/growth, work arrangement, verified location fit, domain
    direction). Unknown conditions are excluded from confirmed attractiveness
    and lower Opportunity Confidence instead of being scored as low.
    Potential Opportunity adds justified career-direction/training/transferable
    value plus bounded scenarios that still require confirmation; it never
    claims a future salary. Compatible `opportunity_value` stays equal to
    Confirmed Opportunity.
    """
    text = desc or ""
    low = f"{title or ''} {text}".lower()
    src = salary.get("source")
    amin = salary.get("annual_min")
    amax = salary.get("annual_max")
    currency = salary.get("currency")
    gbp_confirmed = bool(src == "advertised" and amin and currency == "GBP")
    foreign_confirmed = bool(src == "advertised" and amin and currency and currency != "GBP")
    estimate_only = bool(src == "aggregator_estimate" and amin)
    factors: list[str] = []
    details: list[dict[str, Any]] = []
    unknowns: list[str] = []

    def _add(status: str, label: str, evidence: str = "", contribution: str = "") -> None:
        if len(details) >= 9:
            return
        details.append({
            "factor": label[:110], "status": status,
            "evidence": (evidence[:80] if evidence else None),
            "contribution": contribution or None,
        })

    # --- confirmed pay ------------------------------------------------------
    pay_known = False
    pay_rating = 0.0
    if gbp_confirmed:
        mid = (float(amin) + float(amax or amin)) / 2.0
        pay_rating = _salary_opportunity_points(mid)
        pay_known = True
        label = (
            f"advertised salary £{int(amin):,}"
            + (f"-£{int(amax):,}" if amax and amax != amin else "")
            + f" (pay rating {int(round(pay_rating))}/100)"
        )
        factors.append(f"confirmed advantage: {label}")
        _add("confirmed_advantage", label, str(salary.get("evidence") or ""))
    elif foreign_confirmed:
        pay_rating = 55.0
        pay_known = True
        label = (
            f"advertised salary in {currency} ({int(amin):,}"
            + (f"-{int(amax):,}" if amax and amax != amin else "")
            + ") — confirmed but not converted to GBP; confirm package"
        )
        factors.append(f"confirmed advantage: {label}")
        _add("confirmed_advantage", label, str(salary.get("evidence") or ""))
    elif estimate_only:
        label = "only aggregator salary estimate — unconfirmed, not treated as advertised pay"
        factors.append(f"unknown: {label}")
        _add("unknown", label, str(salary.get("evidence") or ""))
        unknowns.append(label)
    else:
        label = "salary not stated/disclosed — unknown (not treated as low or high)"
        factors.append(f"unknown: {label}")
        _add("unknown", label)
        unknowns.append("salary not stated")

    # --- confirmed benefits / allowances -----------------------------------
    benefit_specs = [
        ("offshore uplift/allowance", r"\boffshore\s+(?:uplift|allowance|premium|day\s*rate|bonus|pay)\b", 50),
        ("paid travel/expenses/door-to-door", r"(?:door[-\s]?to[-\s]?door(?:\s+pay)?|travel\s+allowances?|paid\s+travel|travel\s+(?:and\s+)?expenses?|expenses\s+paid|paid\s+subsistence|paid\s+accommodation|paid\s+flights?|flights?\s+(?:paid|provided))", 40),
        ("bonus/equity", r"\b(?:annual|yearly|performance|discretionary|company|joining|signing)\s+bonus\b|\bbonus\s+(?:scheme|package|potential|opportunity)\b|\b(?:company|share|equity)\s+(?:scheme|plan|award|package)\b|stock options", 30),
        ("pension/health/life benefits", r"\bpension\b|healthcare|health insurance|private medical|\bbupa\b|life insurance|life assurance|disability programs?", 20),
        ("flexible working", r"flexible ways? of working|flexible working(?: patterns?)?|remote[-\s]?first", 40),
        ("annual leave", r"\b(?:2[5-9]|3[0-9]|40)\s+days?\s+(?:bookable\s+)?(?:annual\s+)?leave\b|\bholiday entitlements?\b", 12),
        ("relocation/visa support", r"relocation (?:assistance|package|support)|visa sponsorship|sponsorship (?:available|provided)|relocation support", 20),
    ]
    benefit_rating = 0.0
    benefit_labels: list[str] = []
    for label, pat, pts in benefit_specs:
        m = _opp_find(pat, text)
        if m:
            benefit_rating += pts
            benefit_labels.append(label)
            factors.append(f"confirmed advantage: {label}")
            _add("confirmed_advantage", label, _opp_factor_text(text, m), f"+{pts} rating")
    unpaid_m = _opp_find(
        r"(?:travel\s+(?:expenses?|time)|flights?|accommodation|expenses?)\s+(?:are\s+|is\s+)?"
        r"(?:not\s+(?:paid|provided|covered|reimbursed)|unpaid)|"
        r"(?:no|without)\s+(?:paid\s+)?(?:travel|expenses|accommodation|flights?)(?:\s+(?:pay|paid|provided))?",
        text,
    )
    benefit_negative = bool(unpaid_m)
    if unpaid_m:
        benefit_rating = max(5.0, benefit_rating - 50.0)
        label = "travel/expenses explicitly unpaid — confirmed drawback"
        factors.append(f"confirmed drawback: {label}")
        _add("confirmed_drawback", label, _opp_factor_text(text, unpaid_m), "-50 rating")
    benefit_rating = min(100.0, benefit_rating)
    benefits_known = bool(benefit_labels or benefit_negative)
    if not benefits_known:
        # Explicit statements that benefits are not described are still unknown.
        label = "benefits/allowances not stated — unknown"
        factors.append(f"unknown: {label}")
        _add("unknown", label)
        unknowns.append("benefits/allowances not stated")

    # --- confirmed career development / growth -----------------------------
    career_parts: list[tuple[str, int]] = []
    training_strong = _opp_find(
        r"(?:intensive|formal|technical|advanced|structured|comprehensive|full)\s+"
        r"(?:technical\s+)?training|training\s+(?:programme|program|courses?)|"
        r"graduate\s+(?:scheme|programme|program)|\b(?:boskalis\s+)?academy\b|"
        r"well\s+site\s+development\s+programs?|dedicated\s+(?:engineering\s+)?coach(?:ing)?|"
        r"assigned\s+(?:[a-z]+\s+)?(?:engineering\s+)?coach|"
        r"coaching\s+from\s+(?:our|the)\s+(?:[a-z]+\s+){0,2}team|"
        r"personal\s+development\s+matrix|dedicated\s+mentor|structured\s+mentoring|"
        r"training\s+will\s+be\s+provided",
        text,
    )
    if training_strong:
        career_parts.append(("structured/intensive training or graduate programme", 45))
    else:
        training_basic = _opp_find(
            r"\btraining\b|training\s+(?:provided|opportunities|and\s+development|and\s+career)|"
            r"mentored|dedicated\s+(?:mentor|coach(?:ing)?)|assigned\s+(?:[a-z]+\s+)?coach|"
            r"coach(?:ing)?\s+(?:from|to)|mentoring\s+(?:programme|support|provided)|"
            r"learning\s+opportunities|develop\s+your\s+(?:technical\s+)?skills|"
            r"skill\s+development|certifications?|learn\s+(?:the\s+)?job\s+role",
            text,
        )
        if training_basic:
            pts = 25 if re.search(r"learn\s+(?:the\s+)?job\s+role", training_basic.group(0), re.I) else 30
            career_parts.append(("training/mentoring/learning pathway", pts))
            label = "training/development pathway"
            factors.append(f"confirmed advantage: {label}")
            _add("confirmed_advantage", label, _opp_factor_text(text, training_basic), f"+{pts} rating")
        else:
            alongside = _opp_find(
                r"work\s+alongside\s+experienced\s+(?:project\s+managers|engineers|scientists|specialists)", text,
            )
            if alongside:
                career_parts.append(("working alongside experienced senior staff (informal mentoring)", 15))
                label = "working alongside experienced senior staff (informal development)"
                factors.append(f"confirmed advantage: {label}")
                _add("confirmed_advantage", label, _opp_factor_text(text, alongside), "+15 rating")
    if training_strong:
        label = "structured/intensive training or graduate programme"
        factors.append(f"confirmed advantage: {label}")
        _add("confirmed_advantage", label, _opp_factor_text(text, training_strong), "+45 rating")

    progression_m = _opp_find(
        r"career\s+(?:opportunities|development|progression|growth)|progression\s+opportunities?|"
        r"excellent\s+(?:training\s+and\s+)?progression|opportunity\s+to\s+[^.]{0,45}\bprogress\b|"
        r"develop\s+your\s+career|long[- ]term\s+career\s+development|employee\s+growth|"
        r"considered\s+for\s+higher\s+level|grow\s+(?:into|your\s+career)|clear\s+career\s+path|"
        r"development\s+opportunities|growth\s+and\s+development|real\s+ownership\s+of\s+solutions|"
        r"help\s+shape", text,
    )
    if progression_m:
        career_parts.append(("career progression/development", 25))
        factors.append("confirmed advantage: career progression/development")
        _add("confirmed_advantage", "career progression/development", _opp_factor_text(text, progression_m), "+25 rating")

    early_m = _opp_find(
        r"\b(?:entry[- ]level|graduate\s+(?:role|programme|program|scheme|developer|software|"
        r"engineer|geologist|project|trainee)|trainee\b|no\s+previous\s+(?:professional\s+|industry\s+)?"
        r"experience|fresh\s+graduates?\s+(?:are\s+)?welcome|recent\s+graduates?|new\s+graduates?|"
        r"early[- ]career|fresh\s+graduates?)\b", low,
    )
    if early_m:
        career_parts.append(("early-career/graduate/trainee pathway", 25))
        factors.append("confirmed advantage: early-career/graduate/trainee pathway")
        _add("confirmed_advantage", "early-career/graduate/trainee pathway", _opp_factor_text(low, early_m), "+25 rating")

    longterm_m = _opp_find(
        r"long[- ]term\s+(?:projects?|program(?:me)?s?|pipeline|career)|strong\s+pipeline|"
        r"year[- ]on[- ]year\s+expansion|growing\s+(?:team|business|company)|rapidly\s+expanding|"
        r"fast[- ]growing|continual\s+technical\s+development", text,
    )
    if longterm_m:
        career_parts.append(("long-term pipeline/growth", 10))
        factors.append("confirmed advantage: long-term pipeline/growth")
        _add("confirmed_advantage", "long-term pipeline/growth", _opp_factor_text(text, longterm_m), "+10 rating")

    international_m = _opp_find(
        r"locations?\s+around\s+the\s+world|worldwide\s+offshore|\bworldwide\b|\boverseas\b|"
        r"\bexpat(?:riate)?\b|international\s+(?:projects?|assignments?|mobility|opportunities?|"
        r"rotation|exposure)|work(?:ing)?\s+offshore|offshore\s+(?:environment|rotation|role|work|"
        r"projects?|operations?|assignments?|surveys?|investigations?)|"
        r"rotational\s+(?:schedule|work|basis|roster|shift)|field\s+rotations?|"
        r"work\s+on\s+(?:various\s+)?field\s+rotations?", text,
    )
    if not international_m and work_mode == "offshore":
        international_m = _opp_find(r"\boffshore\b", low)
    if international_m:
        career_parts.append(("international/offshore career exposure", 15))
        factors.append("confirmed advantage: international/offshore career exposure")
        _add("confirmed_advantage", "international/offshore career exposure", _opp_factor_text(text, international_m), "+15 rating")

    career_rating = float(min(100, sum(p for _, p in career_parts)))
    career_known = bool(career_parts)

    # --- domain direction / transferable value -----------------------------
    direction_rating, direction_evidence, direction_label = _opp_direction_rating(title, text)
    factors.append(
        f"confirmed role direction: {direction_label} (direction rating {direction_rating}/100)"
    )
    _add("confirmed_advantage", f"role direction: {direction_label}", direction_evidence or "", f"{direction_rating}/100")

    # --- work arrangement / rotation ---------------------------------------
    arr_known = False
    arr_rating = 0.0
    if work_mode == "remote":
        arr_known, arr_rating = True, 95.0
        label = "remote work arrangement confirmed"
        factors.append(f"confirmed advantage: {label} (95/100)")
        _add("confirmed_advantage", label, contribution="95/100")
    elif work_mode == "hybrid":
        arr_known, arr_rating = True, 75.0
        label = "hybrid work arrangement confirmed"
        factors.append(f"confirmed advantage: {label} (75/100)")
        _add("confirmed_advantage", label, contribution="75/100")
    elif work_mode == "offshore":
        arr_known, arr_rating = True, 80.0
        label = "offshore working arrangement confirmed"
        factors.append(f"confirmed advantage: {label} (80/100)")
        _add("confirmed_advantage", label, contribution="80/100")
    elif work_mode == "field":
        arr_known, arr_rating = True, 55.0
        label = "field-based work confirmed"
        factors.append(f"confirmed condition: {label} (55/100)")
        _add("confirmed_neutral", label, contribution="55/100")
    elif work_mode == "on_site":
        arr_known, arr_rating = True, 50.0
        label = "on-site work confirmed"
        factors.append(f"confirmed condition: {label} (50/100)")
        _add("confirmed_neutral", label, contribution="50/100")
    if rotation_pattern in ("rotation", "fifo"):
        arr_known = True
        arr_rating = max(arr_rating, 75.0)
        label = (
            f"{rotation_pattern.upper()} rotation schedule confirmed"
            if rotation_pattern == "fifo" else "rotation schedule confirmed"
        )
        factors.append(f"confirmed advantage: {label} (75/100)")
        _add("confirmed_advantage", label, contribution="75/100")
    elif rotation_pattern == "residential":
        arr_known = True
        arr_rating = max(arr_rating, 55.0)
        label = "residential (non-rotational) role confirmed"
        _add("confirmed_neutral", label, contribution="55/100")
    if not arr_known:
        label = "work arrangement/rotation not stated — unknown"
        factors.append(f"unknown: {label}")
        _add("unknown", label)
        unknowns.append("work arrangement/rotation not stated")

    # --- verified location fit ---------------------------------------------
    loc_known = False
    loc_rating = 0.0
    if location_status in ("ok", "verified_match", "match", MATCH):
        loc_known, loc_rating = True, 85.0
        factors.append("confirmed advantage: location/offshore travel basis verified (85/100)")
        _add("confirmed_advantage", "location/offshore travel basis verified", contribution="85/100")
    elif location_status in ("caution", "unknown", UNKNOWN, "verified_fail", FAIL):
        # A known caution/failure is a confirmed drawback; plain UNKNOWN stays uncertain.
        if location_status in ("caution", "verified_fail", FAIL):
            loc_known, loc_rating = True, 40.0
            factors.append("confirmed drawback: location/work-mode condition requires confirmation (40/100)")
            _add("confirmed_drawback", "location/work-mode condition caution", contribution="40/100")
        else:
            unknowns.append("location/commute fit not verified")
    else:
        unknowns.append("location/commute fit not verified")
    if "location/commute fit not verified" in unknowns:
        factors.append("unknown: location/commute fit not verified")
        _add("unknown", "location/commute fit not verified")

    # --- explicit unknown conditions (negated mentions) --------------------
    unk_patterns = [
        ("rotation/allowance/flights", r"(?:rotation(?:\s+length|\s+pattern)?|offshore\s+(?:allowance|uplift)|allowance|flights?|accommodation|visa|sponsorship)[^.;]{0,55}(?:not\s+(?:stated|specified|disclosed|published|mentioned|provided)|unknown|tbd|tbc|to\s+be\s+confirmed)|(?:not\s+(?:stated|specified|disclosed|published)|unknown)[^.;]{0,35}(?:rotation|allowance|flights?|accommodation|visa|sponsorship)"),
        ("salary", r"salary[^.;]{0,35}(?:not\s+(?:stated|specified|disclosed|published)|unknown|competitive|negotiable)|(?:not\s+(?:stated|specified|disclosed|published)|competitive|negotiable)[^.;]{0,25}salary"),
        ("work arrangement", r"(?:hybrid\s+days?|remote|work\s+mode|working\s+arrangement)[^.;]{0,35}(?:not\s+(?:stated|specified|disclosed)|unknown|tbd)"),
    ]
    for label, pat in unk_patterns:
        m = re.search(pat, text, re.I)
        if not m:
            continue
        if label == "salary" and (pay_known or any("salary" in u for u in unknowns)):
            continue
        if label == "work arrangement" and (arr_known or any("work arrangement" in u for u in unknowns)):
            continue
        if label == "rotation/allowance/flights":
            key = "rotation/allowance/flights not stated"
        else:
            key = f"{label} details not stated"
        if key not in unknowns:
            unknowns.append(key)
            factors.append(f"unknown: {key} — unknown (confirm before relying on it)")
            _add("unknown", key, _opp_factor_text(text, m), "confirm")

    # sponsorship restriction is an eligibility condition, not an opportunity boost
    sponsor_restrict = _opp_find(
        r"(?:unable|not\s+able)\s+to\s+(?:offer\s+)?sponsor|(?:no|without)\s+(?:visa\s+)?sponsorship|"
        r"sponsorship\s+(?:is\s+)?not\s+(?:available|offered|provided)", text,
    )
    if sponsor_restrict:
        label = "visa sponsorship not offered — eligibility condition (not scored)"
        factors.append(f"confirmed restriction: {label}")
        _add("confirmed_restriction", label, _opp_factor_text(text, sponsor_restrict))

    # --- confirmed score = weighted average over KNOWN dimensions ----------
    # Single source of weights: pay 25, career 25, direction 25, arrangement
    # 10, location 10, benefits 5 (selection.py). Missing dimensions are
    # excluded from the confirmed denominator: unknown salary gives neither a
    # bonus nor a penalty.
    weights = dict(selection_mod.OV_FACTOR_WEIGHTS)
    components: dict[str, dict[str, Any]] = {
        "pay": {"known": pay_known, "rating": round(pay_rating, 1), "weight": weights["pay"]},
        "benefits": {"known": benefits_known, "rating": round(benefit_rating, 1), "weight": weights["benefits"]},
        "career": {"known": career_known, "rating": round(career_rating, 1), "weight": weights["career"]},
        "arrangement": {"known": arr_known, "rating": round(arr_rating, 1), "weight": weights["arrangement"]},
        "location": {"known": loc_known, "rating": round(loc_rating, 1), "weight": weights["location"]},
        "direction": {"known": True, "rating": float(direction_rating), "weight": weights["direction"]},
    }
    known_weight = sum(weights[k] for k, v in components.items() if v["known"])
    confirmed = (
        sum(v["rating"] * weights[k] for k, v in components.items() if v["known"]) / known_weight
        if known_weight else 40.0
    )
    # A weak/non-target direction cannot be converted into a high confirmed
    # opportunity by generic training perks; this is about evidenced duties,
    # not a penalty for missing salary.
    if direction_rating < 50:
        confirmed = min(confirmed, 55.0)
    # Partial/stub descriptions cannot yield a fully confirmed attractiveness score.
    if not is_full:
        confirmed = min(confirmed, 55.0)
    elif desc_info and (
        desc_info.get("truncated") or desc_info.get("heading_truncated")
    ):
        confirmed = min(confirmed, 80.0)
    confirmed = round(max(0.0, min(100.0, confirmed)), 1)

    # --- Potential Opportunity ---------------------------------------------
    # Bounded upper scenario from EXPLICIT, evidenced career direction/training
    # and transferable value only. Missing salary/rotation/flights/partial
    # description never create points. The gap above confirmed OV is what the
    # unified owner ranking may credit (capped at 10 points there).
    career_relevance = 0.25 + 0.75 * (direction_rating / 100.0)
    career_direction = min(
        100.0,
        max(career_rating * career_relevance, 0.85 * direction_rating) + 0.15 * direction_rating,
    )
    potential_basis: list[str] = []
    if career_parts and any(
        lbl in label for label, _pts in career_parts
        for lbl in (
            "structured/intensive training", "training/mentoring",
            "working alongside experienced", "career progression", "early-career",
            "international/offshore",
        )
    ):
        potential_basis.append(
            "подтверждённые обучение/наставничество и карьерное направление создают ограниченный потенциал роста"
        )
    if direction_rating >= 80:
        # Evidence-backed target-domain synergy is explicitly present; it may
        # support an upper trajectory only when it is already in the advert.
        potential_basis.append(
            "подтверждённое сочетание профессионального направления/переносимых задач и развития"
        )
    potential = max(confirmed, min(100.0, max(career_direction, confirmed)))
    # Do not inflate an advert with weak target-domain duties through generic
    # training perks: limit explicit trajectory to its evidenced direction.
    if direction_rating < 50:
        potential = min(potential, max(confirmed, 55.0))
    if not is_full:
        # Stub/short advert: justified potential cannot be high without evidence.
        potential = max(confirmed, min(potential, 65.0))
    potential = round(max(0.0, min(100.0, potential)), 1)

    # --- Opportunity Confidence --------------------------------------------
    coverage = known_weight / 100.0
    completeness = 0.35
    if desc_info:
        if desc_info.get("complete") and desc_info.get("is_full"):
            completeness = 1.0
        elif desc_info.get("is_full") and not desc_info.get("truncated"):
            completeness = 0.8
        elif desc_info.get("is_full"):
            completeness = 0.6
    elif is_full:
        completeness = 0.8
    reliability = {"high": 1.0, "medium": 0.9, "low": 0.75}.get(
        str((desc_info or {}).get("source_reliability") or "medium"), 0.9,
    )
    conf_score = round(100.0 * (0.6 * coverage + 0.25 * completeness + 0.15 * reliability), 1)
    conf = "high" if conf_score >= 80 else ("medium" if conf_score >= 55 else "low")
    if not pay_known:
        # Unconfirmed pay is a material information gap: confidence cannot be high.
        conf_score = min(conf_score, 79.0)
        if conf == "high":
            conf = "medium"
    if not is_full:
        # A card/stub is not enough evidence for medium/high opportunity confidence.
        conf_score = min(conf_score, 54.0)
        conf = "low"
    conf_factors = [
        f"information coverage {int(round(coverage * 100))}% of weighted attractiveness dimensions",
        f"description completeness {int(round(completeness * 100))}%",
        f"source reliability {str((desc_info or {}).get('source_reliability') or 'medium')}",
    ]

    # Explainable summary factors (compatible list of strings)
    if potential > confirmed:
        factors.append(
            f"potential scenario: {registered_round(potential)}/100 from confirmed career direction/training "
            f"and unconfirmed package terms (not confirmed income or conditions)"
        )
        for b in potential_basis:
            _add("potential_scenario", b)
    if confirmed < 85 and potential >= 85:
        factors.append(
            "high Potential Opportunity is NOT yet confirmed attractiveness — clarify missing conditions before ranking"
        )
    details.append({
        "factor": f"confirmed opportunity {registered_round(confirmed)}/100; "
                  f"potential {registered_round(potential)}/100; confidence {conf} ({conf_score}/100)",
        "status": "summary", "evidence": None, "contribution": None,
    })
    return {
        "confirmed": int(round(confirmed)),
        "confirmed_exact": confirmed,
        "potential": int(round(potential)),
        "potential_exact": potential,
        "confidence": conf,
        "confidence_score": conf_score,
        "confidence_factors": conf_factors,
        "factors": factors[:12],
        "factor_details": details[:10],
        "unknown_conditions": list(dict.fromkeys(unknowns))[:10],
        "potential_basis": potential_basis[:6],
        "components": components,
    }


def registered_round(value: float) -> int:
    """Round a 0..100 score to the nearest integer (half up)."""
    return int(float(value) + 0.5)


def build_recommendations(groups: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Rank admissible non-Hard-Block vacancies across match/opportunity."""
    cards: list[dict[str, Any]] = []
    for gname in ("suitable_now", "needs_clarification", "excluded"):
        for card in groups.get(gname) or []:
            m = card.get("match") or {}
            if gname == "excluded":
                continue
            if m.get("recommended") is True:
                cards.append(card)

    def _key(card: dict[str, Any]) -> tuple:
        m = card.get("match") or {}
        rb = card.get("rank_basis") or {}
        conf_rank = {"high": 0, "medium": 1, "low": 2}.get(str(m.get("confidence")), 3)
        return (
            -float(m.get("ranking_score") if m.get("ranking_score") is not None else card.get("ranking_score") or 0),
            -int(m.get("candidate_match") or 0),
            -int(m.get("opportunity_value") or 0),
            conf_rank,
            int(rb.get("travel_rank") if rb.get("travel_rank") is not None else 9),
            card.get("title") or "",
            card.get("job_id") or "",
        )

    cards.sort(key=_key)
    for i, card in enumerate(cards, 1):
        card["recommendation_rank"] = i
    return cards


def _practical_group_decision(
    *,
    category: str,
    recommended: bool,
    rec_reason: str,
    hard_block: bool,
    match_status: str,
    match_confidence: str,
    candidate_match: float | None,
    opp_value: int,
    opp_potential: int,
    opp_conf: str,
    group: str,
    failed: list[dict[str, Any]],
    unknowns: list[dict[str, Any]],
    rec: dict[str, Any],
) -> tuple[str, str]:
    """Map existing verdicts to the three actionable groups.

    Recommended — thresholds met and mandatory conditions sufficiently verified.
    Promising — Verification Required — could become recommendable after salary,
    rotation, certificates, visa, education or other significant conditions are
    clarified; never presented as ready to apply.
    Not Recommended — confirmed critical obstacle, substantial professional
    drawback or low confirmed/potential attractiveness.
    """
    hard_reasons = rec.get("hard_block_reasons") or []
    if hard_block:
        return (
            "not_recommended",
            "Not Recommended — подтверждённый Hard Block: " + "; ".join(str(x) for x in hard_reasons[:2]),
        )
    if group == "excluded" or failed:
        reasons = [f"{g.get('gate')}: {g.get('reason')}" for g in failed[:3]]
        return (
            "not_recommended",
            "Not Recommended — подтверждённое препятствие/условие не выполнено: "
            + ("; ".join(reasons) or rec_reason),
        )
    unknown_gate_names = [str(g.get("gate") or "") for g in unknowns]
    unknown_non_req = [g for g in unknown_gate_names if g != "requirements"]
    desc_info = rec.get("description_completeness") or {}
    incomplete = bool(
        (not desc_info.get("is_full"))
        or desc_info.get("truncated")
        or desc_info.get("heading_truncated")
        or (
            desc_info.get("is_full")
            and not desc_info.get("has_requirements_section")
            and (desc_info.get("length") or 0) < 800
        )
    )
    preliminary = match_status in ("insufficient_evidence", "preliminary_match")
    cm = candidate_match
    unknown_conditions = rec.get("unknown_conditions") or []
    opp_gap = opp_potential - opp_value

    if recommended and category in ("excellent", "strong", "strategic"):
        if group == "suitable_now":
            return "recommended", "Recommended — " + rec_reason
        # Strategic with only compensable requirement-gate uncertainty and
        # adequate confidence remains actionable; everything else with unknown
        # mandatory conditions is deliberately left in verification.
        if (
            category == "strategic"
            and not unknown_non_req
            and match_confidence != "low"
            and set(unknown_gate_names) <= {"requirements"}
        ):
            return (
                "recommended",
                "Recommended (Strategic) — " + rec_reason
                + "; компенсируемые пробелы требований подтвердить перед подачей",
            )
        missing = (
            [str(g.get("reason") or "") for g in unknowns[:2]]
            + [str(x) for x in unknown_conditions[:2]]
        )
        return (
            "promising_verification_required",
            "Promising — Verification Required: " + rec_reason
            + " — но обязательные условия ещё не подтверждены: "
            + ("; ".join(m for m in missing if m) or "требуется проверка обязательных условий")
            + ". Не подавать до уточнения.",
        )

    # Confirmed non-compensable core gaps are a substantial professional drawback.
    if rec.get("uncompensable_gaps"):
        return (
            "not_recommended",
            "Not Recommended — подтверждённые непреодолимые профессиональные пробелы: "
            + "; ".join(str(x) for x in (rec.get("uncompensable_gaps") or [])[:3]),
        )

    promising = False
    why: list[str] = []
    if cm is not None:
        if cm >= 80 and opp_potential >= 80:
            promising = True
            why.append(
                f"Candidate Match {cm:.1f}% при высоком Potential Opportunity {opp_potential} "
                f"(Confirmed Opportunity {opp_value})"
            )
        elif cm >= 70:
            high_potential = (
                (cm >= 75 and opp_potential >= 85)
                or (cm >= 78 and opp_potential >= 80)
                or (
                    cm >= 70 and opp_potential >= 85 and opp_gap >= 10
                    and (opp_conf != "high" or match_confidence != "high" or unknown_conditions)
                )
                or (
                    (incomplete or preliminary or match_confidence == "low" or unknown_conditions)
                    and (opp_potential >= 78 or (opp_gap >= 8 and opp_potential >= 70)
                         or (preliminary and opp_potential >= 70))
                )
            )
            if high_potential:
                promising = True
                why.append(
                    f"Candidate Match {cm:.1f}% может обоснованно измениться после уточнения "
                    f"недостающих данных (Potential Opportunity {opp_potential}, "
                    f"Confirmed {opp_value}, confidence {match_confidence})"
                )
    else:
        if preliminary and opp_potential >= 78:
            promising = True
            why.append(
                f"Недостаточно доказательств для окончательного Candidate Match, но сильный "
                f"Potential Opportunity {opp_potential} требует проверки"
            )
        elif incomplete and opp_potential >= 70 and opp_gap >= 8:
            promising = True
            why.append(
                f"Неполное описание вакансии при сильных подтверждённых карьерных сигналах "
                f"(Potential Opportunity {opp_potential})"
            )

    if promising:
        missing: list[str] = []
        missing.extend(str(g.get("reason") or "") for g in unknowns[:3])
        missing.extend(str(x) for x in unknown_conditions[:3])
        if desc_info and not desc_info.get("is_full"):
            missing.append("full job description not loaded")
        if not missing:
            missing.append("salary/benefits/rotation/eligibility conditions need confirmation")
        return (
            "promising_verification_required",
            "Promising — Verification Required: " + "; ".join(why)
            + ". Требуется уточнить: " + "; ".join(dict.fromkeys(m for m in missing if m))[:260]
            + ". Не считается готовой к подаче.",
        )

    reason = rec_reason or "низкое соответствие/привлекательность"
    if cm is not None:
        reason = f"{reason}; Confirmed Opportunity {opp_value}, Potential Opportunity {opp_potential}"
    return "not_recommended", "Not Recommended — " + reason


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
    semantic_assessment: dict[str, Any] | list | None = None,
    include_matrix: bool = False,
) -> dict[str, Any]:
    """Evaluate one job with strict hard gates; return compact card + group."""
    constraints, cmeta = normalize_constraints(constraints)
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
    eval_settings = settings
    if settings is not None:
        try:
            from dataclasses import replace
            eval_settings = replace(settings, applicant=_applicant_with_owner_profile(settings))
        except Exception:  # noqa: BLE001
            eval_settings = settings

    # --- recomputed work mode / travel nature / office days / salary --------
    stored_wm = extra.get("work_mode")
    stored_wm_source = extra.get("work_mode_source")
    wm_title = f"{job.get('title') or ''} {job.get('location_text') or ''}".strip()
    classified_wm = geo.classify_work_mode(wm_title, desc) or None
    # Recompute from the live/text fields; ignore clearly stale derived metadata
    # (e.g. an old "on_site" label when the advert states mode not stated, or
    # "hybrid" when the role location explicitly says Remote and no office days exist).
    loc_low = f"{job.get('title') or ''} {job.get('location_text') or ''}".lower()
    has_onsite_evidence = bool(re.search(r"\b(?:on[-\s]?site|office[-\s]?based|in[-\s]?person|\d+\s*days?\s*(?:a|per)\s*week\s*(?:in|at)\s*(?:the\s+)?office)\b", f"{loc_low} {desc[:2500].lower()}"))
    stale_on_site = stored_wm == "on_site" and not has_onsite_evidence
    stale_hybrid_remote = (
        stored_wm == "hybrid" and classified_wm == "remote"
        and bool(re.search(r"\bremote\b", loc_low))
        and geo.extract_office_days(desc) is None
        and not re.search(r"\bhybrid\s+(?:role|working\s+arrangement|schedule)\b", desc[:2500], re.I)
    )
    stored_usable = (
        stored_wm in ("remote", "hybrid", "on_site", "field", "offshore")
        and stored_wm_source == "observed_payload"
        and not stale_on_site and not stale_hybrid_remote
    )
    explicit_wm = stored_wm if stored_usable else None
    data_conflicts: list[dict[str, Any]] = []
    # Record any conflicting stored vs recomputed work mode (source may be stale/missing);
    # the live description/location wins for the working mode, but the conflict still
    # requires a primary-source recheck gate.
    if stored_wm in ("remote", "hybrid", "on_site", "field", "offshore") and classified_wm and stored_wm != classified_wm:
        data_conflicts.append({
            "kind": "work_mode",
            "stored": stored_wm,
            "stored_source": stored_wm_source,
            "recomputed_from_description": classified_wm,
            "message": "Stored work mode conflicts with the advert description — re-check the live advert before revising the verdict",
        })
    work_mode = explicit_wm or classified_wm
    travel_info = _travel_profile(job.get("title"), desc, work_mode, explicit_wm)
    if work_mode == "field" and not travel_info["field_travel"]:
        # Generic "ground investigation"/"fieldwork" wording in an office/hybrid
        # role must not turn it into a permanent field-travel role.
        work_mode = None
    rotation_pattern = extra.get("rotation_pattern") or geo.classify_rotation_pattern(
        job.get("title") or "", desc
    )
    field_travel = bool(travel_info["field_travel"])
    office_days = geo.extract_office_days(desc)
    exp_info = _expenses_status(desc)
    expenses_paid = exp_info["status"]
    salary = _extract_salary(job, desc)
    if salary.get("conflict"):
        data_conflicts.append(salary["conflict"])
    dates = _extract_dates(job.get("title") or "", desc, now)
    entry_facts = _entry_signal(job.get("title") or "", desc)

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

    # --- 3. requirements (evidence matrix + Candidate Match) ----------------
    req_gate, req_obj, match = await evidence_mod.assess_job(
        conn,
        job_id=jid,
        title=job.get("title") or "",
        desc=desc,
        source_url=source_url,
        source=job.get("source"),
        is_full=is_full,
        cv_text=cv_text,
        cv_id=cv_id or "cv",
        cv_filename=cv_filename or "unknown.docx",
        applicant=(eval_settings.applicant if eval_settings is not None else None),
        profile_id=str(getattr(eval_settings, "profile_id", None) or "default") if eval_settings is not None else "default",
        semantic_assessment=semantic_assessment,
        data_conflicts=data_conflicts,
        include_matrix=include_matrix,
        location_text=str(job.get("location_text") or ""),
    )
    gates.append(req_gate)

    # --- 4. entry threshold / mandatory requirements level -------------------
    if constraints.get("entry_level") is True:
        cv_years = req_mod.cv_experience_years(cv_text)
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
            yrs_req = entry_facts["required_years_min"]
            if cv_years is not None and cv_years >= yrs_req:
                status = MATCH
                reason = f"Requires {yrs_req}–{entry_facts.get('required_years_max') or yrs_req} years; CV evidences ~{cv_years} years"
            elif cv_years is not None and cv_years < yrs_req:
                status = FAIL
                reason = f"Requires {yrs_req}+ years experience; CV evidences only ~{cv_years} years"
            else:
                status = UNKNOWN
                reason = f"Requires {yrs_req}–{entry_facts.get('required_years_max') or yrs_req} years experience — confirm whether minimum/transferable experience is accepted"
        else:
            status = UNKNOWN
            reason = "Experience threshold not explicitly entry-level — confirm whether low/minimal experience is accepted"
        gates.append(_gate("entry_level", status, reason, source=source_url, checked_at=checked_at,
                           facts={**entry_facts, "cv_experience_years": cv_years}))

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
    mode_conflict = any(c.get("kind") == "work_mode" for c in data_conflicts)
    effective_field_travel = field_travel and not mode_conflict
    if effective_field_travel and constraints.get("field_min_salary") is not None:
        threshold = int(constraints["field_min_salary"])
        strict_gt = bool(constraints.get("field_strict_gt", True))
        src = salary["source"]
        annual_min, annual_max = salary.get("base_annual_min"), salary.get("base_annual_max")
        sal_currency = salary.get("currency")
        if salary.get("is_day_rate"):
            status = UNKNOWN
            reason = (
                "Only a contractor/day rate is stated; it is not confirmed annual base salary — "
                f"confirm base pay meets {'>' if strict_gt else '>='}£{threshold:,}"
            )
        elif src == "aggregator_estimate":
            status = UNKNOWN
            if annual_min:
                reason = (
                    f"Only aggregator salary estimate (£{annual_min:,}) is available; it does not prove "
                    f"or disprove the required {'>' if strict_gt else '>='}£{threshold:,} employer-stated salary"
                )
            else:
                reason = f"Only aggregator salary estimate available — it does not prove the required {'>' if strict_gt else '>='}£{threshold:,} employer salary"
        elif src == "advertised" and annual_min is not None and sal_currency != "GBP":
            status = UNKNOWN
            if sal_currency:
                reason = (
                    f"Advertised salary is in {sal_currency} ({annual_min:,}), not GBP — compare/convert manually "
                    f"against the required {'>' if strict_gt else '>='}£{threshold:,} threshold"
                )
            else:
                reason = (
                    f"Advertised salary currency is unspecified ({annual_min:,}) — confirm it is GBP and meets "
                    f"{'>' if strict_gt else '>='}£{threshold:,}"
                )
        elif src == "advertised" and annual_min is not None:
            res = _salary_threshold_result(annual_min, annual_max, threshold, strict_gt)
            status, reason = res["status"], res["reason"] + f" ({salary['evidence']})"
        else:
            status = UNKNOWN
            reason = f"Field/travel role salary is not stated as a number — confirm employer-stated pay meets {'>' if strict_gt else '>='}£{threshold:,}"
        field_gate_status["field_salary"] = status
        gates.append(_gate("field_salary", status, reason, source=source_url, checked_at=checked_at,
                           facts={"salary": salary, "threshold": threshold, "strict_gt": strict_gt}))

        if constraints.get("field_requires_expenses"):
            if exp_info["status"] is True:
                field_gate_status["field_expenses"] = MATCH
                gates.append(_gate("field_expenses", MATCH,
                                   "Paid travel expenses/subsistence explicitly stated: " + (exp_info["evidence"] or ""),
                                   source=source_url, checked_at=checked_at,
                                   facts={"expenses_paid": True, "evidence": exp_info["evidence"]}))
            elif exp_info["status"] is False:
                field_gate_status["field_expenses"] = FAIL
                gates.append(_gate("field_expenses", FAIL,
                                   "Paid travel expenses are explicitly excluded/not provided: " + (exp_info["evidence"] or ""),
                                   source=source_url, checked_at=checked_at,
                                   facts={"expenses_paid": False, "evidence": exp_info["evidence"]}))
            else:
                field_gate_status["field_expenses"] = UNKNOWN
                exp_note = f" ({exp_info['evidence']})" if exp_info.get("evidence") else ""
                gates.append(_gate("field_expenses", UNKNOWN,
                                   "Paid travel expenses/subsistence not confirmed — expenses are checked separately" + exp_note,
                                   source=source_url, checked_at=checked_at,
                                   facts={"expenses_paid": None, "evidence": exp_info["evidence"]}))
    elif constraints.get("min_salary") is not None and not field_travel:
        threshold = int(constraints["min_salary"])
        strict_gt = bool(constraints.get("salary_strict_gt", False))
        src = salary["source"]
        annual_min, annual_max = salary.get("base_annual_min"), salary.get("base_annual_max")
        sal_currency = salary.get("currency")
        if salary.get("is_day_rate"):
            status = UNKNOWN
            reason = (
                "Only a contractor/day rate is stated; it is not confirmed annual base salary — "
                f"confirm base pay meets {'>' if strict_gt else '>='}£{threshold:,}"
            )
        elif src == "aggregator_estimate":
            status = UNKNOWN
            reason = (f"Only aggregator salary estimate available (£{annual_min:,}) — it does not prove or disprove "
                      f"{'>' if strict_gt else '>='}£{threshold:,}") if annual_min else (
                f"Only aggregator salary estimate available — it does not prove {'>' if strict_gt else '>='}£{threshold:,}")
        elif src == "advertised" and annual_min is not None and sal_currency != "GBP":
            status = UNKNOWN
            if sal_currency:
                reason = (
                    f"Advertised salary is in {sal_currency} ({annual_min:,}), not GBP — compare/convert manually "
                    f"against the required {'>' if strict_gt else '>='}£{threshold:,} threshold"
                )
            else:
                reason = (
                    f"Advertised salary currency is unspecified ({annual_min:,}) — confirm it is GBP and meets "
                    f"{'>' if strict_gt else '>='}£{threshold:,}"
                )
        elif src == "advertised" and annual_min is not None:
            res = _salary_threshold_result(annual_min, annual_max, threshold, strict_gt)
            status, reason = res["status"], res["reason"]
        else:
            status = UNKNOWN
            reason = f"Salary not stated as a number — confirm it meets {'strictly ' if strict_gt else 'at least '}{'£'}{threshold:,}"
        gates.append(_gate("salary", status, reason, source=source_url, checked_at=checked_at,
                           facts={"salary": salary, "threshold": threshold, "strict_gt": strict_gt}))

    # --- 7. location / office days / field travel condition -----------------
    home_geo = None
    if not constraints.get("ignore_location"):
        loc_constrained = bool(
            constraints.get("home_location") or constraints.get("home_lat") is not None
            or constraints.get("location_policy") or settings is not None
        )
        if loc_constrained:
            if constraints.get("home_lat") is None and eval_settings is not None:
                try:
                    from . import geo as geo_mod
                    home_geo = await geo_mod.home_geo(eval_settings, conn)
                except Exception:  # noqa: BLE001
                    home_geo = None
            gate = await _gate_location(
                job, constraints, eval_settings, conn, work_mode, office_days,
                effective_field_travel, field_gate_status, home_geo, checked_at, source_url,
            )
            gates.append(gate)

    # --- 8. start date vs availability --------------------------------------
    # Only an EXPLICIT availability window creates a start-date gate. Missing
    # or unnecessary dates never auto-produce clarification questions.
    avail_from_raw = constraints.get("available_from")
    max_start_months = constraints.get("max_start_months") or constraints.get("start_within_months")
    if avail_from_raw and max_start_months and dates["start_date"]:
        base_date = _parse_date_token(str(avail_from_raw))
        max_months = int(max_start_months)
        limit_date = None
        if base_date and max_months:
            y = base_date.year + (base_date.month - 1 + max_months) // 12
            mo = (base_date.month - 1 + max_months) % 12 + 1
            limit_date = date(y, mo, min(base_date.day, 28))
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

    # --- 9. training ad guard ------------------------------------------------
    if _TRAINING_RE.search(desc):
        gates.append(_gate(
            "not_training_ad", FAIL, "Paid training/course advert rather than a real job",
            source=source_url, checked_at=checked_at,
        ))

    # --- 10. unresolved conflicting data requires primary-source recheck ----
    if data_conflicts:
        gates.append(_gate(
            "data_conflict", UNKNOWN,
            "Conflicting data found — re-check the live advert/primary source before revising the verdict: "
            + "; ".join(str(c.get("message") or c.get("kind")) for c in data_conflicts[:2]),
            source=source_url, checked_at=checked_at,
            facts={"conflicts": data_conflicts},
        ))

    # --- Candidate Match + Opportunity Value + ranking category -------------
    thresholds = dict((getattr(settings, "evaluation", None) or {}) if settings else {})
    for th_key in (
        "excellent_match", "strong_match", "strategic_min_match",
        "strategic_min_opportunity", "low_match_threshold",
    ):
        if constraints.get(th_key) is not None:
            thresholds[th_key] = constraints[th_key]
    loc_gate = next((g for g in gates if g.get("gate") == "location_commute"), None)
    opp = _opportunity_assessment(
        title=job.get("title"),
        desc=desc,
        salary=salary,
        work_mode=work_mode,
        location_status=loc_gate.get("status") if loc_gate else None,
        is_full=is_full,
        constraints=cmeta,
        rotation_pattern=rotation_pattern,
        desc_info=match.get("description_completeness"),
    )
    opp_value = opp["confirmed"]
    opp_potential = opp["potential"]
    opp_conf = opp["confidence"]
    opp_factors = opp["factors"]
    contradiction, contradiction_reason = classification_contradiction(
        job.get("title"), desc,
    )
    category, tier, recommended, rec_reason = evidence_mod.categorize(match, opp_value, thresholds)
    # Legacy `recommended` stays a strict application-readiness status: a
    # confirmed failed gate must never be recommended merely because the
    # calibrated coverage percentage is high. The independent owner view list
    # is exposed separately via `view_eligible` / owner_shortlist.
    failed_gate_any = any(g.get("status") == FAIL for g in gates)
    if failed_gate_any:
        recommended = False
        if "препятств" not in rec_reason.lower() and "not recommended" not in rec_reason.lower():
            rec_reason = (rec_reason + "; подтверждённое ограничение/провал gate исключает подачу")[:320]
    # v0.5.14 unified owner rank: 55% Candidate Match + 35% confirmed OV +
    # up to 10 points evidence-backed additional potential. Kept separate from
    # legacy `recommended`/tier thresholds for viewing.
    _pre_cm_exact = match.get("candidate_match_exact")
    _pre_add = 0.0
    if _pre_cm_exact is not None and opp["potential_basis"]:
        _pre_add = min(
            selection_mod.ADDITIONAL_POTENTIAL_CAP,
            max(0.0, float(opp_potential) - float(opp_value))
            * selection_mod.ADDITIONAL_POTENTIAL_GAP_FACTOR,
        )
    ranking_score = (
        round(
            selection_mod.TOP_RANK_WEIGHTS["candidate_match"] * float(_pre_cm_exact)
            + selection_mod.TOP_RANK_WEIGHTS["opportunity_confirmed"] * float(opp_value)
            + _pre_add,
            1,
        )
        if _pre_cm_exact is not None else None
    )
    match.update({
        "opportunity_value": opp_value,
        "opportunity_confirmed": opp_value,
        "opportunity_potential": opp_potential,
        "opportunity_confidence": opp_conf,
        "opportunity_confidence_score": opp["confidence_score"],
        "opportunity_confidence_factors": opp["confidence_factors"],
        "opportunity_factors": opp_factors,
        "opportunity_factor_details": opp["factor_details"],
        "opportunity_unknowns": opp["unknown_conditions"],
        "opportunity_potential_basis": opp["potential_basis"],
        "opportunity_components": opp["components"],
        "candidate_match_band": match.get("candidate_match_band") or selection_mod.cm_band(match.get("candidate_match_exact"))[0],
        "match_category": category,
        "recommendation_tier": tier,
        "recommended": recommended,
        "ranking_score": ranking_score if ranking_score is not None else 0.0,
        "additional_potential_points": round(_pre_add, 2) if _pre_cm_exact is not None else None,
        "recommendation_reason": rec_reason,
        "classification_contradiction": contradiction,
        "classification_contradiction_reason": contradiction_reason or None,
    })
    if category in ("low", "insufficient_evidence") and match.get("confidence") == "low" and not match.get("hard_block"):
        match["priority_clarification"] = True
    if category == "insufficient_evidence":
        match["recommended"] = False
    related_opportunities = None
    agency_ref = _agency_reference(desc)
    if agency_ref and job.get("company"):
        cur = await conn.execute(
            "SELECT id, title, company, url, location_text FROM jobs "
            "WHERE id<>? AND lower(company)=lower(?) AND description LIKE ? LIMIT 4",
            (jid, job.get("company"), f"%{agency_ref}%"),
        )
        rel = [dict(r) for r in await cur.fetchall()]
        if rel:
            related_opportunities = {
                "agency_reference": agency_ref,
                "relation": "same_agency_reference_only",
                "merged": False,
                "note": (
                    "Same agency reference appears on another posting, but titles/responsibilities "
                    "differ — records are NOT merged without stronger proof; both histories stay intact."
                ),
                "items": [
                    {"job_id": r.get("id"), "title": r.get("title"),
                     "company": r.get("company"), "url": r.get("url"),
                     "location_text": r.get("location_text")}
                    for r in rel[:4]
                ],
            }

    # --- grouping ------------------------------------------------------------
    failed = [g for g in gates if g["status"] == FAIL]
    unknowns = [g for g in gates if g["status"] == UNKNOWN]
    if failed:
        group = "excluded"
    elif unknowns:
        group = "needs_clarification"
    else:
        group = "suitable_now"

    practical_group, practical_reason = _practical_group_decision(
        category=category,
        recommended=bool(recommended),
        rec_reason=rec_reason,
        hard_block=bool(match.get("hard_block")),
        match_status=str(match.get("match_status") or "evaluated"),
        match_confidence=str(match.get("confidence") or "low"),
        candidate_match=match.get("candidate_match_exact"),
        opp_value=opp_value,
        opp_potential=opp_potential,
        opp_conf=opp_conf,
        group=group,
        failed=failed,
        unknowns=unknowns,
        rec=match,
    )
    # Mandatory additional verification for promising/incomplete cases before
    # final exclusion. Confirmed Hard Blocks and confirmed failed gates (e.g.
    # mandatory salary below threshold) are never overridden here.
    desc_info = match.get("description_completeness") or {}
    match_status = str(match.get("match_status") or "evaluated")
    incomplete_desc = bool(
        desc_info.get("description_status") not in (None, "full")
        or not desc_info.get("is_full")
    )
    low_conf = match.get("confidence") == "low"
    potential_value = int(opp_potential)
    cm_val = match.get("candidate_match")
    pot_match = match.get("potential_match")
    has_uncompensable = bool(match.get("uncompensable_gaps"))
    low_conf_plausible = bool(
        low_conf
        and not has_uncompensable
        and (
            incomplete_desc
            or cm_val is None
            or float(cm_val) >= 55.0
            or (pot_match is not None and float(pot_match) >= 75.0)
        )
    )
    verification_required = bool(
        not match.get("hard_block")
        and not failed
        and not has_uncompensable
        and (
            contradiction
            or match_status in ("insufficient_evidence", "preliminary_match")
            or (
                (incomplete_desc or low_conf_plausible)
                and category in ("low", "insufficient_evidence", "preliminary_match")
                and potential_value >= 75
            )
        )
    )
    if verification_required and practical_group == "not_recommended":
        practical_group = "promising_verification_required"
        practical_reason = (
            "Promising — Verification Required: "
            + (
                f"противоречие классификации ({contradiction_reason}); требуется смысловая проверка. "
                if contradiction else
                "привлекательность/соответствие оценены по неполным или низкодостоверным данным. "
            )
            + "Перед окончательным исключением требуется целевая проверка полного официального "
            "описания, требований, актуальности кеша, разделения обязанностей и требований, "
            "альтернативных квалификаций и компенсируемости. Не считается готовой к подаче."
        )
    practical_reason = practical_reason[:280]
    match["practical_group"] = practical_group
    match["practical_group_reason"] = practical_reason
    if verification_required:
        attempts = int(extra.get("description_fetch_attempts") or 0)
        fetched_dt = parse_dt(job.get("fetched_at")) if job.get("fetched_at") else None
        if fetched_dt is not None and fetched_dt.tzinfo is None:
            fetched_dt = fetched_dt.replace(tzinfo=UTC)
        cache_fresh = bool(fetched_dt is not None and (now - fetched_dt).days <= 14)
        source_rel = str(desc_info.get("source_reliability") or "unknown")
        cls_counts = match.get("classification_summary") or {}
        duty_excluded = int(cls_counts.get("future_duty") or 0) + int(cls_counts.get("service_info") or 0)
        has_alt = any(
            (r.get("status") in ("PARTIAL_MATCH", "TRANSFERABLE_MATCH"))
            or re.search(r"\bor\s+equivalent\b|\brelated\s+(?:field|discipline)\b", str(r.get("requirement") or ""), re.I)
            for r in (match.get("evidence_matrix") or [])
        )
        has_comp = bool(match.get("compensable"))
        checks = [
            {
                "step": "full_job_description",
                "status": "complete" if (desc_info.get("is_full") and desc_info.get("description_status") == "full" and not desc_info.get("truncated")) else "missing",
                "action": "read/fetch the full official job description (fetch_job_description or browser_open)",
            },
            {
                "step": "official_source",
                "status": "confirmed" if source_rel == "high" else "verify",
                "action": "verify on the employer's official careers page / ATS",
            },
            {
                "step": "requirements_not_lost",
                "status": "complete" if (desc_info.get("has_requirements_section") and match.get("semantic_used")) else "verify",
                "action": "re-extract every essential/preferred requirement from the full JD",
            },
            {
                "step": "cache_freshness",
                "status": "fresh" if cache_fresh else "review",
                "action": "re-check that stored description/cache is current; refetch if older than 14 days",
            },
            {
                "step": "duties_vs_prerequisites",
                "status": "reviewed" if duty_excluded else "verify",
                "action": "ensure future duties/responsibilities are not treated as prerequisites",
            },
            {
                "step": "alternative_qualification",
                "status": "identified" if has_alt else "review",
                "action": "check whether 'or equivalent' / related-field / transferable qualification is acceptable",
            },
            {
                "step": "compensable_deficiency",
                "status": "identified" if has_comp else "review",
                "action": "distinguish compensable/trainable gaps from hard requirements",
            },
        ]
        max_attempts = 2
        if attempts >= max_attempts:
            next_action = (
                "Do not retry the same unavailable description; keep the vacancy in the "
                "verification/clarification queue and report the missing data honestly."
            )
        else:
            next_action = (
                "Perform up to 2 targeted checks (full official advert + requirements/source) "
                "before final exclusion; if still unavailable keep it in the verification queue."
            )
        match["verification_required"] = True
        if contradiction:
            checks[2] = {
                **checks[2],
                "action": "resolve the title/duty/programme classification contradiction: "
                + contradiction_reason,
            }
        match["verification"] = {
            "required": True,
            "fetch_attempts": attempts,
            "max_attempts": max_attempts,
            "checks": checks,
            "next_action": next_action,
        }
        if practical_group == "promising_verification_required":
            match["priority_clarification"] = True
    else:
        match["verification_required"] = False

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
            questions.append(f"Confirm paid travel expenses/subsistence separately: {g['reason']}")
        elif gate == "salary":
            questions.append(f"Confirm salary: {g['reason']}")
        elif gate == "start_date":
            questions.append(f"Confirm start date vs your availability: {g['reason']}")
        elif gate == "data_conflict":
            questions.append(f"Re-check the live advert (primary source) before relying on this verdict: {g['reason']}")
        else:
            questions.append(g["reason"])

    # --- ranking reasons (existing simple points, no new scoring system) -----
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
    if is_new_in_search is None:
        is_new_in_search = False
        seen_before = bool(first_seen and job.get("last_seen") and first_seen < job.get("last_seen"))

    # Ranking tie-breakers use verified facts: confirmed fit -> advertised income -> travel burden.
    advertised_income = salary["annual_min"] if salary["source"] == "advertised" and salary["annual_min"] else 0
    if work_mode == "remote":
        travel_rank = 0
    elif work_mode == "hybrid":
        travel_rank = 0 if (office_days is not None and office_days <= 2) else 1
    elif travel_info["travel_basis"] == "permanent":
        travel_rank = 2
    elif travel_info["travel_basis"] == "possible":
        travel_rank = 1
    elif work_mode == "on_site":
        travel_rank = 1
    else:
        travel_rank = 2
    prefs = cmeta.get("preferences") or {}
    if prefs.get("prefer_remote") and work_mode != "remote":
        travel_rank += 2
    rank_basis = {
        "verified_fit_points": points,
        "matched_gates": sum(1 for g in gates if g["status"] == MATCH),
        "advertised_annual_min": advertised_income,
        "salary_source": salary["source"],
        "travel_basis": travel_info["travel_basis"],
        "travel_rank": travel_rank,
        "unknown_count": len(unknowns),
        "ranking_preferences": prefs,
        "candidate_match": match.get("candidate_match"),
        "opportunity_value": opp_value,
        "ranking_score": ranking_score,
        "match_category": category,
        "match_confidence": match.get("confidence"),
        "recommended": recommended,
    }

    card: dict[str, Any] = {
        "job_id": jid,
        "title": job.get("title"),
        "company": job.get("company"),
        "url": source_url,
        "apply_url": job.get("apply_url"),
        "source": job.get("source"),
        "location_text": job.get("location_text"),
        "work_mode": work_mode,
        "work_mode_source": "observed_payload" if explicit_wm else ("classified" if classified_wm else None),
        "rotation_pattern": rotation_pattern,
        "travel_basis": travel_info["travel_basis"],
        "travel_evidence": travel_info["travel_evidence"],
        "office_days_per_week": office_days,
        "expenses_paid": expenses_paid,
        "expenses_evidence": exp_info.get("evidence"),
        "salary_raw": salary["raw"],
        "salary_min": salary["min"],
        "salary_max": salary["max"],
        "salary_period": salary["period"],
        "salary_currency": salary.get("currency"),
        "salary_annual_min": salary["annual_min"],
        "salary_annual_max": salary["annual_max"],
        "salary_source": salary["source"],
        "salary_evidence": salary["evidence"],
        "salary_conflict": salary.get("conflict"),
        "salary_components": salary.get("compensation_breakdown"),
        "base_salary_confirmed": bool(salary.get("base_salary_confirmed")),
        "is_day_rate": bool(salary.get("is_day_rate")),
        "salary_fixed_amount": bool(salary.get("fixed_amount")),
        "location_options": extract_location_options(desc, job.get("location_text")),
        "requirements_status": req_obj["status"],
        "requirements": req_obj,
        "candidate_match": match.get("candidate_match"),
        "candidate_match_exact": match.get("candidate_match_exact"),
        "candidate_match_band": match.get("candidate_match_band") or selection_mod.cm_band(match.get("candidate_match_exact"))[0],
        "potential_match": match.get("potential_match"),
        "match_status": match.get("match_status"),
        "match_engine_version": match.get("match_engine_version"),
        "opportunity_value": opp_value,
        "opportunity_confirmed": opp_value,
        "opportunity_potential": match.get("opportunity_potential"),
        "additional_potential_points": match.get("additional_potential_points"),
        "opportunity_confidence": opp_conf,
        "opportunity_confidence_score": opp["confidence_score"],
        "opportunity_factors": opp_factors,
        "match_confidence": match.get("confidence"),
        "match_category": category,
        "recommendation_tier": tier,
        "recommended": recommended,
        "hard_block": bool(match.get("hard_block")),
        "priority_clarification": bool(match.get("priority_clarification")),
        "ranking_score": ranking_score if ranking_score is not None else 0.0,
        "classification_contradiction": contradiction,
        "classification_contradiction_reason": contradiction_reason or None,
        "recommendation_reason": rec_reason,
        "match": match,
        "related_opportunities": related_opportunities,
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
        "data_conflicts": data_conflicts,
        "recheck_required": bool(data_conflicts),
        "previous_basis": {
            k: extra.get(k) for k in (
                "work_mode", "work_mode_source", "requirements_status", "salary_source",
                "location_status", "vacancy_closed", "closed_checked_at",
            ) if extra.get(k) is not None
        },
        "group": group,
        "practical_group": practical_group,
        "practical_group_reason": practical_reason,
        "verification_required": bool(match.get("verification_required")),
        "verification": match.get("verification"),
        "preliminary_match_range": match.get("preliminary_match_range"),
        "description_status": desc_info.get("description_status"),
        "rank_points_components": rank_reasons,
        "rank_reasons": rank_reasons,
        "rank_basis": rank_basis,
        "gates": gates,
        "unknowns": [g["reason"] for g in unknowns],
        "decisive_unknowns": [
            {"gate": g["gate"], "reason": g["reason"]} for g in unknowns
        ],
        "questions": questions,
        "excluded_reasons": [f"{g['gate']}: {g['reason']}" for g in failed],
        "description_loaded": is_full,
        "description_length": len(desc),
        "description_fingerprint": evidence_mod._sha(evidence_mod.norm_text(desc)),
        "description_excerpt": _clip(desc, 90),
        "_description_compare_text": re.sub(r"[^a-z0-9]+", " ", str(desc or "").lower())[:12000],
        "cv_id": cv_id,
        "cv_filename": cv_filename,
        "provenance": {
            "url": source_url,
            "checked_at": checked_at,
            "source_date": job.get("posted_at") or job.get("last_seen"),
            "description_chars": len(desc),
            "discovered_via": extra.get("discovered_via"),
            "manual_observation": "manual" in str(extra.get("discovered_via") or "").lower(),
        },
    }
    # v0.5.14 independent view eligibility & strict readiness are distinct.
    card["view_eligible"] = selection_mod.view_eligible_card(card)
    ready, _readiness_label, _readiness_question = selection_mod.readiness_for_card(card)
    card["ready_to_apply"] = ready
    card["owner_rank_score"] = selection_mod.owner_rank_score(card)
    match["view_eligible"] = card["view_eligible"]
    match["ready_to_apply"] = ready
    match["owner_rank_score"] = card["owner_rank_score"]
    card["match"] = match
    return {"_points": points, "card": card}


_USER_WEIGHT_ALIASES = {
    "qualification": "qualification", "candidate_match": "qualification", "match": "qualification",
    "financial": "financial", "financial_attractiveness": "financial", "pay": "financial",
    "career": "career", "career_prospects": "career", "career_potential": "career",
    "rotation": "rotation", "rotation_living": "rotation", "living": "rotation",
    "rotation_and_living_conditions": "rotation", "rotation_living_conditions": "rotation",
    "conditions": "rotation",
    "visa": "visa", "visa_logistics": "visa", "logistics": "visa",
}
_USER_RANKING_NOTE = (
    "Secondary ordering only, applied AFTER Candidate Match, Opportunity Value, "
    "Evidence Matrix and hard gates; it never changes scores, verdicts, "
    "practical_group or a confirmed Hard Block exclusion."
)


def compute_user_ranking(cards: list[dict[str, Any]], raw_weights: Any) -> dict[str, Any] | None:
    """Apply optional user weights as a secondary ranking over already evaluated cards.

    Components are read from evidence-backed fields (no new scoring system):
    qualification = Candidate Match (preliminary midpoint when only a range exists);
    financial = confirmed pay/benefits opportunity components;
    career = confirmed career opportunity component;
    rotation = confirmed arrangement component;
    visa_logistics = confirmed location/logistics component.
    Hard-blocked and not_recommended cards are never promoted; the function does
    not mutate any card. Unknown components reduce coverage_pct and are omitted
    from the weighted average rather than treated as zero.
    """
    if raw_weights is None:
        return None
    if isinstance(raw_weights, str):
        try:
            parsed = json.loads(raw_weights)
        except Exception:  # noqa: BLE001
            parsed = None
        raw_weights = parsed
    if not isinstance(raw_weights, dict) or not raw_weights:
        return {
            "weights": {}, "invalid_keys": [],
            "error": "user_ranking_weights must be an object with positive weights for "
                     "qualification/financial/career/rotation/visa",
            "order": [], "note": _USER_RANKING_NOTE,
        }
    weights: dict[str, float] = {}
    invalid: list[str] = []
    for raw_key, raw_val in raw_weights.items():
        key = _USER_WEIGHT_ALIASES.get(str(raw_key or "").strip().lower().replace("-", "_").replace(" ", "_"))
        try:
            val = float(raw_val)
        except (TypeError, ValueError):
            val = -1.0
        if not key or val < 0:
            invalid.append(str(raw_key))
            continue
        weights[key] = weights.get(key, 0.0) + val
    total_weight = sum(weights.values())
    if total_weight <= 0:
        return {
            "weights": {}, "invalid_keys": invalid,
            "error": "user_ranking_weights requires at least one positive weight",
            "order": [], "note": _USER_RANKING_NOTE,
        }
    norm = {k: round(v * 100.0 / total_weight, 1) for k, v in weights.items()}
    order: list[dict[str, Any]] = []
    excluded_hard_blocks: list[str] = []
    for card in cards:
        if not isinstance(card, dict):
            continue
        m = card.get("match") or {}
        jid = str(card.get("job_id") or "")
        if bool(m.get("hard_block") or card.get("hard_block")):
            excluded_hard_blocks.append(jid)
            continue
        comps = m.get("opportunity_components") or {}
        def _known_rating(name: str) -> float | None:
            comp = comps.get(name) if isinstance(comps, dict) else None
            if isinstance(comp, dict) and comp.get("known") and comp.get("rating") is not None:
                try:
                    return float(comp["rating"])
                except (TypeError, ValueError):
                    return None
            return None
        pay = _known_rating("pay")
        benefits = _known_rating("benefits")
        fin_parts = []
        if pay is not None:
            fin_parts.append((pay, selection_mod.OV_FACTOR_WEIGHTS["pay"]))
        if benefits is not None:
            fin_parts.append((benefits, selection_mod.OV_FACTOR_WEIGHTS["benefits"]))
        financial = (
            sum(r * w for r, w in fin_parts) / sum(w for _, w in fin_parts)
            if fin_parts else None
        )
        qual = card.get("candidate_match")
        preliminary = False
        if qual is None:
            rng = card.get("preliminary_match_range") or m.get("preliminary_match_range")
            if isinstance(rng, (list, tuple)) and len(rng) == 2:
                try:
                    qual = (float(rng[0]) + float(rng[1])) / 2.0
                    preliminary = True
                except (TypeError, ValueError):
                    qual = None
        values = {
            "qualification": float(qual) if qual is not None else None,
            "financial": financial,
            "career": _known_rating("career"),
            "rotation": _known_rating("arrangement"),
            "visa": _known_rating("location"),
        }
        known_weight = sum(norm[k] for k, v in values.items() if v is not None and k in norm)
        if known_weight <= 0:
            continue
        score = sum(norm[k] * v for k, v in values.items() if v is not None and k in norm) / known_weight
        coverage = round(known_weight, 1)
        pg = str(card.get("practical_group") or "not_recommended")
        # v0.5.14: explicit user weights are a secondary ordering over all
        # view-eligible evaluated cards. Legacy recommended=false / threshold
        # flags must not re-introduce the old hidden filter.
        view_ok = bool(card.get("view_eligible", selection_mod.view_eligible_card(card)))
        eligible = card.get("group") != "excluded" and view_ok and coverage >= 50.0
        order.append({
            "job_id": jid,
            "title": card.get("title"),
            "company": card.get("company"),
            "user_weighted_score": round(score, 1),
            "coverage_pct": coverage,
            "preliminary_qualification": preliminary,
            "eligible_secondary_ranking": eligible,
            "view_eligible": view_ok,
            "practical_group": pg,
            "candidate_match": card.get("candidate_match"),
            "opportunity_confirmed": card.get("opportunity_confirmed", card.get("opportunity_value")),
            "opportunity_potential": card.get("opportunity_potential"),
            "components": {k: (round(v, 1) if v is not None else None) for k, v in values.items()},
        })
    order.sort(key=lambda x: (
        0 if x["eligible_secondary_ranking"] else 1,
        -float(x["user_weighted_score"]),
        -float(x["coverage_pct"]),
        x["job_id"],
    ))
    rank = 0
    for item in order:
        if item["eligible_secondary_ranking"]:
            rank += 1
            item["secondary_rank"] = rank
        else:
            item["secondary_rank"] = None
    return {
        "weights": norm,
        "invalid_keys": invalid,
        "order": order,
        "excluded_hard_blocks": excluded_hard_blocks,
        "note": _USER_RANKING_NOTE,
    }


def rank_and_group(evaluated: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Rank within each group by verified fit, advertised income and travel,
    using the existing points as the fit component (no new scoring system)."""
    groups: dict[str, list[dict[str, Any]]] = {
        "suitable_now": [], "needs_clarification": [], "excluded": [],
    }
    for item in evaluated:
        card = item["card"]
        card["_points"] = item.get("_points", 0)
        groups.setdefault(card["group"], []).append(card)

    def _key(card: dict[str, Any]) -> tuple:
        rb = card.get("rank_basis") or {}
        return (
            -int(rb.get("verified_fit_points", card.get("_points", 0)) or 0),
            -int(rb.get("advertised_annual_min") or 0),
            int(rb.get("travel_rank") if rb.get("travel_rank") is not None else 9),
            int(rb.get("unknown_count") or 0),
            card.get("title") or "",
            card.get("job_id") or "",
        )

    for name, items in groups.items():
        items.sort(key=_key)
        for i, card in enumerate(items, 1):
            card["rank"] = i
            card.pop("_points", None)
    return groups
