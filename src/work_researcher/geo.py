"""Location intelligence: home base, geocoding, commute & work-mode checks.

v0.3.0 fixes:
- Separates search breadth (`uk_wide`) from candidate suitability: `uk_wide`
  allows querying UK-wide but STILL computes distance (explicitly tagged
  `distance_type='straight_line'`) and flags far/unknown-mode roles honestly.
- `work from home` inside a benefits list or hybrid clause does NOT produce
  `remote`.
- Unknown `work_mode` beyond daily_commute_miles returns `location_status='unknown'`
  (needs clarification) instead of assuming occasional commute (50 mi).
- Supports optional profile-level field thresholds (`field_min_salary`,
  `field_requires_expenses`) without hardcoding personal limits for all users.
"""

from __future__ import annotations

import math
import re

import httpx

from .config import Settings

UA = "work-researcher-mcp/0.5.12 (job-search agent; contact via config)"

# Strong remote markers (not bare "work from home" buried in benefits).
FULL_REMOTE_PAT = re.compile(
    r"\b(fully\s+remote|100%\s+remote|remote[\s-]only|work\s+from\s+anywhere|"
    r"anywhere\s+in\s+the\s+uk|permanent(?:ly)?\s+remote|home[\s-]based\s+role|"
    r"remote\s+within\s+the\s+uk|uk\s+remote|remote\s+\(uk\))\b",
    re.I,
)
REMOTE_TITLE_PAT = re.compile(r"\b(remote|home[\s-]based|wfh)\b", re.I)
BENEFITS_WFH_PAT = re.compile(
    r"(benefits|perks|we\s+offer|package)\s*[:\-]?.{0,250}\b(work(?:ing)?\s+from\s+home|wfh|remote\s+working|flexible\s+working)\b",
    re.I | re.S,
)
HYBRID_PAT = re.compile(
    r"\b(hybrid|part[\s-]remote|flexible\s+hybrid|[1-4]\s*(?:-\s*[1-4]\s*)?days?\s*(?:a|per)\s*week\s*(?:in(?:\s+the)?\s+)?(?:office|studio)|"
    r"[1-4]\s*days?\s*(?:in\s+)?office|mixed\s+(?:home|office)|on[\s-]?site\s+[1-4]\s*days?)\b",
    re.I,
)
# "based from our office ... could also support remote working" is a hybrid /
# office-first arrangement needing confirmation, NEVER fully remote.
OFFICE_WITH_REMOTE_PAT = re.compile(
    r"\b(?:based\s+from|based\s+in|office[\s-]?based|from\s+our)[^.]{0,90}"
    r"\b(?:could\s+also\s+support|may\s+also\s+support|can\s+also\s+support|support|allow(?:s)?|some)\b[^.]{0,40}"
    r"\b(?:remote\s+working|working\s+remotely|work\s+from\s+home|home\s+working)\b",
    re.I,
)
OFFICE_DAYS_RE = re.compile(
    r"\b(\d)(?:\s*(?:-|to|–)\s*(\d))?\s*days?\s*(?:a|per)\s*week\s*(?:in(?:\s+the)?\s+)?(?:office|on[\s-]?site|studio)\b",
    re.I,
)
OFFICE_DAYS_EXTRA = (
    re.compile(r"\b(\d)(?:\s*(?:-|to|–)\s*(\d))?\s*(?:office|studio|onsite|on[\s-]?site)\s+days?\s*(?:a|per)?\s*week\b", re.I),
    re.compile(r"\b(?:office|studio)\s+days?\s*[:=]\s*(\d)(?:\s*(?:-|–)\s*(\d))?\b", re.I),
    re.compile(r"\b(\d)\s*(?:-|to|–)\s*(\d)\s*days?\s*(?:a|per)\s*week\s*(?:in|at)\s*(?:the\s+)?(?:office|studio)\b", re.I),
)
ONSITE_PAT = re.compile(
    r"\b(on[\s-]?site|office[\s-]?based|site[\s-]?based|in[\s-]?person|"
    r"full[\s-]?time\s+on[\s-]?site|5\s*days?\s*(?:in\s+)?office)\b",
    re.I,
)
FIELD_PAT = re.compile(
    r"\b(field[\s-]?based|site\s+walk|site\s+visits?|fieldwork|"
    r"field\s+engineer|field\s+geologist|site\s+investigation|"
    r"ground\s+investigation|travel(?:ling)?\s+(?:across|throughout|uk[\s-]?wide|nationwide)|"
    r"nationwide\s+travel|travel\s+nationwide|"
    r"peripatetic|uk[\s-]?wide\s+travel|overnight\s+stays?|working\s+away)\b",
    re.I,
)
EXPENSES_PAT = re.compile(
    r"\b(paid\s+(?:travel\s+)?expenses?|expenses?\s+(?:and\s+subsistence\s+)?(?:are\s+|is\s+)?(?:paid|covered|reimbursed|provided)|"
    r"travel\s+(?:and\s+)?subsistence|travel\s+expenses?|paid\s+expenses|mileage\s+(?:paid|allowance)|"
    r"accommodation\s+(?:paid|provided|covered)|overnight\s+allowance|lodge\s+allowance|"
    r"company\s+(?:van|vehicle)|car\s+allowance|fuel\s+and\s+expenses?\s+cards?|disruption\s+allowance)\b",
    re.I,
)
# Explicit primary field role phrasing outranks later benefit prose such as
# "flexible and hybrid working options where duties allow".
STRONG_FIELD_PAT = re.compile(
    r"\b(?:primarily|predominantly|mainly|mostly|fully|100%)\s+field[\s-]?based\b|"
    r"\b(?:the\s+)?role\s+is\s+field[\s-]?based\b|"
    r"\bfield[\s-]?based\s+(?:role|position)\b|"
    r"\ba\s+field\s+role\b",
    re.I,
)
# Offshore-wind/renewables office roles mention "offshore" as a market, not
# as the candidate's working arrangement. Strip those phrases before testing
# for actual offshore work.
_OFFSHORE_MARKET_RE = re.compile(
    r"\boffshore\s+(?:wind|renewables?|transmission|cables?|substations?|"
    r"foundations?|development|market|sector)\b",
    re.I,
)
_OFFSHORE_TITLE_RE = re.compile(r"\boffshore\b", re.I)
_OFFSHORE_WORK_RE = re.compile(
    r"\b(?:work(?:ing)?\s+(?:primarily\s+|mainly\s+)?offshore|"
    r"offshore\s+(?:work|rotation|rotations|rota|assignment|deployment|survey|"
    r"site\s+investigation|investigation|drilling|operations|field|days?|weeks?|"
    r"survey\s+vessels?|geotechnical\s+survey|environment)|"
    r"offshore[^.]{0,50}rotational\s+schedule|"
    r"(?:based|operating|employed)\s+offshore|"
    r"onboard\s+(?:a\s+)?(?:vessel|rig|platform|ship)|"
    r"survey\s+vessels?|drilling\s+rigs?|seabed|at\s+sea)\b",
    re.I,
)
_ROTATION_RESIDENTIAL_RE = re.compile(
    r"\b(?:residential|resident(?:ial)?\s+(?:role|position|basis|contract)|"
    r"live\s+locally|local\s+resident|no\s+rotation|permanent\s+site\s+based)\b",
    re.I,
)
_ROTATION_FIFO_RE = re.compile(
    r"\b(?:fifo|fly[-\s]?in[-\s]?fly[-\s]?out|fly\s+in\s*/\s*fly\s+out)\b",
    re.I,
)
_ROTATION_RE = re.compile(
    r"\b(?:rotat(?:ion|ional)(?:\s+(?:basis|pattern|rota|schedule|work|working))?|"
    r"(?:\d{1,2})\s*(?:weeks?|days?)\s+on(?:\s*[,/]?\s*\d{1,2}\s*(?:weeks?|days?)\s+off)?|"
    r"\d{1,2}\s*/\s*\d{1,2}\s*(?:rota|rotation|days?|weeks?)|"
    r"rota\s+(?:basis|pattern|schedule))\b",
    re.I,
)


def classify_offshore_work(title: str | None, description: str | None) -> bool:
    """True when the advert describes offshore working (not merely an offshore-wind market)."""
    t = title or ""
    d = description or ""
    title_clean = _OFFSHORE_MARKET_RE.sub(" ", t)
    text_clean = _OFFSHORE_MARKET_RE.sub(" ", f"{t} {d}")
    if _OFFSHORE_WORK_RE.search(text_clean):
        # A benign "offshore wind" title already had that phrase removed; a title
        # that still says Offshore Geologist/Engineer/Technician is operational.
        return True
    return bool(_OFFSHORE_TITLE_RE.search(title_clean))


def classify_rotation_pattern(title: str | None, description: str | None) -> str | None:
    """Separate rotation/FIFO/residential work pattern from work_mode."""
    text = f"{title or ''} {description or ''}"
    if not text.strip():
        return None
    # "no rotation / residential" must not be classified as rotation.
    if _ROTATION_FIFO_RE.search(text):
        return "fifo"
    if _ROTATION_RESIDENTIAL_RE.search(text):
        return "residential"
    if _ROTATION_RE.search(text):
        return "rotation"
    return None


POSTCODE_RE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2})\b", re.I)
OUTCODE_RE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?)\b")

UK_REGIONS = {
    "north west": 25, "lancashire": 30, "cumbria": 55, "greater manchester": 35,
    "merseyside": 30, "yorkshire": 60, "north east": 80, "midlands": 90,
    "west midlands": 85, "east midlands": 90, "east anglia": 140, "east": 140,
    "london": 210, "south east": 210, "south west": 190, "wales": 100,
    "scotland": 150, "northern ireland": 200,
}


def classify_work_mode(title: str | None, description: str | None) -> str | None:
    """Classify work mode accurately without treating benefits-section WFH as remote."""
    t = title or ""
    d = description or ""
    # "Salary, hybrid days, visa terms not stated" is an unknown, not a hybrid policy.
    d = re.sub(
        r"\b(?:hybrid(?:\s+(?:days|working|work))?|remote(?:\s+working)?|work(?:ing)?\s+from\s+home|wfh)\b"
        r"[^.]{0,60}?\b(?:not\s+stated|not\s+specified|unknown|tbd)\b",
        " ", d, flags=re.I,
    )
    text = f"{t} {d}".strip()
    if not text:
        return None
    # Offshore working is a distinct mode, not generic onshore "field".
    if classify_offshore_work(t, d):
        return "offshore"

    has_hybrid = bool(HYBRID_PAT.search(text) or OFFICE_WITH_REMOTE_PAT.search(text))
    has_field = bool(FIELD_PAT.search(text))
    has_onsite = bool(ONSITE_PAT.search(text))
    has_full_remote = bool(FULL_REMOTE_PAT.search(text))
    has_title_remote = bool(REMOTE_TITLE_PAT.search(t))

    # Strip benefits-only WFH mentions before testing generic remote words.
    d_no_benefits = BENEFITS_WFH_PAT.sub(" ", d)
    text_no_benefits = f"{t} {d_no_benefits}"
    has_generic_remote = bool(re.search(r"\b(remote|home[\s-]based|work\s+from\s+home|wfh)\b", text_no_benefits, re.I))

    if STRONG_FIELD_PAT.search(text):
        return "field"
    # An explicit Remote title/location outranks generic company hybrid policy prose.
    if has_title_remote and not OFFICE_DAYS_RE.search(d) and not re.search(
        r"\b(?:hybrid\s+(?:role|working\s+arrangement|schedule)|requires?\s+(?:attending|presence)|"
        r"\d+\s*days?\s+(?:a|per)\s+week\s+(?:in|at)\s+(?:the\s+)?office)\b", d, re.I,
    ):
        return "remote"
    if has_hybrid:
        return "hybrid"
    if has_full_remote or has_title_remote:
        return "remote"
    explicit_onsite = bool(
        re.search(r"\bon-site\b", text, re.I)
        or re.search(r"\b(office[\s-]?based|5\s*days?\s*(?:in\s+)?office)\b", text, re.I)
    )
    if re.search(r"\bfield\b", t, re.I) and not explicit_onsite:
        return "field"
    if has_onsite and (explicit_onsite or not has_field):
        return "on_site"
    if has_field:
        return "field"
    if has_generic_remote and not re.search(r"\b(occasional|ad[\s-]?hoc|benefit|perk)\b.{0,20}\b(remote|wfh|work\s+from\s+home)\b", d_no_benefits, re.I):
        return "remote"
    return None


def extract_office_days(description: str | None) -> int | None:
    """Return max required office days/week if explicitly stated, else None."""
    if not description:
        return None
    candidates = []
    for pat in (OFFICE_DAYS_RE, *OFFICE_DAYS_EXTRA):
        m = pat.search(description)
        if m:
            vals = [int(g) for g in m.groups() if g and str(g).isdigit()]
            if vals:
                candidates.append(max(vals))
    return max(candidates) if candidates else None


def has_paid_expenses(description: str | None) -> bool | None:
    if not description:
        return None
    if EXPENSES_PAT.search(description):
        return True
    return None


def _haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 3958.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


async def geocode(settings: Settings, place: str | None, conn=None) -> dict | None:
    """Best-effort UK geocode: {lat, lon, name}. Cached in the locations table."""
    if not place or not place.strip():
        return None
    place = re.sub(r"\s+", " ", place).strip()
    cleaned = re.sub(r"\s*\([^)]*\)", "", place).strip() or place
    cached = None
    if conn is not None:
        cur = await conn.execute(
            "SELECT lat, lon, resolved_name FROM locations WHERE place=?", (place.lower(),)
        )
        row = await cur.fetchone()
        if row and row["lat"] is not None:
            cached = {"lat": row["lat"], "lon": row["lon"], "name": row["resolved_name"]}
    if cached is not None:
        return cached

    async def _store(lat, lon, name):
        if conn is not None and lat is not None:
            await conn.execute(
                "INSERT OR REPLACE INTO locations (place, lat, lon, resolved_name, fetched_at) "
                "VALUES (?,?,?,?,datetime('now'))",
                (place.lower(), lat, lon, name),
            )

    full_pc = POSTCODE_RE.search(place)
    outcode = OUTCODE_RE.search(place) if not full_pc else None

    def _district_name(res: dict) -> str:
        d = res.get("admin_district")
        if isinstance(d, list):
            return d[0] if d else place
        return d or place

    try:
        async with httpx.AsyncClient(
            headers={"User-Agent": UA}, timeout=8.0, follow_redirects=True
        ) as client:
            if full_pc:
                resp = await client.get(
                    f"https://api.postcodes.io/postcodes/"
                    f"{full_pc.group(1).replace(' ', '').upper()}"
                )
                if resp.status_code == 200:
                    res = resp.json().get("result")
                    if res:
                        name = _district_name(res)
                        await _store(res["latitude"], res["longitude"], name)
                        return {"lat": res["latitude"], "lon": res["longitude"], "name": name}
            if outcode and len(outcode.group(1)) >= 2:
                code = outcode.group(1).upper()
                if re.fullmatch(r"[A-Z]{1,2}\d[A-Z\d]?", code):
                    resp = await client.get(f"https://api.postcodes.io/outcodes/{code}")
                    if resp.status_code == 200:
                        res = resp.json().get("result")
                        if res:
                            name = _district_name(res)
                            await _store(res["latitude"], res["longitude"], name)
                            return {"lat": res["latitude"], "lon": res["longitude"], "name": name}
            for candidate in (cleaned, cleaned.split(",")[0].strip()):
                if not candidate:
                    continue
                resp = await client.get(
                    "https://api.postcodes.io/places", params={"q": candidate, "limit": 1}
                )
                if resp.status_code == 200:
                    results = resp.json().get("result", {})
                    places = results.get("result") if isinstance(results, dict) else results
                    if places:
                        p0 = places[0] if isinstance(places, list) else places
                        await _store(p0["latitude"], p0["longitude"], p0.get("name_1") or place)
                        return {"lat": p0["latitude"], "lon": p0["longitude"], "name": p0.get("name_1") or place}
    except Exception:  # noqa: BLE001 - geocoding is best-effort
        pass
    return None


def region_distance_hint(location_text: str, home_region_hints: list[str]) -> int | None:
    """Fallback when geocoding fails: rough miles from known UK regions."""
    low = (location_text or "").lower()
    for region, miles in UK_REGIONS.items():
        if region in low:
            return miles
    return None


def evaluate_location(
    *,
    work_mode: str | None,
    job_lat: float | None,
    job_lon: float | None,
    job_location: str | None,
    home_lat: float | None,
    home_lon: float | None,
    home_location: str | None,
    max_commute_miles: int,
    willing_to_relocate: bool,
    relocate_areas: list[str] | None = None,
    location_policy: str = "auto",
    daily_commute_miles: int = 25,
    occasional_commute_miles: int = 50,
    salary_min: float | None = None,
    salary_max: float | None = None,
    salary_source: str | None = None,
    office_days_per_week: int | None = None,
    expenses_paid: bool | None = None,
    field_min_salary: int | None = None,
    field_requires_expenses: bool = False,
    max_office_days_far: int = 2,
) -> dict:
    """Evaluate candidate location suitability.

    `uk_wide` controls search breadth, NOT suitability: distance and work-mode
    checks still run honestly and return straight_line distance metadata.
    """
    relocate_areas = relocate_areas or []
    dist = None
    distance_type = None
    if job_lat is not None and home_lat is not None:
        dist = round(_haversine(home_lat, home_lon, job_lat, job_lon))
        distance_type = "straight_line"
    else:
        hint = region_distance_hint(job_location, [home_location or ""])
        if hint is not None:
            dist = hint
            distance_type = "region_estimate"

    base = {
        "work_mode": work_mode,
        "distance_miles": dist,
        "distance_type": distance_type,
        "office_days_per_week": office_days_per_week,
        "expenses_paid": expenses_paid,
    }

    if work_mode == "remote":
        return {
            **base,
            "location_status": "ok",
            "reason": "remote — distance irrelevant",
        }

    if work_mode == "offshore":
        if location_policy in ("commute_only", "local_only", "onsite_only"):
            return {
                **base,
                "location_status": "unknown",
                "reason": "offshore/rotational role but location_policy requires daily commuting — confirm acceptance",
            }
        return {
            **base,
            "location_status": "ok",
            "reason": "offshore/rotational role — daily commute distance does not apply; confirm rotation/travel terms",
        }

    # Field roles beyond daily commute: check optional profile field thresholds
    if work_mode == "field":
        if dist is not None and dist <= daily_commute_miles:
            return {
                **base,
                "location_status": "ok",
                "reason": f"{dist} mi ({distance_type}) from {home_location} — local field role",
            }
        # Far field role: check configurable threshold (e.g. > £35,000 + expenses)
        if field_min_salary is not None:
            is_estimate = salary_source == "aggregator_estimate"
            salary_ok = bool(salary_min is not None and salary_min > field_min_salary and not is_estimate)
            if salary_min is None or is_estimate:
                return {
                    **base,
                    "location_status": "unknown",
                    "reason": f"field role ({dist or '?'} mi) — confirmed salary > £{field_min_salary:,} "
                              f"{'and expenses ' if field_requires_expenses else ''}not yet verified",
                }
            if not salary_ok:
                return {
                    **base,
                    "location_status": "mismatch",
                    "reason": f"field role ({dist or '?'} mi) salary_min £{int(salary_min):,} does not exceed £{field_min_salary:,}",
                }
        if field_requires_expenses and expenses_paid is not True:
            return {
                **base,
                "location_status": "unknown",
                "reason": f"field role ({dist or '?'} mi) — paid expenses/subsistence not confirmed",
            }
        if dist is not None and dist <= occasional_commute_miles:
            return {
                **base,
                "location_status": "ok",
                "reason": f"field role {dist} mi ({distance_type}) from {home_location}",
            }
        if location_policy == "uk_wide":
            return {
                **base,
                "location_status": "caution",
                "reason": f"uk_wide field role ({dist or '?'} mi, {distance_type}) — confirm travel/expenses",
            }
        return {
            **base,
            "location_status": "caution",
            "reason": f"field role ({dist or '?'} mi, {distance_type}) — confirm travel & expenses",
        }

    if dist is None:
        return {
            **base,
            "location_status": "unknown",
            "reason": "could not geocode job location — verify manually",
        }

    # Unknown work_mode: do NOT assume occasional commute beyond daily limit!
    if work_mode is None:
        if dist <= daily_commute_miles:
            return {
                **base,
                "location_status": "ok",
                "reason": f"{dist} mi ({distance_type}) from {home_location} (within daily {daily_commute_miles} mi; work_mode unknown)",
            }
        return {
            **base,
            "location_status": "unknown",
            "reason": f"{dist} mi ({distance_type}) from {home_location}, work_mode unknown — confirm remote/hybrid days",
        }

    # Hybrid: far commute requires confirmed <= 2 office days/week
    if work_mode == "hybrid":
        if dist <= daily_commute_miles:
            return {
                **base,
                "location_status": "ok",
                "reason": f"{dist} mi ({distance_type}) from {home_location} (within daily {daily_commute_miles} mi)",
            }
        if office_days_per_week is not None and office_days_per_week <= max_office_days_far:
            if dist <= occasional_commute_miles:
                return {
                    **base,
                    "location_status": "ok",
                    "reason": f"{dist} mi ({distance_type}) from {home_location}, {office_days_per_week} office day(s)/week",
                }
            return {
                **base,
                "location_status": "caution",
                "reason": f"{dist} mi ({distance_type}) from {home_location}, {office_days_per_week} office day(s)/week — beyond {occasional_commute_miles} mi, confirm commute",
            }
        if office_days_per_week is not None and office_days_per_week > max_office_days_far:
            return {
                **base,
                "location_status": "mismatch",
                "reason": f"{dist} mi ({distance_type}) from {home_location} with {office_days_per_week} office days/week exceeds daily {daily_commute_miles} mi",
            }
        # Office days not specified for hybrid beyond daily commute
        return {
            **base,
            "location_status": "unknown",
            "reason": f"hybrid {dist} mi ({distance_type}) from {home_location} — office days/week not confirmed",
        }

    # on_site (daily office)
    if dist <= daily_commute_miles:
        return {
            **base,
            "location_status": "ok",
            "reason": f"{dist} mi ({distance_type}) from {home_location} (within daily commute {daily_commute_miles} mi)",
        }
    if relocate_areas:
        low = (job_location or "").lower()
        if any(a.lower() in low for a in relocate_areas):
            return {
                **base,
                "location_status": "ok",
                "reason": f"{dist} mi ({distance_type}) but in a planned relocation area",
            }
    if willing_to_relocate:
        return {
            **base,
            "location_status": "caution",
            "reason": f"{dist} mi ({distance_type}) from {home_location} — relocation required (confirm)",
        }
    return {
        **base,
        "location_status": "mismatch",
        "reason": f"{dist} mi ({distance_type}) from {home_location} exceeds daily commute {daily_commute_miles} mi and job is on-site",
    }


async def home_geo(settings: Settings, conn=None) -> dict | None:
    home = settings.applicant.get("home_location") or ""
    pc = settings.applicant.get("home_postcode") or ""
    for candidate in (pc, home):
        if not candidate:
            continue
        geo = await geocode(settings, candidate, conn)
        if geo:
            return geo
    return None
