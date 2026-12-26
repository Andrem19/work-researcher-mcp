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

UA = "work-researcher-mcp/0.5.13 (job-search agent; contact via config)"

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
    r"\b(\d)(?:\s*(?:-|to|–)\s*(\d))?\s*days?\s*(?:a|per)\s*week\s*"
    r"(?:(?:in|at)\s+)?(?:the\s+|our\s+|your\s+)?(?:[A-Za-z][A-Za-z'’-]*\s+){0,3}"
    r"(?:office|on[\s-]?site|studio)\b",
    re.I,
)
OFFICE_DAYS_WORDS_RE = re.compile(
    r"\b(one|two|three|four|five|six|seven)\s*days?\s*(?:a|per)\s*week\s*"
    r"(?:(?:in|at)\s+)?(?:the\s+|our\s+|your\s+)?(?:[A-Za-z][A-Za-z'’-]*\s+){0,3}"
    r"(?:office|on[\s-]?site|studio)\b",
    re.I,
)
OFFICE_BEFORE_DAYS_RE = re.compile(
    r"\b(?:in|at)\s+(?:the\s+|our\s+|your\s+)?(?:[A-Za-z][A-Za-z'’-]*\s+){0,3}"
    r"(?:office|on[\s-]?site|studio)\b[^.;]{0,70}?\b(\d|one|two|three|four|five|six|seven)"
    r"\s*days?\s*(?:a|per)\s*week\b",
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
    r"\b(?:paid\s+(?:travel\s+)?expenses?|daily\s+expenses?|"
    r"expenses?\s+(?:and\s+subsistence\s+)?(?:are\s+|is\s+)?(?:paid|covered|reimbursed|provided)|"
    r"travel\s+(?:and\s+)?subsistence|travel\s+expenses?|paid\s+expenses|mileage\s+(?:paid|allowance)|"
    r"accommodation\s+(?:paid|provided|covered)|overnight\s+allowance|lodge\s+allowance|"
    r"fuel\s+and\s+expenses?\s+cards?|disruption\s+allowance)\b",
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
OUTCODE_RE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?)\b", re.I)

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
        for m in pat.finditer(description):
            vals = [int(g) for g in m.groups() if g and str(g).isdigit()]
            if vals:
                candidates.append(max(vals))
    words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7}
    for m in OFFICE_DAYS_WORDS_RE.finditer(description):
        val = words.get((m.group(1) or "").lower())
        if val:
            candidates.append(val)
    for m in OFFICE_BEFORE_DAYS_RE.finditer(description):
        raw = (m.group(1) or "").lower()
        val = int(raw) if raw.isdigit() else words.get(raw)
        if val:
            candidates.append(val)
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


_UK_COUNTY_REGION = {
    "greater manchester": "north west", "merseyside": "north west", "lancashire": "north west",
    "cheshire": "north west", "cumbria": "north west",
    "west yorkshire": "yorkshire and the humber", "north yorkshire": "yorkshire and the humber",
    "south yorkshire": "yorkshire and the humber", "east riding of yorkshire": "yorkshire and the humber",
    "west midlands": "west midlands", "warwickshire": "west midlands", "worcestershire": "west midlands",
    "staffordshire": "west midlands", "shropshire": "west midlands", "herefordshire": "west midlands",
    "east midlands": "east midlands", "derbyshire": "east midlands", "nottinghamshire": "east midlands",
    "leicestershire": "east midlands", "northamptonshire": "east midlands", "lincolnshire": "east midlands",
    "north east": "north east", "northumberland": "north east", "tyne and wear": "north east",
    "county durham": "north east", "durham": "north east",
    "south east": "south east", "kent": "south east", "surrey": "south east", "sussex": "south east",
    "east sussex": "south east", "west sussex": "south east", "hampshire": "south east",
    "berkshire": "south east", "oxfordshire": "south east", "buckinghamshire": "south east",
    "south west": "south west", "cornwall": "south west", "devon": "south west", "dorset": "south west",
    "somerset": "south west", "wiltshire": "south west", "gloucestershire": "south west",
    "london": "london", "greater london": "london",
    "wales": "wales", "scotland": "scotland", "northern ireland": "northern ireland",
}
_UK_COUNTRY_NAMES = {"england", "scotland", "wales", "northern ireland"}
_UK_REGION_NAMES = set(UK_REGIONS) | _UK_COUNTRY_NAMES | {
    "uk", "united kingdom", "great britain", "britain", "north west england",
    "north east england", "south east england", "south west england",
    "east of england", "east england", "yorkshire and the humber", "yorkshire",
}
_NON_GEOGRAPHIC_LOCATION_RE = re.compile(
    r"^(?:remote|fully remote|home[\s-]?based|hybrid|on[\s-]?site|field|"
    r"anywhere|nationwide|uk[\s-]?wide|flexible|work\s+from\s+home|wfh|"
    r"various|multiple\s+locations?|various\s+locations?)$", re.I,
)
_PAREN_NOISE_RE = re.compile(
    r"\b(?:hybrid|remote|on[\s-]?site|onsite|office|home[\s-]?working|homeworking|"
    r"working|work|days?|week|per|minimum|min|maximum|max|at\s+least|flexible|"
    r"also|near|undisclosed|employer\s+undisclosed|professional\s+services\s+business|"
    r"plus|with|option|optional|available|days/week|a\s+week)\b", re.I,
)


def _norm_key(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


def _clean_noise_phrase(value: str) -> str:
    return re.sub(r"\s+", " ", _PAREN_NOISE_RE.sub(" ", value or "")).strip(" ,;/-()")


def _parse_location_parts(place: str) -> tuple[str, list[str], str | None, str | None]:
    """Return (primary settlement, admin hints, full postcode, outcode)."""
    full_m = POSTCODE_RE.search(place)
    full_pc = full_m.group(1).upper() if full_m else None
    outcode = None
    base = place
    if full_m:
        base = place[:full_m.start()] + " " + place[full_m.end():]
    else:
        # An outcode is only useful as a geographic key when it is the only
        # code-like token in the location (e.g. 'Bolton BL1', 'Blackpool (FY4)').
        for m in OUTCODE_RE.finditer(place):
            code = m.group(1).upper()
            if re.fullmatch(r"[A-Z]{1,2}\d[A-Z\d]?", code):
                outcode = code
                base = place[:m.start()] + " " + place[m.end():]
                break
    parens = re.findall(r"\(([^)]*)\)", base)
    base_no_paren = re.sub(r"\([^)]*\)", " ", base)
    segments = [s.strip(" ,;/-") for s in re.split(r"[,;]|(?<!\d)/", base_no_paren) if s.strip(" ,;/-")]
    primary = segments[0] if segments else ""
    # Slash form 'North West / Fylde Coast': keep the region as primary so it
    # is recognised as a region rather than geocoded as a town.
    slash = re.match(r"^\s*(north\s+west|north\s+east|south\s+east|south\s+west|east\s+midlands|west\s+midlands|yorkshire)\s*/",
                     base_no_paren.strip(), re.I)
    if slash:
        primary = slash.group(1)
    hints: list[str] = []
    for seg in segments[1:]:
        cleaned = _clean_noise_phrase(seg)
        if cleaned:
            hints.append(cleaned)
    for block in parens:
        for part in re.split(r"[;,/]", block):
            cleaned = _clean_noise_phrase(part)
            if cleaned:
                hints.append(cleaned)
    return primary.strip(), hints, full_pc, outcode


def _is_region_only(primary: str, hints: list[str], full_pc: str | None, outcode: str | None) -> bool:
    if full_pc or outcode:
        return False
    norm = _norm_key(primary)
    if not norm:
        return True
    if _NON_GEOGRAPHIC_LOCATION_RE.fullmatch(norm):
        return True
    if norm in _UK_REGION_NAMES or norm in _UK_COUNTY_REGION:
        return True
    # 'North West England' etc. where a region/country phrase is the whole name.
    if norm in ("north west england", "north east england", "south east england", "south west england"):
        return True
    return False


def _candidate_level_score(cand: dict, hints: list[str]) -> int:
    fields = [cand.get(k) for k in ("county_unitary", "district_borough", "region", "country")]
    blob = _norm_key(" ".join(str(x) for x in fields if x))
    tokens = set(blob.split())
    best = 0
    for hint in hints:
        hn = _norm_key(hint)
        if not hn:
            continue
        htokens = set(hn.split())
        if hn in blob or (htokens and htokens <= tokens):
            best = max(best, 2)
            continue
        mapped = _UK_COUNTY_REGION.get(hn)
        region_n = _norm_key(cand.get("region") or cand.get("country") or "")
        if mapped and (region_n == mapped or mapped in tokens):
            best = max(best, 1)
            continue
        if hn in _UK_COUNTRY_NAMES and _norm_key(cand.get("country") or "") == hn:
            best = max(best, 2)
    return best


def _hint_looks_admin(hints: list[str], candidates: list[dict]) -> bool:
    known = _UK_REGION_NAMES | set(_UK_COUNTY_REGION)
    for hint in hints:
        hn = _norm_key(hint)
        if hn in known:
            return True
    for cand in candidates:
        if _candidate_level_score(cand, hints) > 0:
            return True
    return False


def _cand_to_result(cand: dict, *, precision: str, matched_code: str) -> dict:
    adm_d = cand.get("district_borough") or cand.get("admin_district") or ""
    adm_c = cand.get("county_unitary") or cand.get("admin_county") or ""
    region = cand.get("region") or ""
    country = cand.get("country") or ""
    name = cand.get("name_1") or cand.get("resolved_name") or cand.get("admin_district") or matched_code
    return {
        "lat": cand.get("latitude", cand.get("lat")),
        "lon": cand.get("longitude", cand.get("lon")),
        "name": name,
        "admin_district": adm_d if isinstance(adm_d, str) else ", ".join(adm_d or []),
        "admin_county": adm_c if isinstance(adm_c, str) else ", ".join(adm_c or []),
        "region": region if isinstance(region, str) else ", ".join(region or []),
        "country": country if isinstance(country, str) else ", ".join(country or []),
        "precision": precision,
        "matched_code": matched_code,
    }


def _cache_row_usable(row, place: str, full_pc: str | None, outcode: str | None,
                      hints: list[str], candidates_for_hints: list[dict] | None = None) -> bool:
    if row is None or row["lat"] is None or row["lon"] is None:
        return False
    keys = row.keys()
    prec = row["precision"] if "precision" in keys else None
    matched = row["matched_code"] if "matched_code" in keys else None
    if full_pc:
        want = re.sub(r"\s+", "", full_pc.upper())
        if prec == "postcode":
            return re.sub(r"\s+", "", (matched or "").upper()) == want
        # Legacy caches stored only the place string, but when the cache key
        # itself contains the exact same postcode its coordinates are safely
        # reusable (keeps old seeded caches compatible).
        return bool(prec is None and want in re.sub(r"[^A-Z0-9]", "", place.upper()))
    if outcode:
        if prec == "outcode":
            return (matched or "").upper() == outcode
        return False
    # A place-keyed cache must be validated; legacy untyped rows in the old
    # polluted cache can contain wholly wrong settlements (e.g. Bolton -> Scotland).
    if prec != "place":
        return False
    fields = {
        "county_unitary": row["admin_county"] if "admin_county" in keys else "",
        "district_borough": row["admin_district"] if "admin_district" in keys else "",
        "region": row["region"] if "region" in keys else "",
        "country": row["country"] if "country" in keys else "",
    }
    if hints:
        return _candidate_level_score(fields, hints) > 0
    return True


async def geocode(settings: Settings, place: str | None, conn=None) -> dict | None:
    """Validated UK geocode: postcode -> outcode -> admin-checked settlement.

    Returns {lat, lon, name, admin_district, admin_county, region, country,
    precision, matched_code}. Ambiguous settlements and region-only names are
    deliberately left unresolved instead of being assigned a guessed point.
    """
    if not place or not place.strip():
        return None
    place = re.sub(r"\s+", " ", place).strip()
    primary, hints, full_pc, outcode = _parse_location_parts(place)
    if _is_region_only(primary, hints, full_pc, outcode):
        return None
    if not primary and not full_pc and not outcode:
        return None
    cached = None
    if conn is not None:
        cur = await conn.execute(
            "SELECT * FROM locations WHERE place=?", (place.lower(),)
        )
        row = await cur.fetchone()
        if row and _cache_row_usable(row, place, full_pc, outcode, hints):
            row_prec = row["precision"] if "precision" in row.keys() else None
            cached = {
                "lat": row["lat"], "lon": row["lon"], "name": row["resolved_name"],
                "admin_district": row["admin_district"] if "admin_district" in row.keys() else "",
                "admin_county": row["admin_county"] if "admin_county" in row.keys() else "",
                "region": row["region"] if "region" in row.keys() else "",
                "country": row["country"] if "country" in row.keys() else "",
                "precision": row_prec or ("postcode" if full_pc else "outcode" if outcode else "place"),
                "matched_code": (row["matched_code"] if "matched_code" in row.keys() else "") or (full_pc.upper() if full_pc else (outcode or "")),
            }
    if cached is not None:
        return cached

    async def _store(res: dict) -> dict:
        if conn is not None and res.get("lat") is not None:
            await conn.execute(
                "INSERT OR REPLACE INTO locations "
                "(place, lat, lon, resolved_name, fetched_at, admin_district, admin_county, "
                " region, country, precision, matched_code) "
                "VALUES (?,?,?,?,datetime('now'),?,?,?,?,?,?)",
                (
                    place.lower(), res.get("lat"), res.get("lon"), res.get("name"),
                    res.get("admin_district") or "", res.get("admin_county") or "",
                    res.get("region") or "", res.get("country") or "",
                    res.get("precision") or "", res.get("matched_code") or "",
                ),
            )
        return res

    try:
        async with httpx.AsyncClient(
            headers={"User-Agent": UA}, timeout=8.0, follow_redirects=True
        ) as client:
            if full_pc:
                resp = await client.get(
                    f"https://api.postcodes.io/postcodes/"
                    f"{full_pc.replace(' ', '').upper()}"
                )
                if resp.status_code == 200:
                    res = resp.json().get("result")
                    if res:
                        out = _cand_to_result(res, precision="postcode", matched_code=full_pc.upper())
                        return await _store(out)
                # A supplied full postcode that does not resolve must not fall
                # through to a same-named settlement elsewhere in the UK.
                return None
            if outcode:
                resp = await client.get(f"https://api.postcodes.io/outcodes/{outcode}")
                if resp.status_code == 200:
                    res = resp.json().get("result")
                    if res:
                        ad = res.get("admin_district") or []
                        ac = res.get("admin_county") or []
                        out = _cand_to_result({
                            **res,
                            "district_borough": ad[0] if isinstance(ad, list) and ad else ad,
                            "county_unitary": ac[0] if isinstance(ac, list) and ac else ac,
                            "region": res.get("region") or "",
                            "country": (res.get("country") or [""])[0] if isinstance(res.get("country"), list) else res.get("country") or "",
                            "latitude": res.get("latitude"), "longitude": res.get("longitude"),
                            "name_1": (ad[0] if isinstance(ad, list) and ad else outcode),
                        }, precision="outcode", matched_code=outcode)
                        return await _store(out)
                return None
            if not primary:
                return None
            resp = await client.get(
                "https://api.postcodes.io/places", params={"q": primary, "limit": 100}
            )
            if resp.status_code != 200:
                return None
            results = resp.json().get("result", {})
            places = results.get("result") if isinstance(results, dict) else results
            if not places:
                return None
            if not isinstance(places, list):
                places = [places]
            # Exact settlement name only; never silently accept a fuzzy match
            # such as Fylde -> Poulton-le-Fylde.
            pkey = _norm_key(primary)
            exact = [p for p in places if _norm_key(p.get("name_1") or "") == pkey]
            if not exact:
                return None
            chosen: list[dict] = []
            if hints:
                scored = [(p, _candidate_level_score(p, hints)) for p in exact]
                best = max((s for _p, s in scored), default=0)
                if best > 0:
                    chosen = [p for p, s in scored if s == best]
                elif _hint_looks_admin(hints, exact):
                    # The advert names a county/region/country but no exact
                    # candidate lies there — stay unresolved.
                    return None
                else:
                    chosen = exact
            else:
                chosen = exact
            if len(chosen) == 1:
                p0 = chosen[0]
            else:
                # Without a county/postcode, only a uniquely unambiguous
                # city/town can be resolved; multiple same-name towns stay unknown.
                major = [p for p in chosen if str(p.get("local_type") or "").lower() in ("city", "town")]
                if len(major) == 1:
                    p0 = major[0]
                elif len(chosen) == 1:
                    p0 = chosen[0]
                else:
                    return None
            out = _cand_to_result(p0, precision="place", matched_code=p0.get("outcode") or "")
            if out.get("lat") is None or out.get("lon") is None:
                return None
            return await _store(out)
    except Exception:  # noqa: BLE001 - geocoding is best-effort
        pass
    return None


def region_distance_hint(location_text: str, home_region_hints: list[str]) -> int | None:
    """Fallback when geocoding fails: rough miles from known UK regions."""
    low = (location_text or "").lower()
    for region, miles in UK_REGIONS.items():
        if region in low and "north weston" not in low:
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
    geocode_precision: str | None = None,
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

    straight_line = dist if distance_type == "straight_line" else None
    # Separate the verifiable straight-line distance from a labelled road-trip
    # estimate. 1.27 is a generic UK detour factor, NOT a routing result; gates
    # still fail only on verifiable straight-line facts and never on this estimate.
    journey_est = round(straight_line * 1.27, 1) if straight_line is not None else None
    base = {
        "work_mode": work_mode,
        "distance_miles": dist,
        "distance_type": distance_type,
        "straight_line_miles": straight_line,
        "estimated_journey_miles": journey_est,
        "journey_distance_type": "road_estimate_from_straight_line" if journey_est is not None else None,
        "distance_precision": geocode_precision or ("region" if distance_type == "region_estimate" else None),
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

    if distance_type == "region_estimate":
        return {
            **base,
            "location_status": "unknown",
            "reason": (
                f"Only a region/area-level location is stated ({job_location or 'unknown area'}; "
                f"rough region hint {dist} mi is not a verified settlement) — confirm the exact town "
                "and commute instead of treating the region as a local address"
            ),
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
