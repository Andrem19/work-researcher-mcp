"""Text normalization, salary parsing, hashing, relevance helpers."""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime

_WS = re.compile(r"\s+")
STOPWORDS = {
    "a", "an", "the", "and", "or", "of", "in", "for", "to", "with", "at",
    "by", "on", "senior", "junior", "graduate", "lead", "uk", "ltd", "limited",
}

_CUR_PREFIX = (
    r"(?:(?:(?:US|CA|AU|NZ|SG|HK|C|A|S)\$|£|€|\$|\b(?:GBP|USD|EUR|CAD|AUD|NZD|SGD|HKD|"
    r"CHF|NOK|SEK|DKK|AED|SAR|QAR|KWD|OMR|BHD|INR|JPY|CNY|ZAR|PLN)\b)\s*)?"
)
_SAL_PATTERNS = [
    # £30,000 - £40,000 per annum | $300 - $400 per day | CAD 70,000 to CAD 90,000 a year
    (
        re.compile(
            _CUR_PREFIX + r"([\d,]+(?:\.\d+)?)\s*(?:-|–|to)\s*" + _CUR_PREFIX
            + r"([\d,]+(?:\.\d+)?)\s*(?:/|per\s+|a\s+|an\s+)?"
            r"(annum|year|yearly|month|monthly|week|weekly|day|daily|hour|hr|hourly)",
            re.I,
        ),
        "range",
    ),
    # £45,000 per annum | 45000/year | USD 90,000 a year
    (
        re.compile(
            _CUR_PREFIX + r"([\d,]+(?:\.\d+)?)\s*(?:/|per\s+|a\s+|an\s+)?"
            r"(annum|year|yearly|month|monthly|week|weekly|day|daily|hour|hr|hourly)\b",
            re.I,
        ),
        "single",
    ),
]

_PERIOD_CANON = {
    "annum": "year", "year": "year", "yearly": "year",
    "month": "month", "monthly": "month",
    "week": "week", "weekly": "week",
    "day": "day", "daily": "day",
    "hour": "hour", "hr": "hour", "hourly": "hour",
}

_HOURLY_ANNUALISE = {"hour": 37.5 * 52, "day": 250, "week": 52, "month": 12}


def clean(text: str | None) -> str:
    if not text:
        return ""
    return _WS.sub(" ", text).strip()


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9\s-]", "", (text or "").lower())
    return re.sub(r"[\s-]+", "-", s).strip("-")


def query_terms(query: str) -> list[str]:
    """Meaningful lowercase terms from a query, stopwords removed."""
    words = re.findall(r"[a-zA-Z+#.]{2,}", (query or "").lower())
    return [w for w in words if w not in STOPWORDS]


_GERMAN_GENDER_MARKER = re.compile(r"\b(?:m|w|d|f|x)(?:\s*/\s*(?:m|w|d|f|x)){2}\b")
_TERM_EXPANSIONS = {
    "mwd": ("measurement while drilling", "measurement-while-drilling", "mlwd",
            "measurement logging while drilling"),
    "lwd": ("logging while drilling", "logging-while-drilling"),
    "fifo": ("fly in fly out", "fly-in-fly-out"),
    "cpt": ("cone penetration test", "cone penetration testing"),
    "gi": ("ground investigation",),
    "geoscience": ("geolog", "earth science", "geophysic"),
    "geoscientist": ("geolog", "geoscience", "geophysic"),
    "geologist": ("geolog", "geoscience"),
    "geology": ("geolog", "geoscience"),
    "geological": ("geolog", "geoscience"),
    "engineering": ("engineer",),
    "engineer": ("engineering",),
}


def term_coverage(terms: list[str], text: str | None) -> float:
    """Fraction of query terms present in text at token boundaries.

    German gender suffixes (m/w/d, w/m/d, m/f/d) are stripped so a search for
    the abbreviation MWD cannot match unrelated German adverts. Common
    abbreviations also match their expanded phrasing (MWD -> Measurement While
    Drilling), while a single incidental keyword yields only partial coverage
    (never a full match and never an automatic drop on its own).
    """
    if not terms:
        return 0.0
    hay = _GERMAN_GENDER_MARKER.sub(" ", (text or "").lower())
    matched = 0
    for term in terms:
        variants = (term, *_TERM_EXPANSIONS.get(term, ()))
        if any(
            re.search(r"(?<![a-z0-9])" + re.escape(v), hay)
            for v in variants if v
        ):
            matched += 1
    return matched / len(terms)


_SHORTHAND_RANGE = re.compile(
    _CUR_PREFIX + r"(\d[\d,]*(?:\.\d+)?)\s*([kK])?\s*(?:-|–|to)\s*" + _CUR_PREFIX
    + r"(\d[\d,]*(?:\.\d+)?)\s*([kK])(?:\s*(?:/|per\s+|a\s+|an\s+)?"
    r"(annum|year|yearly))?",
    re.I,
)
_SHORTHAND_SINGLE = re.compile(
    _CUR_PREFIX + r"(\d[\d,]*(?:\.\d+)?)\s*([kK])(?:\s*(?:/|per\s+|a\s+|an\s+)?"
    r"(annum|year|yearly))?",
    re.I,
)

_CURRENCY_RES = (
    ("USD", re.compile(r"(?:US\$|\bUSD\b|\bUS\s+dollars?\b)", re.I)),
    ("CAD", re.compile(r"(?:CA\$|C\$|\bCAD\b|\bCanadian\s+dollars?\b)", re.I)),
    ("AUD", re.compile(r"(?:AU\$|A\$|\bAUD\b|\bAustralian\s+dollars?\b)", re.I)),
    ("NZD", re.compile(r"(?:NZ\$|\bNZD\b|\bNew\s+Zealand\s+dollars?\b)", re.I)),
    ("SGD", re.compile(r"(?:SG\$|S\$|\bSGD\b)", re.I)),
    ("HKD", re.compile(r"(?:HK\$|\bHKD\b)", re.I)),
    ("GBP", re.compile(r"(?:£|\bGBP\b|\bUK£\b|\bPounds?\s+sterling\b)", re.I)),
    ("EUR", re.compile(r"(?:€|\bEUR\b|\bEuros?\b)", re.I)),
    ("CHF", re.compile(r"(?:\bCHF\b|\bSwiss\s+francs?\b)", re.I)),
    ("NOK", re.compile(r"\bNOK\b", re.I)),
    ("SEK", re.compile(r"\bSEK\b", re.I)),
    ("DKK", re.compile(r"\bDKK\b", re.I)),
    ("AED", re.compile(r"\bAED\b|\bUAE\s+dirhams?\b", re.I)),
    ("SAR", re.compile(r"\bSAR\b|\bSaudi\s+riyals?\b", re.I)),
    ("QAR", re.compile(r"\bQAR\b", re.I)),
    ("KWD", re.compile(r"\bKWD\b", re.I)),
    ("OMR", re.compile(r"\bOMR\b", re.I)),
    ("BHD", re.compile(r"\bBHD\b", re.I)),
    ("INR", re.compile(r"(?:₹|\bINR\b)", re.I)),
    ("JPY", re.compile(r"(?:¥|\bJPY\b)", re.I)),
    ("CNY", re.compile(r"\bCNY\b|\bRMB\b", re.I)),
    ("ZAR", re.compile(r"\bZAR\b", re.I)),
    ("PLN", re.compile(r"(?:zł|\bPLN\b)", re.I)),
    ("USD", re.compile(r"(?:US\$|\$|\bdollars?\b)", re.I)),
)


def detect_currency(text: str | None) -> str | None:
    """Best-effort ISO-4217 currency code from an advert/salary string; None if absent."""
    if not text:
        return None
    for code, rx in _CURRENCY_RES:
        if rx.search(text):
            return code
    return None


def currency_code(token: str | None) -> str | None:
    if not token:
        return None
    t = token.strip()
    mapping = {
        "£": "GBP", "GBP": "GBP", "UK£": "GBP",
        "€": "EUR", "EUR": "EUR",
        "$": "USD", "US$": "USD", "USD": "USD", "C$": "CAD", "CA$": "CAD",
        "CAD": "CAD", "A$": "AUD", "AU$": "AUD", "AUD": "AUD",
        "NZ$": "NZD", "NZD": "NZD", "S$": "SGD", "SG$": "SGD", "SGD": "SGD",
        "HK$": "HKD", "HKD": "HKD", "CHF": "CHF", "NOK": "NOK", "SEK": "SEK",
        "DKK": "DKK", "AED": "AED", "SAR": "SAR", "QAR": "QAR", "KWD": "KWD",
        "OMR": "OMR", "BHD": "BHD", "INR": "INR", "₹": "INR", "JPY": "JPY",
        "¥": "JPY", "CNY": "CNY", "ZAR": "ZAR", "PLN": "PLN", "zł": "PLN",
    }
    return mapping.get(t.upper() if len(t) <= 3 else t) or mapping.get(t)


def parse_salary(raw: str | None) -> tuple[float | None, float | None, str | None]:
    """Return (min, max, period) parsed from a raw salary string.

    Supports ranges like "£34–39k", "£34k - £39k", "£33,000-£40,000 per year"
    and single values such as "£39k" / "£41,593 per year (Adzuna estimate)".
    """
    if not raw:
        return None, None, None
    text = clean(raw)
    m = _SHORTHAND_RANGE.search(text)
    if m:
        try:
            lo = float(m.group(1).replace(",", ""))
            hi = float(m.group(3).replace(",", ""))
            if m.group(2) or lo < 1000:
                lo *= 1000
            hi *= 1000
            unit = (m.group(5) or "").lower()
            period = _PERIOD_CANON.get(unit, "year") if unit else "year"
            return lo, hi, period
        except ValueError:
            pass
    for pattern, kind in _SAL_PATTERNS:
        m = pattern.search(text)
        if not m:
            continue
        if kind == "range":
            lo = float(m.group(1).replace(",", ""))
            hi = float(m.group(2).replace(",", ""))
            period = _PERIOD_CANON.get((m.group(3) or "").lower())
        else:
            lo = float(m.group(1).replace(",", ""))
            hi = None
            period = _PERIOD_CANON.get((m.group(2) or "").lower())
        # "£300 per day" vs "£300,000" heuristics: tiny numbers imply hour/day rates
        if period == "year" and lo and lo < 3000:
            period = "week" if lo < 400 else "month"
        return lo, hi, period
    m = _SHORTHAND_SINGLE.search(text)
    if m:
        try:
            lo = float(m.group(1).replace(",", "")) * 1000
            unit = (m.group(3) or "").lower()
            period = _PERIOD_CANON.get(unit, "year") if unit else "year"
            return lo, None, period
        except ValueError:
            pass
    return None, None, None


_ESTIMATE_ABBR_RE = re.compile(r"\best\.?\b", re.I)


def is_salary_estimate_text(raw: str | None) -> bool:
    """True for aggregator estimate labels, including the "Est." abbreviation."""
    low = (raw or "").lower()
    return "estimate" in low or "predicted" in low or bool(_ESTIMATE_ABBR_RE.search(low))


def annualise(amount: float | None, period: str | None) -> float | None:
    if amount is None:
        return None
    if period in _HOURLY_ANNUALISE:
        return round(amount * _HOURLY_ANNUALISE[period])
    return round(amount)


def job_hash(title: str | None, company: str | None, location: str | None,
             salary_min: float | None, external_id: str | None = None) -> str:
    """Stable cross-source dedup key: normalized title|company|location|salary.

    When a reliable external identity (e.g. indeed::jk=... or req id) is
    provided explicitly for disambiguation, include it so distinct listings
    that happen to share title/company/location/salary never collapse before
    dedup runs.
    """
    t = re.sub(r"[^a-z0-9]", "", (title or "").lower())[:60]
    c = re.sub(r"[^a-z0-9]", "", (company or "").lower())[:40]
    l = re.sub(r"[^a-z0-9]", "", (location or "").lower())[:30]
    s = f"{salary_min:.0f}" if salary_min else ""
    base = f"{t}|{c}|{l}|{s}"
    if external_id:
        base = f"{base}|ext={external_id.lower()}"
    return hashlib.sha1(base.encode()).hexdigest()[:16]


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        pass
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d %B %Y"):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None
