"""Job Review PWA publication pipeline for Work Researcher v0.5.15.

This module turns persisted, evidence-checked search evaluations into a
long-lived draft, validates the card fields and publishes one schema v1.0 JSON
report to the private Job Review PWA.  It never imports the neighbouring PWA
application; compatibility is enforced locally and verified in integration
tests against the real PWA validator.

Design rules:
- deterministic extraction from stored facts (company, salary, locations,
  work mode, office days, exact CM/OV, source URL) — the model never retypes
  numeric facts or links;
- agent enrichment is restricted to meaningful Russian text, requirements and
  source-referenced clarifications; it can never override ranks, scores, IDs,
  destination URL or auth;
- every POST uses a fixed installed destination, HTTPS certificate
  verification, no redirects, one immutable request snapshot and one stable
  external_report_id; retries reuse the exact same body/ID.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import math
import os
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import persistence as db
from . import selection as selection_mod
from . import seller
from .evidence_match import ENGINE_VERSION, build_competence_profile
from .textutils import now_iso

SCHEMA_VERSION = "1.0"
DEFAULT_BASE_URL = "https://devbot.remart.ovh/job"
API_PATH = "/api/v1/reports"
PUBLIC_REPORT_PATH = "/r/"
MAX_JOBS = 100
MAX_BODY_BYTES = 2 * 1024 * 1024
DEFAULT_TOP_N = 10
MAX_REQUIREMENT_ITEMS = 200
MAX_REQUIREMENT_LEN = 4000

REPORT_KEYS = (
    "schema_version", "external_report_id", "title", "searched_at", "area",
    "coverage", "coverage_note_ru", "is_demo", "jobs",
)
JOB_KEYS = (
    "job_id", "rank", "title", "title_is_working", "company", "advertiser_type",
    "sector", "agency_name", "locations", "work_mode", "office_days_per_week",
    "schedule_note_ru", "salary", "candidate_match", "opportunity_value",
    "summary_ru", "why_ru", "check_ru", "requirements", "source_url",
)
SALARY_KEYS = ("kind", "currency", "period", "minimum", "maximum", "raw")
REQUIREMENTS_KEYS = ("coverage", "required", "preferred", "unspecified")
ENRICHMENT_KEYS = {
    "job_id", "summary_ru", "why_ru", "check_ru", "requirements", "title",
    "title_is_working", "company", "agency_name", "advertiser_type", "sector",
    "locations", "work_mode", "office_days_per_week", "schedule_note_ru",
    "salary", "source_url", "clarifications",
}
FORBIDDEN_UPDATE_KEYS = {
    "rank", "candidate_match", "opportunity_value", "candidate_match_exact",
    "opportunity_confirmed", "owner_rank_score", "search_id", "search_ids",
    "evaluation_key", "base_url", "publish_key", "authorization", "headers",
    "report_id", "url", "external_report_id", "job_count", "cv_id", "cv_text",
}

COVERAGE_VALUES = ("complete", "partial", "unknown")
ADVERTISER_TYPES = ("direct", "agency", "unknown")
SECTORS = ("private", "public", "nonprofit", "unknown")
WORK_MODES = ("remote", "hybrid", "onsite", "field", "mixed", "unknown")
SALARY_KINDS = ("employer", "estimate", "unknown")
SALARY_PERIODS = ("year", "month", "week", "day", "hour", "unknown")

_RFC3339_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$"
)
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")
_CODE_LEAK_RE = re.compile(
    r"\b(?:match_status|evaluation_key|owner_rank_score|evidence_matrix|job_id|"
    r"external_report_id|recommended\s*=|CM\s*\d|OV\s*\d|candidate_match|"
    r"opportunity_confirmed|gate\s*[:=]|publish_job_report)\b",
    re.I,
)
_PERCENT_RE = re.compile(r"\d+(?:[.,]\d+)?\s*%")
_URL_RE = re.compile(r"https?://", re.I)
_TECH_TOKEN_RE = re.compile(
    r"\b(?:sql|python|java|javascript|typescript|power\s*bi|tableau|excel|vba|dax|"
    r"ssrs|ssis|snowflake|databricks|azure|aws|gcp|etl|elt|api|gis|arcgis|qgis|"
    r"postgis|ags|equis|ags4|modflow|matlab|r|docker|kubernetes|terraform|"
    r"linux|git|node\.?js|react|angular|c#|c\+\+|\.net|php|ruby|go|rust|"
    r"devops|qa|sdet|selenium|playwright|cypress|pytest|jira|agile|scrum|"
    r"sql\s+server|oracle|postgres(?:ql)?|mysql|mongodb|spark|kafka|airflow|"
    r"dbt|power\s*automate|power\s*apps|sharepoint|dynamics|msa|bsc|msc|phd|"
    r"cbiol|meng|beng|hnd|hnd|chartered|ceng|iema|cieem|dbs|sc|security\s+check)\b",
    re.I,
)


class ReportError(Exception):
    """Structured, secret-free publication error."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        next_action: str | None = None,
        details: list[dict[str, Any]] | None = None,
        retryable: bool = False,
        **extra: Any,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.next_action = next_action
        self.details = details or []
        self.retryable = retryable
        self.extra = extra

    def payload(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": False,
            "error": self.message,
            "code": self.code,
            "retryable": bool(self.retryable),
        }
        if self.next_action:
            out["next_action"] = self.next_action
        if self.details:
            out["details"] = self.details
        out.update(self.extra)
        return out


# ---------------------------------------------------------------------------
# Configuration, secret resolution and HTTP destination
# ---------------------------------------------------------------------------

def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _constraints_hash(constraints: dict[str, Any] | None) -> str:
    raw = json.dumps(constraints or {}, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def resolve_base_url(settings) -> str:
    """Resolve the fixed Job Review base URL (env override is for local tests)."""
    raw = (os.environ.get("JOB_REVIEW_BASE_URL") or DEFAULT_BASE_URL).strip().rstrip("/")
    parsed = urlsplit(raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https":
        if not parsed.netloc:
            raise ReportError("invalid_destination", "Некорректный адрес Job Review.")
        return raw
    if parsed.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return raw
    raise ReportError(
        "invalid_destination",
        "Адрес Job Review должен использовать HTTPS (HTTP допускается только для локального тестового приёмника).",
    )


def resolve_publish_key(settings) -> tuple[str | None, str | None]:
    """Return (secret, source) without ever logging or returning the value."""
    env_val = (os.environ.get("JOB_REVIEW_PUBLISH_KEY") or "").strip()
    if env_val:
        return env_val, "env:JOB_REVIEW_PUBLISH_KEY"
    candidates: list[Path] = []
    env_file = (os.environ.get("JOB_REVIEW_PUBLISH_KEY_FILE") or "").strip()
    if env_file:
        candidates.append(Path(env_file))
    config_path = Path(getattr(settings, "config_path", "")) if getattr(settings, "config_path", None) else None
    if config_path is not None:
        base = config_path if config_path.is_absolute() else Path.cwd() / config_path
        candidates.append(base.parent / "secrets" / "job_review_publish_key.txt")
    # Project-local default is also checked for installed/doctor runs.
    candidates.append(Path(__file__).resolve().parents[2] / "secrets" / "job_review_publish_key.txt")
    seen: set[str] = set()
    for path in candidates:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        try:
            if path.is_file():
                val = path.read_text(encoding="utf-8").strip()
                if val:
                    return val, f"file:{path.name}"
        except OSError:
            continue
    return None, None


def publish_config_status(settings) -> dict[str, Any]:
    """Safe status object for get_status (never exposes key material)."""
    try:
        base_url = resolve_base_url(settings)
    except ReportError:
        base_url = None
    key, source = resolve_publish_key(settings)
    return {
        "base_url": base_url,
        "api_path": API_PATH,
        "schema_version": SCHEMA_VERSION,
        "publish_key_configured": bool(key),
        "publish_key_source": source,
        "https_certificate_verification": True,
        "redirects_allowed": False,
    }


def _published_url(base_url: str, report_id: str) -> str:
    return base_url.rstrip("/") + PUBLIC_REPORT_PATH + report_id


# ---------------------------------------------------------------------------
# Text quality and Russian card-field helpers
# ---------------------------------------------------------------------------

def _cyrillic_ratio(text: str) -> float:
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return 0.0
    cyr = sum(1 for ch in letters if "а" <= ch.lower() <= "я" or ch.lower() == "ё")
    return cyr / len(letters)


def _sentence_count(text: str) -> int:
    parts = [p.strip() for p in re.split(r"(?<=[.!?…])\s+", text.strip()) if p.strip()]
    return len(parts) or (1 if text.strip() else 0)


def text_quality_issues(field: str, text: str | None) -> list[str]:
    """Validate Russian card text; returns human-readable issues (empty = ok)."""
    if text is None:
        return []
    if not isinstance(text, str):
        return [f"{field}: ожидается строка"]
    s = text.strip()
    if not s:
        return [f"{field}: пустой текст"]
    issues: list[str] = []
    if _URL_RE.search(s):
        issues.append(f"{field}: не должен содержать ссылки")
    if _CODE_LEAK_RE.search(s):
        issues.append(f"{field}: технический код/показатель MCP не должен попадать в карточку")
    if not _CYRILLIC_RE.search(s) or _cyrillic_ratio(s) < 0.25:
        issues.append(f"{field}: текст должен быть содержательным на русском языке")
    if field == "summary_ru":
        if len(s) < 60:
            issues.append("summary_ru: описание обязанностей слишком короткое")
        n = _sentence_count(s)
        if n < 2 or n > 4:
            issues.append("summary_ru: ожидается 2–4 предложения об обязанностях")
        if re.search(r"^\s*(?:требования|requirements)\s*:", s, re.I):
            issues.append("summary_ru: не копируйте список требований")
        if re.search(r"\b(?:моё резюме|мой cv|в моём резюме|я имею опыт)\b", s, re.I):
            issues.append("summary_ru: не должен содержать биографию кандидата")
    elif field == "why_ru":
        n = _sentence_count(s)
        if n < 1 or n > 2:
            issues.append("why_ru: ожидается 1–2 конкретных предложения")
        if len(s) < 25:
            issues.append("why_ru: слишком коротко")
        if _PERCENT_RE.search(s):
            issues.append("why_ru: не перечисляйте проценты/баллы шаблонно")
    elif field == "check_ru":
        n = _sentence_count(s)
        if n < 1 or n > 3:
            issues.append("check_ru: ожидается 1–3 предложения об открытом вопросе/риске")
        if len(s) < 15:
            issues.append("check_ru: слишком коротко")
    return issues


def _strip_salutation(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def auto_check_ru(card: dict[str, Any], history: dict[str, Any] | None = None) -> str | None:
    """Build a concrete Russian check/open-question text from stored facts."""
    items: list[str] = []
    hist = history or {}
    possible = list(hist.get("possible_matches") or [])
    if possible and not (hist.get("confirmed_matches") or hist.get("evidence_matches")):
        items.append(
            "возможно, вы уже откликались на эту вакансию (совпадение по названию/компании; "
            "заявка требует сверки, но не считается подтверждённой)"
        )
    gates = list(card.get("gates") or [])
    by_gate: dict[str, dict[str, Any]] = {}
    for g in gates:
        if isinstance(g, dict):
            by_gate[str(g.get("gate") or "")] = g
    conflict = card.get("salary_conflict") or (card.get("match") or {}).get("salary_conflict")
    if conflict:
        items.append("в источнике противоречивые данные о зарплате — проверьте первоисточник")
    unknown_gate_text = {
        "vacancy_open": "проверьте, что вакансия ещё открыта на первоисточнике",
        "requirements": "сверьте обязательные требования к опыту и квалификации с полным описанием",
        "entry_level": "уточните, принимают ли кандидатов с минимальным опытом или без опыта",
        "direct_employer": "подтвердите на сайте работодателя/ATS, что это прямой работодатель, а не агентство",
        "location_commute": "уточните офисные дни и допустимость расположения/формата работы",
        "field_salary": "запросите подтверждённую базовую зарплату работодателя (оценка агрегатора не подтверждает оклад)",
        "field_expenses": "уточните, оплачиваются ли командировки, выезды и сопутствующие расходы",
        "salary": "уточните подтверждённый размер оклада у работодателя",
        "start_date": "уточните дату старта относительно вашей доступности",
        "data_conflict": "перепроверьте первоисточник из-за расхождения сохранённых данных",
    }
    for gate_name, text in unknown_gate_text.items():
        g = by_gate.get(gate_name)
        if g and str(g.get("status") or "").upper() == "UNKNOWN":
            items.append(text)
    match = card.get("match") if isinstance(card.get("match"), dict) else {}
    if not items:
        gaps = [str(x) for x in (match.get("missing") or card.get("missing") or []) if x]
        if gaps:
            return "Уточнить, насколько строго работодатель требует: " + "; ".join(gaps[:2])[:220] + "."
        return None
    # Possible repeat match always leads; then the most material gate question.
    text = "Сначала уточнить: " + "; ".join(items[:3][:3]) + "."
    return text[:900]


def auto_why_ru(card: dict[str, Any]) -> str | None:
    """Build a concise factual why-list reason from confirmed structured facts."""
    bits: list[str] = []
    salary_src = str(card.get("salary_source") or "")
    lo = card.get("salary_annual_min")
    hi = card.get("salary_annual_max")
    period = _salary_period(card.get("salary_period"))
    if salary_src == "advertised" and card.get("salary_min") is not None:
        raw_lo = card.get("salary_min")
        raw_hi = card.get("salary_max")
        currency = str(card.get("salary_currency") or "GBP")
        if currency == "GBP" and not card.get("salary_conflict"):
            if period == "day":
                bits.append(f"подтверждённая ставка £{_fmt_money(raw_lo)}" + (
                    f"–£{_fmt_money(raw_hi)} в день" if raw_hi is not None and raw_hi != raw_lo else " в день"
                ))
            elif period in ("year", "unknown", None):
                bits.append(f"подтверждённый оклад работодателя £{_fmt_money(raw_lo)}" + (
                    f"–£{_fmt_money(raw_hi)} в год" if raw_hi is not None and raw_hi != raw_lo else " в год"
                ))
    wm = str(card.get("work_mode") or "")
    office = _office_days_from_card(card)
    if wm == "remote":
        bits.append("полностью удалённый формат")
    elif wm == "hybrid":
        if office:
            bits.append(
                f"гибридный формат, {office[0]} дн. в офисе" if office[0] == office[1]
                else f"гибридный формат, {office[0]}–{office[1]} дн. в офисе"
            )
        else:
            bits.append("гибридный формат")
    elif wm == "field":
        bits.append("полевой формат работы")
    elif wm == "onsite":
        bits.append("работа в офисе/на площадке")
    desc = str(card.get("description_text") or card.get("description") or "")
    if desc and re.search(
        r"\b(?:training|mentor(?:ing|ship)?|development programme|study support|"
        r"career progression|funded qualification|chartership support)\b", desc, re.I,
    ):
        bits.append("в объявлении заявлены обучение и развитие")
    if not bits:
        return None
    text = "; ".join(bits[:3])
    text = text[0].upper() + text[1:] + "."
    return text


def _fmt_money(value: Any) -> str:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    if abs(num - round(num)) < 1e-6:
        return f"{int(round(num)):,}"
    return f"{num:,.2f}".rstrip("0").rstrip(".")


def _salary_period(value: Any) -> str:
    raw = str(value or "").strip().lower()
    return {
        "annum": "year", "annual": "year", "per annum": "year", "pa": "year", "yearly": "year",
        "monthly": "month", "per month": "month",
        "weekly": "week", "per week": "week",
        "daily": "day", "per day": "day", "day rate": "day",
        "hourly": "hour", "per hour": "hour",
    }.get(raw, raw if raw in SALARY_PERIODS else "unknown")


def _office_days_from_card(card: dict[str, Any]) -> list[int] | None:
    if isinstance(card.get("office_days_interval"), list) and len(card["office_days_interval"]) == 2:
        return [int(card["office_days_interval"][0]), int(card["office_days_interval"][1])]
    val = card.get("office_days_per_week")
    if isinstance(val, list) and len(val) == 2:
        return [int(val[0]), int(val[1])]
    if isinstance(val, int) and not isinstance(val, bool) and 0 <= val <= 7:
        return [val, val]
    return None


# ---------------------------------------------------------------------------
# Structured field extraction (explicit allow-list conversion)
# ---------------------------------------------------------------------------

def extract_office_days_interval(description: str | None, card_value: Any = None) -> list[int] | None:
    """Parse an explicit office-days interval [min, max] from the advert.

    Never derives the remainder of the week and never confuses days worked from
    home with office days.  Unknown stays None.
    """
    text = re.sub(r"\s+", " ", str(description or ""))
    if text:
        patterns = [
            r"\b(\d+)(?:\s*(?:-|–|—|to)\s*(\d+))?\s*(?:days?|day)\s*(?:(?:a|per)\s*week\s*)?(?:in|at)\s+(?:the\s+)?(?:[a-z][\w'-]+\s+){0,2}office\b",
            r"\b(?:in|at)\s+(?:the\s+)?(?:[a-z][\w'-]+\s+){0,2}office[^.;]{0,25}?\b(\d+)(?:\s*(?:-|–|—|to)\s*(\d+))?\s*(?:days?|day)(?:\s*(?:a|per)\s*week)?\b",
            r"\boffice[-\s]?based[^.;]{0,30}?\b(\d+)(?:\s*(?:-|–|—|to)\s*(\d+))?\s*(?:days?|day)(?:\s*(?:a|per)\s*week)?\b",
            r"\b(\d+)(?:\s*(?:-|–|—|to)\s*(\d+))?\s*(?:days?|day)\s*(?:office|in\s+office)\b",
        ]
        found: list[tuple[int, int]] = []
        for pat in patterns:
            for m in re.finditer(pat, text, re.I):
                context = text[max(0, m.start() - 35):m.end() + 35].lower()
                span = m.group(0).lower()
                # Skip a phrase that describes home days rather than office days.
                if re.search(r"\b(?:from|at|working\s+from)\s+home\b", span) and not re.search(
                    r"\boffice\b", span
                ):
                    continue
                lo_s = m.group(1)
                hi_s = m.group(2) if m.lastindex and m.lastindex >= 2 else None
                try:
                    lo = int(lo_s)
                    hi = int(hi_s) if hi_s else lo
                except (TypeError, ValueError):
                    continue
                if not (0 <= lo <= hi <= 7):
                    continue
                # Reject a bare "x days a week" phrase matched only by the lookahead
                # when it actually talks about home working ("3 days from home").
                if re.search(r"\b" + re.escape(lo_s) + r"\s*days?\b[^.;]{0,25}\b(?:from|at)\s+home\b", context):
                    continue
                found.append((lo, hi))
        if found:
            # Deterministic: strongest explicit office phrase; ranges take the
            # widest stated boundary if the advert genuinely mentions variants.
            fixed = [f for f in found if f[0] == f[1]]
            if len({tuple(f) for f in fixed}) == 1 and len(found) == len(fixed):
                return [fixed[0][0], fixed[0][1]]
            return [min(f[0] for f in found), max(f[1] for f in found)]
    if isinstance(card_value, list) and len(card_value) == 2:
        try:
            lo, hi = int(card_value[0]), int(card_value[1])
            if 0 <= lo <= hi <= 7:
                return [lo, hi]
        except (TypeError, ValueError):
            return None
    if isinstance(card_value, int) and not isinstance(card_value, bool) and 0 <= card_value <= 7:
        return [card_value, card_value]
    return None


def _clean_url(url: Any) -> str | None:
    if not isinstance(url, str):
        return None
    u = url.strip()
    if not u or len(u) > 2048:
        return None
    if any(ch.isspace() or ord(ch) < 32 or ch == "\\" for ch in u):
        return None
    try:
        parsed = urlsplit(u)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    if not parsed.netloc or not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    try:
        _ = parsed.port
    except ValueError:
        return None
    return u


def _pick_source_url(job: dict[str, Any], card: dict[str, Any]) -> str | None:
    candidates = [
        job.get("apply_url"), job.get("url"),
        card.get("apply_url"), card.get("url"),
    ]
    for cand in candidates:
        cleaned = _clean_url(cand)
        if cleaned:
            return cleaned
    return None


def _salary_object(card: dict[str, Any]) -> dict[str, Any] | None:
    raw = str(card.get("salary_raw") or "").strip()
    source = str(card.get("salary_source") or "").lower()
    conflict = card.get("salary_conflict")
    min_v = card.get("salary_min")
    max_v = card.get("salary_max")
    currency = str(card.get("salary_currency") or "").strip().upper()
    if currency and not _CURRENCY_RE.match(currency):
        currency = ""
    period = _salary_period(card.get("salary_period"))
    kind = "unknown"
    if conflict:
        kind = "unknown"
    elif source == "aggregator_estimate":
        kind = "estimate"
    elif source in ("advertised", "employer"):
        kind = "employer"
    elif card.get("base_salary_confirmed"):
        kind = "employer"
    # Numeric bounds require a valid currency and sane numbers. If currency is
    # unknown we never invent one; keep the raw text and unknown kind.
    lo = _num(min_v)
    hi = _num(max_v)
    if (lo is not None or hi is not None) and not currency:
        lo = hi = None
    if conflict:
        lo = hi = None
    if lo is not None and hi is not None and lo > hi:
        lo, hi = hi, lo
    if kind == "unknown" and lo is None and hi is None and not raw:
        return None
    if kind == "unknown" and raw and not re.search(r"\d", raw):
        return {
            "kind": "unknown", "currency": currency or None,
            "period": "unknown", "minimum": None, "maximum": None, "raw": raw[:300],
        }
    per = period if period in SALARY_PERIODS else "unknown"
    return {
        "kind": kind,
        "currency": currency or None,
        "period": per,
        "minimum": lo,
        "maximum": hi,
        "raw": raw[:300] if raw else None,
    }


def _num(value: Any) -> int | float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    if abs(f - round(f)) < 1e-6:
        return int(round(f))
    return round(f, 2)


def _source_url_host(url: str | None) -> str:
    if not url:
        return ""
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def infer_sector(job: dict[str, Any], description: str, source_url: str | None) -> str:
    """Conservative sector inference from explicit public/nonprofit evidence only."""
    host = _source_url_host(source_url)
    text = f"{job.get('company') or ''}\n{description or ''}"
    if host.endswith("jobs.nhs.uk") or host.endswith("civilservicejobs.service.gov.uk"):
        return "public"
    if re.search(
        r"\b(?:nhs|national\s+health\s+service|government|civil\s+service|"
        r"local\s+authority|city\s+council|county\s+council|borough\s+council|"
        r"university|college|police\s+(?:service|constabulary)|fire\s+and\s+rescue|"
        r"department\s+for\s+[a-z]+|ministry\s+of\s+[a-z]+)\b",
        text, re.I,
    ):
        return "public"
    if re.search(r"\b(?:registered\s+charity|charitable\s+organisation|not[-\s]?for[-\s]?profit|non[-\s]?profit)\b", text, re.I):
        return "nonprofit"
    return "unknown"


def _advertiser_fields(
    job: dict[str, Any], description: str, source_url: str | None, card: dict[str, Any],
) -> dict[str, Any]:
    company = str(job.get("company") or "").strip() or None
    extra: dict[str, Any] = {}
    try:
        extra = json.loads(job.get("extra") or "{}")
    except (TypeError, ValueError):
        extra = {}
    posted_by, posted_reason, posted_conf = seller.classify_detailed(
        company, description, extra.get("recruiter"), source_url,
    )
    advertiser_type = "unknown"
    if posted_by == "agency":
        advertiser_type = "agency"
    elif posted_by == "employer" and posted_conf == "confirmed":
        advertiser_type = "direct"
    elif str(card.get("posted_by") or "") == "agency":
        advertiser_type = "agency"
    elif str(card.get("posted_by") or "") == "employer" and str(card.get("posted_by_confidence") or "") == "confirmed":
        advertiser_type = "direct"
    agency_name = company if advertiser_type == "agency" else None
    end_employer = company if advertiser_type != "agency" else None
    if advertiser_type == "unknown":
        end_employer = company
    return {
        "company": end_employer,
        "agency_name": agency_name,
        "advertiser_type": advertiser_type,
        "advertiser_reason": posted_reason,
        "advertiser_confidence": posted_conf,
    }


def _locations_from_job(job: dict[str, Any], card: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for cand in list(card.get("location_options") or []):
        if isinstance(cand, str) and cand.strip() and cand.strip() not in out:
            out.append(cand.strip())
    if not out:
        loc = str(job.get("location_text") or card.get("location_text") or "").strip()
        if loc:
            parts = [p.strip(" ,.-") for p in re.split(r"\s*[/|;]\s*|\s+or\s+", loc, flags=re.I) if p.strip(" ,.-")]
            out = parts or [loc]
    return out[:50]


def _work_mode_from_job(job: dict[str, Any], card: dict[str, Any]) -> str:
    extra: dict[str, Any] = {}
    try:
        extra = json.loads(job.get("extra") or "{}")
    except (TypeError, ValueError):
        extra = {}
    modes = extra.get("work_modes")
    if isinstance(modes, list):
        norm = {_map_work_mode(m) for m in modes if _map_work_mode(m) not in ("unknown",)}
        if len(norm) > 1:
            return "mixed"
    wm = card.get("work_mode")
    return _map_work_mode(wm)


def _map_work_mode(value: Any) -> str:
    raw = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if raw in ("remote", "work_from_home", "wfh"):
        return "remote"
    if raw in ("hybrid",):
        return "hybrid"
    if raw in ("on_site", "onsite", "office", "office_based"):
        return "onsite"
    if raw in ("field", "field_based", "offshore"):
        return "field"
    if raw in ("mixed", "multi", "various"):
        return "mixed"
    return "unknown"


def _schedule_note_ru(card: dict[str, Any]) -> str | None:
    rotation = str(card.get("rotation_pattern") or "").strip().lower()
    wm = str(card.get("work_mode") or "").lower()
    if wm == "offshore" or rotation in ("rotation", "fifo"):
        return "Вахтовый/ротационный график — уточните цикл и условия выездов."
    if card.get("travel_basis") == "permanent":
        return "Предполагаются регулярные полевые выезды/командировки — уточните их частоту и оплату."
    return None


def extract_base_fields(
    *,
    job: dict[str, Any],
    card: dict[str, Any],
    description: str,
    history: dict[str, Any] | None,
) -> dict[str, Any]:
    """Explicit conversion from stored MCP structures to allowed PWA fields."""
    source_url = _pick_source_url(job, card)
    adv = _advertiser_fields(job, description, source_url, card)
    mode = _work_mode_from_job(job, card)
    office_days = extract_office_days_interval(description, card.get("office_days_per_week"))
    match = card.get("match") if isinstance(card.get("match"), dict) else {}
    cm = match.get("candidate_match_exact")
    if cm is None:
        cm = card.get("candidate_match_exact")
    ov = card.get("opportunity_confirmed")
    if ov is None:
        ov = match.get("opportunity_confirmed")
    if ov is None:
        ov = card.get("opportunity_value")
    summary = str(card.get("summary_ru") or "").strip() or None
    why = str(card.get("why_ru") or "").strip() or auto_why_ru({**card, "description_text": description})
    check = str(card.get("check_ru") or "").strip() or auto_check_ru(card, history)
    title = str(job.get("title") or card.get("title") or "").strip()
    return {
        "job_id": str(job.get("id") or card.get("job_id") or ""),
        "title": title,
        "title_is_working": False,
        "company": adv["company"],
        "agency_name": adv["agency_name"],
        "advertiser_type": adv["advertiser_type"],
        "sector": infer_sector(job, description, source_url),
        "locations": _locations_from_job(job, card),
        "work_mode": mode,
        "office_days_per_week": office_days,
        "schedule_note_ru": _schedule_note_ru(card),
        "salary": _salary_object(card),
        "candidate_match": _num(cm) if cm is not None else None,
        "opportunity_value": _num(ov) if ov is not None else None,
        "summary_ru": summary,
        "why_ru": why,
        "check_ru": check,
        "requirements": None,
        "source_url": source_url,
    }


# ---------------------------------------------------------------------------
# Requirements source extraction and validation
# ---------------------------------------------------------------------------

_DUTY_ONLY_TYPES = {
    "future_duty", "service_info", "service_information", "company_info",
    "benefit", "benefits", "company_benefit", "duty",
}


def _has_tech_token(text: str, tok: str) -> bool:
    """Boundary-aware tech token presence (so single-letter R/go/SC do not
    match arbitrary English words or break the alternative-split guard)."""
    if not tok:
        return False
    esc = re.escape(tok)
    left = r"(?<![a-z0-9])" if tok[:1].isalnum() else ""
    right = r"(?![a-z0-9])" if tok[-1:].isalnum() else ""
    return re.search(left + esc + right, text, re.I) is not None


def requirements_reference_from_payload(
    payload: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Return every stored requirement/condition row (for agent review)."""
    if not isinstance(payload, dict):
        return []
    out: list[dict[str, Any]] = []
    for kind, rows in (("requirement", payload.get("rows") or []), ("condition", payload.get("conditions") or [])):
        for r in rows:
            if not isinstance(r, dict):
                continue
            original = str(r.get("original_text") or "").strip()
            normalized = str(r.get("normalized") or "").strip()
            if not original and not normalized:
                continue
            out.append({
                "matrix_kind": kind,
                "id": r.get("id"),
                "original_text": original[:4000],
                "normalized": normalized[:1000],
                "category": r.get("category"),
                "status": r.get("status"),
                "requirement_type": r.get("requirement_type"),
                "dimension": r.get("dimension"),
                "source": r.get("source"),
                "explicit_requirement": r.get("explicit_requirement"),
                "scored": r.get("scored"),
            })
    return out


def _hint_requirement_category(row: dict[str, Any]) -> str:
    text = f"{row.get('original_text') or ''} {row.get('normalized') or ''}".lower()
    if re.search(
        r"\b(?:desirable|preferred|advantage(?:ous)?|nice\s+to\s+have|a\s+plus|bonus|"
        r"ideally|may\s+also\s+have|some\s+or\s+all|not\s+essential)\b",
        text,
    ):
        return "preferred"
    if re.search(
        r"\b(?:must\s+(?:have|be)|essential|required|mandatory|minimum\s+of|"
        r"you\s+will\s+need|need\s+to\s+have|is\s+required|are\s+required|"
        r"qualification|eligibility|right\s+to\s+work|dbs|security\s+check)\b",
        text,
    ):
        return "required"
    if row.get("category") == "A" and row.get("matrix_kind") == "condition":
        return "required"
    if row.get("category") == "D" and row.get("explicit_requirement"):
        return "preferred"
    return "unspecified"


def requirements_draft_from_payload(payload: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Deduplicated reference list of employer requirements for the agent."""
    ref = requirements_reference_from_payload(payload)
    seen: set[str] = set()
    draft: list[dict[str, Any]] = []
    for row in ref:
        if str(row.get("requirement_type") or "") in _DUTY_ONLY_TYPES:
            continue
        norm = re.sub(r"\s+", " ", str(row.get("normalized") or row.get("original_text") or "").lower()).strip()
        if not norm or norm in seen:
            continue
        seen.add(norm)
        draft.append({
            "id": row.get("id"),
            "original_text": row.get("original_text"),
            "normalized": row.get("normalized"),
            "category": row.get("category"),
            "status": row.get("status"),
            "requirement_type": row.get("requirement_type"),
            "suggested_bucket": _hint_requirement_category(row),
        })
    return draft


def validate_requirements(
    value: Any,
    *,
    description: str,
    payload: dict[str, Any] | None,
    card: dict[str, Any],
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Validate agent-provided Russian requirements against advert + matrix."""
    issues: list[dict[str, Any]] = []
    if value is None:
        return None, issues
    if not isinstance(value, dict):
        return None, [{"path": "requirements", "reason": "Ожидается объект требований."}]
    unknown_keys = set(value) - set(REQUIREMENTS_KEYS)
    if unknown_keys:
        issues.append({"path": "requirements", "reason": "Неизвестные поля: " + ", ".join(sorted(unknown_keys))})
    coverage = value.get("coverage", "unknown")
    if coverage not in COVERAGE_VALUES:
        issues.append({"path": "requirements.coverage", "reason": "Допустимо complete/partial/unknown."})
        coverage = "unknown"
    out: dict[str, Any] = {"coverage": coverage, "required": [], "preferred": [], "unspecified": []}
    seen: dict[str, str] = {}
    for bucket in ("required", "preferred", "unspecified"):
        raw_list = value.get(bucket)
        if raw_list is None:
            raw_list = []
        if not isinstance(raw_list, list):
            issues.append({"path": f"requirements.{bucket}", "reason": "Ожидается массив строк."})
            continue
        if len(raw_list) > MAX_REQUIREMENT_ITEMS:
            issues.append({"path": f"requirements.{bucket}", "reason": f"Допустимо не более {MAX_REQUIREMENT_ITEMS} пунктов."})
        for idx, item in enumerate(raw_list):
            path = f"requirements.{bucket}[{idx}]"
            if not isinstance(item, str):
                issues.append({"path": path, "reason": "Ожидается строка."})
                continue
            s = item.strip()
            if not s:
                issues.append({"path": path, "reason": "Пустой пункт."})
                continue
            if len(s) > MAX_REQUIREMENT_LEN:
                issues.append({"path": path, "reason": "Пункт длиннее 4000 символов."})
                continue
            if "\x00" in s:
                issues.append({"path": path, "reason": "Недопустимый нулевой символ."})
                continue
            if not _CYRILLIC_RE.search(s) or _cyrillic_ratio(s) < 0.15:
                issues.append({"path": path, "reason": "Требование должно быть сформулировано на русском языке."})
                continue
            key = re.sub(r"\s+", " ", s.lower()).strip(" .;")
            if key in seen:
                issues.append({"path": path, "reason": f"Дубликат требования из {seen[key]}."})
                continue
            seen[key] = f"requirements.{bucket}[{idx}]"
            out[bucket].append(s)
    # Cross-category duplicates.
    all_items: list[tuple[str, str]] = []
    for bucket in ("required", "preferred", "unspecified"):
        for item in out[bucket]:
            all_items.append((bucket, item))
    # Coverage sanity: complete requires a full cleaned description and matrix.
    desc_info = (payload or {}).get("desc_info") or (card.get("match") or {}).get("description_completeness") or {}
    full_ok = bool(desc_info.get("is_full", True)) and str(desc_info.get("description_status") or "full") == "full"
    if desc_info.get("truncated") or desc_info.get("heading_truncated") or desc_info.get("complete") is False:
        full_ok = False
    if not description or len(description) < 350:
        full_ok = False
    rows = list((payload or {}).get("rows") or []) + list((payload or {}).get("conditions") or [])
    total_items = len(out["required"]) + len(out["preferred"]) + len(out["unspecified"])
    if coverage == "complete" and not full_ok:
        issues.append({
            "path": "requirements.coverage",
            "reason": "Полное описание не подтверждено; укажите partial и все известные пункты.",
        })
        out["coverage"] = "partial"
    if coverage == "complete" and total_items == 0 and rows:
        issues.append({
            "path": "requirements.coverage",
            "reason": "При полном описании список требований пуст; сверьте матрицу и описание.",
        })
        out["coverage"] = "unknown"
    # Completeness sanity check against the full matrix: count is not treated
    # as the number of requirements (matrix rows can be internal checks or
    # duplicates), but a complete answer covering far fewer distinct
    # requirement rows than stored is suspicious and must be reviewed.
    if coverage == "complete" and rows:
        dist: set[str] = set()
        for r in rows:
            if str(r.get("requirement_type") or "") in _DUTY_ONLY_TYPES:
                continue
            norm = re.sub(r"\s+", " ", str(r.get("normalized") or r.get("original_text") or "").lower()).strip()
            if norm:
                dist.add(norm)
        if len(dist) >= 4 and total_items < max(1, int(0.5 * len(dist))):
            issues.append({
                "path": "requirements.coverage",
                "reason": (
                    f"Перенесено {total_items} пунктов при {len(dist)} различных требованиях в полной матрице; "
                    "сверьте описание и матрицу, перенесите все требования (или укажите partial)."
                ),
            })
    if coverage == "unknown" and total_items > 0:
        issues.append({
            "path": "requirements.coverage",
            "reason": "Пункты переданы, но coverage=unknown; укажите partial/complete.",
        })
    # Verify substantive tokens/numbers in supplied items are grounded in the
    # advert/matrix text (guards typos and invented requirements).
    source_text = f"{description}\n" + "\n".join(
        f"{r.get('original_text') or ''} {r.get('normalized') or ''}" for r in rows
    )
    source_low = source_text.lower()
    for bucket, item in all_items:
        path = seen.get(re.sub(r"\s+", " ", item.lower()).strip(" .;"), f"requirements.{bucket}")
        missing_tokens: list[str] = []
        for num in re.findall(r"\b\d+(?:[.,]\d+)?\b", item):
            digits = num.rstrip(".,")
            if digits and digits not in source_text:
                missing_tokens.append(digits)
        for m in _TECH_TOKEN_RE.finditer(item):
            tok = re.sub(r"\s+", " ", m.group(0).lower())
            if not _has_tech_token(source_low, tok):
                missing_tokens.append(m.group(0))
        if missing_tokens:
            issues.append({
                "path": path,
                "reason": "Нет подтверждения в описании/матрице для: " + ", ".join(dict.fromkeys(missing_tokens[:4])),
            })
    # Alternative-as-one-requirement guard: "SQL or Python" must not become two
    # separate mandatory items.
    alt_sources: list[tuple[str, list[str]]] = []
    for r in rows:
        raw = f"{r.get('original_text') or ''} {r.get('normalized') or ''}"
        if re.search(r"\bor\b|\bили\b", raw, re.I):
            tokens = [m.group(0) for m in _TECH_TOKEN_RE.finditer(raw)]
            uniq = list(dict.fromkeys(t.lower() for t in tokens))
            if len(uniq) >= 2:
                alt_sources.append((raw.lower(), uniq))
    for _src, toks in alt_sources:
        split_buckets = []
        for bucket in ("required", "preferred", "unspecified"):
            for item in out[bucket]:
                low = item.lower()
                matched = [t for t in toks if _has_tech_token(low, t)]
                if len(matched) == 1 and not re.search(r"\b(?:или|либо|or)\b", low):
                    split_buckets.append((bucket, item, matched[0]))
        if len(split_buckets) >= 2:
            issues.append({
                "path": "requirements",
                "reason": "Альтернатива из описания разбита на отдельные требования; оставьте один пункт с «или».",
            })
            break
    return out, issues


# ---------------------------------------------------------------------------
# Local schema v1.0 validation (mirrors the PWA contract without importing it)
# ---------------------------------------------------------------------------

def validate_report_local(report: dict[str, Any]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []

    def add(path: str, reason: str) -> None:
        if len(issues) < 150:
            issues.append({"path": path, "reason": reason})

    if not isinstance(report, dict):
        return [{"path": "$", "reason": "Ожидается JSON-объект отчёта."}]
    for k in report:
        if k not in REPORT_KEYS:
            add(f"$.{k}", "Неизвестное поле.")
    if report.get("schema_version") != SCHEMA_VERSION:
        add("$.schema_version", 'Поддерживается только версия схемы "1.0".')

    def req_str(path: str, key: str, max_len: int, *, root: dict | None = None) -> str | None:
        obj = report if root is None else root
        val = obj.get(key)
        if not isinstance(val, str) or not val.strip():
            add(path, "Поле обязательно и должно быть непустой строкой.")
            return None
        if len(val) > max_len:
            add(path, f"Длина не должна превышать {max_len} символов.")
            return None
        if "\x00" in val:
            add(path, "Недопустимый нулевой символ.")
            return None
        return val

    req_str("$.external_report_id", "external_report_id", 200)
    req_str("$.title", "title", 500)
    searched_at = req_str("$.searched_at", "searched_at", 64)
    if searched_at and not _RFC3339_RE.match(searched_at):
        add("$.searched_at", "Ожидается ISO 8601 с обязательным часовым поясом (Z или ±HH:MM).")
    area = report.get("area")
    if area is not None and (not isinstance(area, str) or len(area) > 300):
        add("$.area", "Ожидается строка до 300 символов или null.")
    if report.get("coverage") not in COVERAGE_VALUES + (None,):
        add("$.coverage", "Допустимо complete/partial/unknown или null.")
    note = report.get("coverage_note_ru")
    if note is not None and (not isinstance(note, str) or len(note) > 6000):
        add("$.coverage_note_ru", "Ожидается строка до 6000 символов или null.")
    if report.get("is_demo") is not None and not isinstance(report.get("is_demo"), bool):
        add("$.is_demo", "Ожидается true/false.")
    jobs = report.get("jobs")
    if not isinstance(jobs, list):
        add("$.jobs", "Ожидается массив вакансий.")
        return issues
    if len(jobs) > MAX_JOBS:
        add("$.jobs", f"Допустимо не более {MAX_JOBS} вакансий; получено {len(jobs)}.")
        return issues
    seen_ids: set[str] = set()
    seen_ranks: set[int] = set()
    n = len(jobs)
    for idx, job in enumerate(jobs):
        base = f"$.jobs[{idx}]"
        if not isinstance(job, dict):
            add(base, "Ожидается объект вакансии.")
            continue
        for k in job:
            if k not in JOB_KEYS:
                add(f"{base}.{k}", "Неизвестное поле.")
        jid = req_str(f"{base}.job_id", "job_id", 256, root=job)
        if jid:
            if jid in seen_ids:
                add(f"{base}.job_id", "Идентификатор вакансии уже встречается в этом отчёте.")
            seen_ids.add(jid)
        rank = job.get("rank")
        if isinstance(rank, bool) or not isinstance(rank, int) or not (1 <= rank <= n):
            add(f"{base}.rank", f"Ожидается целое число от 1 до {n}.")
        elif rank in seen_ranks:
            add(f"{base}.rank", f"Место {rank} указано повторно.")
        else:
            seen_ranks.add(rank)
        req_str(f"{base}.title", "title", 500, root=job)
        if job.get("title_is_working") is not None and not isinstance(job.get("title_is_working"), bool):
            add(f"{base}.title_is_working", "Ожидается логическое значение.")
        for key, max_len in (("company", 300), ("agency_name", 300), ("schedule_note_ru", 1000)):
            v = job.get(key)
            if v is not None and (not isinstance(v, str) or len(v) > max_len):
                add(f"{base}.{key}", f"Ожидается строка до {max_len} символов или null.")
        if job.get("advertiser_type") not in ADVERTISER_TYPES + (None,):
            add(f"{base}.advertiser_type", "Допустимо direct/agency/unknown или null.")
        if job.get("sector") not in SECTORS + (None,):
            add(f"{base}.sector", "Допустимо private/public/nonprofit/unknown или null.")
        locs = job.get("locations")
        if locs is not None:
            if not isinstance(locs, list) or len(locs) > 50:
                add(f"{base}.locations", "Ожидается массив до 50 локаций.")
            else:
                for li, loc in enumerate(locs):
                    if not isinstance(loc, str) or not loc.strip() or len(loc) > 300:
                        add(f"{base}.locations[{li}]", "Ожидается непустая строка до 300 символов.")
        if job.get("work_mode") not in WORK_MODES + (None,):
            add(f"{base}.work_mode", "Недопустимое значение work_mode.")
        od = job.get("office_days_per_week")
        if od is not None:
            if (
                not isinstance(od, list) or len(od) != 2
                or any(isinstance(x, bool) or not isinstance(x, int) or not 0 <= x <= 7 for x in od)
                or od[0] > od[1]
            ):
                add(f"{base}.office_days_per_week", "Ожидается [минимум, максимум] целых 0..7.")
        sal = job.get("salary")
        if sal is not None:
            if not isinstance(sal, dict):
                add(f"{base}.salary", "Ожидается объект зарплаты или null.")
            else:
                for k in sal:
                    if k not in SALARY_KEYS:
                        add(f"{base}.salary.{k}", "Неизвестное поле.")
                if sal.get("kind") not in SALARY_KINDS + (None,):
                    add(f"{base}.salary.kind", "Недопустимое значение kind.")
                if sal.get("period") not in SALARY_PERIODS + (None,):
                    add(f"{base}.salary.period", "Недопустимое значение period.")
                cur = sal.get("currency")
                if cur is not None and (not isinstance(cur, str) or not _CURRENCY_RE.match(cur)):
                    add(f"{base}.salary.currency", "Код валюты должен быть из трёх заглавных латинских букв.")
                lo, hi = sal.get("minimum"), sal.get("maximum")
                for name, val in (("minimum", lo), ("maximum", hi)):
                    if val is not None and (isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)) or val < 0):
                        add(f"{base}.salary.{name}", "Ожидается неотрицательное число или null.")
                if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) and lo > hi:
                    add(f"{base}.salary.minimum", "Минимум не может быть больше максимума.")
                if (lo is not None or hi is not None) and not cur:
                    add(f"{base}.salary.currency", "Валюта обязательна при указании суммы.")
                raw = sal.get("raw")
                if raw is not None and (not isinstance(raw, str) or len(raw) > 300):
                    add(f"{base}.salary.raw", "Ожидается строка до 300 символов.")
        for key, max_len in (("summary_ru", 20000), ("why_ru", 6000), ("check_ru", 6000)):
            v = job.get(key)
            if v is not None and (not isinstance(v, str) or len(v) > max_len):
                add(f"{base}.{key}", f"Ожидается строка до {max_len} символов или null.")
        for key in ("candidate_match", "opportunity_value"):
            v = job.get(key)
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)) or not 0 <= float(v) <= 100):
                add(f"{base}.{key}", "Ожидается число 0..100 или null.")
        reqs = job.get("requirements")
        if reqs is not None:
            if not isinstance(reqs, dict):
                add(f"{base}.requirements", "Ожидается объект требований или null.")
            else:
                for k in reqs:
                    if k not in REQUIREMENTS_KEYS:
                        add(f"{base}.requirements.{k}", "Неизвестное поле.")
                if reqs.get("coverage") not in COVERAGE_VALUES + (None,):
                    add(f"{base}.requirements.coverage", "Допустимо complete/partial/unknown или null.")
                for bucket in ("required", "preferred", "unspecified"):
                    arr = reqs.get(bucket)
                    if arr is None:
                        continue
                    if not isinstance(arr, list) or len(arr) > MAX_REQUIREMENT_ITEMS:
                        add(f"{base}.requirements.{bucket}", f"Ожидается массив до {MAX_REQUIREMENT_ITEMS} пунктов.")
                        continue
                    for ii, item in enumerate(arr):
                        if not isinstance(item, str) or not item.strip() or len(item) > MAX_REQUIREMENT_LEN:
                            add(f"{base}.requirements.{bucket}[{ii}]", "Ожидается непустая строка до 4000 символов.")
        url = job.get("source_url")
        if url is not None:
            if _clean_url(url) is None:
                add(f"{base}.source_url", "Допустима только абсолютная HTTP(S)-ссылка без логина/пароля/пробелов.")
    if n and seen_ranks != set(range(1, n + 1)):
        missing = sorted(set(range(1, n + 1)) - seen_ranks)
        add("$.jobs", "Места должны идти от 1 до N без пропусков; отсутствуют: " + ", ".join(map(str, missing)))
    raw = json.dumps(report, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(raw) > MAX_BODY_BYTES:
        add("$", f"Тело запроса больше 2 МиБ ({len(raw)} байт).")
    return issues


# ---------------------------------------------------------------------------
# HTTP publication client
# ---------------------------------------------------------------------------

async def publish_http(
    base_url: str,
    publish_key: str,
    body_bytes: bytes,
    *,
    external_report_id: str,
    timeout_s: float = 30.0,
    max_attempts: int = 3,
    sleep_fn=asyncio.sleep,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """POST one report with fixed destination, no redirects and bounded retries.

    Returns a normalized result dict:
      {ok, status_code, json, attempts, error_code, error_message, details, retryable}
    Never includes the Authorization header or key in any output.
    """
    target = base_url.rstrip("/") + API_PATH
    headers = {
        "Authorization": f"Bearer {publish_key}",
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
    }
    attempts = 0
    last_error: dict[str, Any] = {}
    while attempts < max_attempts:
        attempts += 1
        try:
            client_kwargs: dict[str, Any] = {
                "timeout": httpx.Timeout(timeout_s, connect=min(10.0, timeout_s)),
                "follow_redirects": False,
                "trust_env": False,
                "headers": headers,
            }
            if transport is not None:
                client_kwargs["transport"] = transport
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.post(target, content=body_bytes)
            status = resp.status_code
            if status in (301, 302, 303, 307, 308):
                return {
                    "ok": False, "status_code": status, "attempts": attempts,
                    "error_code": "redirect_refused",
                    "error_message": "Сервер попытался перенаправить запрос; ключ не передаётся по перенаправлению.",
                    "retryable": False, "details": [],
                }
            parsed: Any = None
            if status in (200, 201):
                try:
                    parsed = resp.json()
                except ValueError:
                    return {
                        "ok": False, "status_code": status, "attempts": attempts,
                        "error_code": "invalid_json_response",
                        "error_message": "Ответ сервера не является JSON; подтверждение публикации невозможно.",
                        "retryable": False, "details": [],
                    }
                return {"ok": True, "status_code": status,
                        "payload": _redact_secret(parsed, publish_key), "attempts": attempts}
            safe_json: Any = None
            try:
                safe_json = resp.json()
            except ValueError:
                safe_json = None
            err_obj = (safe_json or {}).get("error") if isinstance(safe_json, dict) else None
            err_code = str((err_obj or {}).get("code") or f"http_{status}")
            err_msg = str((err_obj or {}).get("message") or _safe_snippet(resp.text))
            details = (err_obj or {}).get("details") if isinstance(err_obj, dict) else []
            info = {
                "ok": False, "status_code": status, "attempts": attempts,
                "error_code": _redact_secret(err_code, publish_key),
                "error_message": _redact_secret(err_msg, publish_key),
                "details": _redact_secret(details, publish_key) if isinstance(details, list) else [],
                "retryable": status == 429 or 500 <= status <= 599,
            }
            if status in (429, 500, 502, 503, 504) and attempts < max_attempts:
                delay = _retry_delay(resp.headers.get("Retry-After"), attempts)
                last_error = info
                await sleep_fn(delay)
                continue
            return info
        except httpx.TimeoutException:
            last_error = {
                "ok": False, "status_code": None, "attempts": attempts,
                "error_code": "timeout", "error_message": "Тайм-аут запроса публикации.",
                "details": [], "retryable": True,
            }
        except httpx.HTTPError as exc:
            last_error = {
                "ok": False, "status_code": None, "attempts": attempts,
                "error_code": "network_error",
                "error_message": "Сетевая ошибка при публикации: " + type(exc).__name__,
                "details": [], "retryable": True,
            }
        if attempts < max_attempts:
            await sleep_fn(min(2.0 * attempts, 10.0))
    last_error["attempts"] = attempts
    return last_error


def _retry_delay(retry_after: str | None, attempt: int) -> float:
    if retry_after:
        try:
            val = float(str(retry_after).strip())
            if math.isfinite(val):
                return max(0.0, min(30.0, val))
        except ValueError:
            pass
    return min(2.0 * attempt, 10.0)


def _safe_snippet(text: str | None, limit: int = 240) -> str:
    val = re.sub(r"\s+", " ", str(text or "")).strip()
    val = re.sub(r"Bearer\s+\S+", "Bearer [redacted]", val, flags=re.I)
    return val[:limit]


def _redact_secret(value: Any, secret: str | None) -> Any:
    """Recursively remove the publish key (and Bearer tokens) from any data
    that could reach logs, tool results, stored errors or exceptions."""
    if not secret:
        return value
    if isinstance(value, str):
        out = value.replace(secret, "[redacted]")
        return re.sub(r"Bearer\s+\S+", "Bearer [redacted]", out, flags=re.I)
    if isinstance(value, list):
        return [_redact_secret(v, secret) for v in value]
    if isinstance(value, tuple):
        return tuple(_redact_secret(v, secret) for v in value)
    if isinstance(value, dict):
        return {k: _redact_secret(v, secret) for k, v in value.items()}
    return value


def validate_publish_response(
    payload: Any,
    *,
    base_url: str,
    expected_job_count: int,
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(payload, dict):
        return None, "Ответ сервера не является JSON-объектом."
    report_id = payload.get("report_id")
    url = payload.get("url")
    job_count = payload.get("job_count")
    created_at = payload.get("created_at")
    try:
        uuid.UUID(str(report_id))
    except (ValueError, TypeError, AttributeError):
        return None, "В ответе отсутствует корректный UUID report_id."
    if not isinstance(url, str) or not url.startswith("https://") and not base_url.startswith("http://127.0.0.1") and not base_url.startswith("http://localhost"):
        return None, "URL отчёта должен использовать HTTPS."
    expected_url = _published_url(base_url, str(report_id))
    if url.rstrip("/") != expected_url.rstrip("/"):
        return None, "URL отчёта не соответствует доверенному адресу и report_id."
    if not isinstance(job_count, int) or isinstance(job_count, bool) or job_count != expected_job_count:
        return None, f"Число вакансий в ответе ({job_count}) не совпадает с отправленным ({expected_job_count})."
    if not isinstance(created_at, str) or not _RFC3339_RE.match(created_at):
        return None, "В ответе отсутствует корректное время created_at с часовым поясом."
    return {
        "report_id": str(report_id),
        "url": url,
        "job_count": job_count,
        "created_at": created_at,
    }, None


# ---------------------------------------------------------------------------
# Draft/publication persistence
# ---------------------------------------------------------------------------

def _search_ids_key(search_ids: list[str]) -> str:
    return json.dumps(sorted(set(search_ids)), ensure_ascii=False, separators=(",", ":"))


async def save_draft(conn, draft: dict[str, Any]) -> None:
    draft["updated_at"] = now_iso()
    payload_json = json.dumps(draft, ensure_ascii=False)
    becomes_published = draft.get("status") == "published"
    await conn.execute(
        """INSERT INTO job_report_drafts
               (draft_id, created_at, updated_at, external_report_id, status, search_ids, payload)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(draft_id) DO UPDATE SET
               updated_at=excluded.updated_at,
               external_report_id=excluded.external_report_id,
               status=excluded.status,
               search_ids=excluded.search_ids,
               payload=excluded.payload""",
        (
            draft["draft_id"], draft["created_at"], draft["updated_at"],
            draft["external_report_id"], draft["status"],
            _search_ids_key(draft.get("search_ids") or []), payload_json,
        ),
    )
    await db.save_response_snapshot(
        conn, "job_report_draft", draft, snapshot_id=draft["draft_id"],
    )


async def load_draft(conn, draft_id: str) -> dict[str, Any] | None:
    cur = await conn.execute("SELECT payload FROM job_report_drafts WHERE draft_id=?", (draft_id,))
    row = await cur.fetchone()
    if row is None and str(draft_id).startswith("wr-"):
        # allow looking up a draft by its external_report_id
        cur = await conn.execute(
            "SELECT payload FROM job_report_drafts WHERE external_report_id=?", (draft_id,),
        )
        row = await cur.fetchone()
    if row is None:
        return None
    try:
        draft = json.loads(row["payload"] or "{}")
    except (TypeError, ValueError):
        return None
    return draft if isinstance(draft, dict) else None


async def find_latest_draft(
    conn, search_ids: list[str], *,
    include_published: bool = True,
) -> dict[str, Any] | None:
    cur = await conn.execute(
        "SELECT payload FROM job_report_drafts WHERE search_ids=? ORDER BY created_at DESC",
        (_search_ids_key(search_ids),),
    )
    for row in await cur.fetchall():
        try:
            draft = json.loads(row["payload"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(draft, dict):
            continue
        if include_published or draft.get("status") != "published":
            return draft
    return None


async def load_publication(conn, draft_id: str | None = None, *,
                           report_id: str | None = None,
                           external_report_id: str | None = None,
                           search_ids: list[str] | None = None) -> dict[str, Any] | None:
    if draft_id:
        cur = await conn.execute("SELECT * FROM job_report_publications WHERE draft_id=?", (draft_id,))
    elif report_id:
        cur = await conn.execute("SELECT * FROM job_report_publications WHERE report_id=?", (report_id,))
    elif external_report_id:
        cur = await conn.execute(
            "SELECT * FROM job_report_publications WHERE external_report_id=?", (external_report_id,),
        )
    elif search_ids:
        cur = await conn.execute(
            "SELECT * FROM job_report_publications WHERE search_ids=? ORDER BY updated_at DESC",
            (_search_ids_key(search_ids),),
        )
    else:
        return None
    row = await cur.fetchone()
    if row is None:
        return None
    rec = dict(row)
    try:
        rec["response"] = json.loads(rec.get("response_json") or "{}")
    except (TypeError, ValueError):
        rec["response"] = {}
    return rec


async def save_publication(conn, rec: dict[str, Any]) -> None:
    rec["updated_at"] = now_iso()
    await conn.execute(
        """INSERT INTO job_report_publications
               (draft_id, external_report_id, search_ids, report_id, url, job_count,
                created_at, published_at, status, request_sha256, response_json, error, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(draft_id) DO UPDATE SET
               external_report_id=excluded.external_report_id,
               search_ids=excluded.search_ids,
               report_id=excluded.report_id,
               url=excluded.url,
               job_count=excluded.job_count,
               created_at=excluded.created_at,
               published_at=excluded.published_at,
               status=excluded.status,
               request_sha256=excluded.request_sha256,
               response_json=excluded.response_json,
               error=excluded.error,
               updated_at=excluded.updated_at""",
        (
            rec["draft_id"], rec["external_report_id"], rec.get("search_ids") or "[]",
            rec.get("report_id"), rec.get("url"), rec.get("job_count"),
            rec.get("created_at"), rec.get("published_at"), rec.get("status") or "pending",
            rec.get("request_sha256"),
            json.dumps(rec.get("response") or {}, ensure_ascii=False),
            rec.get("error"), rec["updated_at"],
        ),
    )
    await db.save_response_snapshot(
        conn, "job_report_publication",
        {
            "draft_id": rec["draft_id"],
            "external_report_id": rec["external_report_id"],
            "report_id": rec.get("report_id"),
            "url": rec.get("url"),
            "job_count": rec.get("job_count"),
            "created_at": rec.get("created_at"),
            "published_at": rec.get("published_at"),
            "status": rec.get("status"),
            "request_sha256": rec.get("request_sha256"),
            "response": rec.get("response") or {},
            "error": rec.get("error"),
            "updated_at": rec["updated_at"],
        },
        snapshot_id=f"jrp_{rec['draft_id']}",
    )


async def save_request_snapshot(conn, draft_id: str, payload: dict[str, Any]) -> None:
    await db.save_response_snapshot(
        conn, "job_report_request", payload, snapshot_id=f"jrr_{draft_id}",
    )


async def load_request_snapshot(conn, draft_id: str) -> dict[str, Any] | None:
    return await db.get_response_snapshot(conn, f"jrr_{draft_id}", "job_report_request")


async def latest_publication_summary(conn) -> dict[str, Any] | None:
    cur = await conn.execute(
        "SELECT report_id, url, job_count, created_at, published_at, status, search_ids "
        "FROM job_report_publications ORDER BY updated_at DESC LIMIT 1"
    )
    row = await cur.fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------------------
# Search metadata, completion coverage and evaluation-context handling
# ---------------------------------------------------------------------------

def _utc_iso(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    val = raw.strip()
    try:
        iso = val[:-1] + "+00:00" if val.endswith("Z") else val
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None


def _is_andrew_profile(settings) -> bool:
    pid = str(getattr(settings, "profile_id", "") or "").lower()
    name = str(getattr(settings, "profile_name", "") or "").lower()
    return pid == "andrew_remniow" or "andrew remniow" in name


def _normalize_target_constraints(
    raw_constraints: dict[str, Any] | None,
    settings,
    *,
    allow_agencies: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    from . import evaluation

    raw = copy.deepcopy(dict(raw_constraints or {}))
    effective, meta = evaluation.normalize_constraints(raw)
    explicit_direct = None
    for layer in ("mandatory", "preferences", "defaults"):
        obj = raw.get(layer)
        if isinstance(obj, dict) and "direct_employer_only" in obj:
            explicit_direct = bool(obj.get("direct_employer_only"))
    flat_direct = raw.get("direct_employer_only") if "direct_employer_only" in raw else None
    flat_exclude = raw.get("exclude_agencies") if "exclude_agencies" in raw else None
    explicitly_allowed = (explicit_direct is False) or (flat_direct is False) or (flat_exclude is False)
    explicitly_required = (explicit_direct is True) or (flat_direct is True) or (flat_exclude is True)
    # Andrew's standing rule is enforced at the final stage (and recorded in
    # meta) rather than silently changing the evaluation context hash: this
    # preserves each search's historical evidence/scores when the original
    # search did not set explicit agency constraints.
    direct_only_required = explicitly_required or (
        _is_andrew_profile(settings) and not allow_agencies and not explicitly_allowed
    )
    meta["direct_only_required"] = bool(direct_only_required)
    return effective, meta


def _clean_description(text: str | None) -> str:
    from .evaluation import clean_description

    return clean_description(text)


def _desc_sha_pair(description: str) -> tuple[str, str]:
    from .evidence_match import _sha, norm_text

    return _sha(norm_text(_clean_description(description))), _sha(norm_text(description))


async def _active_cv_contexts(conn, settings) -> dict[str, dict[str, Any]]:
    from . import evaluation

    applicant = evaluation._applicant_with_owner_profile(settings)
    docs = await db.list_cvs(conn, include_non_cv=False, include_inactive=False)
    out: dict[str, dict[str, Any]] = {}
    for meta in docs:
        doc = await db.get_cv(conn, meta["id"])
        if not doc or not doc.get("full_text"):
            continue
        profile = build_competence_profile(
            applicant,
            {"id": doc.get("id"), "filename": doc.get("filename")},
            doc.get("full_text") or "",
            profile_id=settings.profile_id or "default",
        )
        out[str(doc["id"])] = {
            "cv_id": str(doc["id"]),
            "filename": doc.get("filename"),
            "full_text": doc.get("full_text") or "",
            "domain": doc.get("purpose") or "",
            "cv_sha256": profile.get("cv_sha256"),
            "profile_version": str(profile.get("profile_version") or ""),
        }
    return out


def _branch_display_name(source: str | None) -> str:
    raw = str(source or "").strip().lower()
    names = {
        "indeed": "Indeed", "totaljobs": "Totaljobs", "reed": "Reed",
        "adzuna": "Adzuna", "cv-library": "CV-Library", "glassdoor": "Glassdoor",
        "linkedin": "LinkedIn", "findajob": "GOV.UK Work Hub", "earthworks": "Earthworks",
        "jooble": "Jooble", "workhub": "GOV.UK Work Hub", "jobs.service.gov.uk": "GOV.UK Work Hub",
    }
    return names.get(raw, source or "источник")


def _aggregate_coverage(branches: list[dict[str, Any]]) -> tuple[str, str | None]:
    statuses = [b.get("full_search_status") for b in branches]
    cov_statuses = [b.get("coverage_status") for b in branches]
    unavailable: list[str] = []
    insufficient_total = 0
    no_capture = False
    for b in branches:
        for page in b.get("unavailable_pages") or []:
            if not isinstance(page, dict):
                continue
            src = _branch_display_name(page.get("source"))
            st = str(page.get("status") or "недоступен")
            item = f"{src} — {st}"
            if item not in unavailable:
                unavailable.append(item)
        insuff = int((b.get("coverage_breakdown") or {}).get("evaluation_quality", {}).get("insufficient_evidence") or 0)
        insufficient_total += insuff
        if str(b.get("coverage_status") or "").startswith("unknown_no_raw_capture"):
            no_capture = True
    if (
        branches
        and all(s == "complete" for s in statuses)
        and all(c == "complete" for c in cov_statuses)
        and not unavailable
        and insufficient_total == 0
    ):
        return "complete", None
    bits: list[str] = []
    if unavailable:
        bits.append("Недоступны или отдали ошибку отдельные площадки/страницы: " + "; ".join(unavailable[:8]) + ".")
    if insufficient_total:
        bits.append(f"Неполное/краткое описание не позволило подтвердить требования у {insufficient_total} позиций.")
    if no_capture:
        bits.append("Полнота охвата не подтверждена сырыми снимками страниц.")
    if any(s not in ("complete", "partial_external_or_missing_data") for s in statuses):
        bits.append("Полнота поиска отмечена как " + ", ".join(sorted({str(s) for s in statuses if s})))
    if any(c not in ("complete",) for c in cov_statuses) and not no_capture:
        bits.append("Проверка охвата: " + ", ".join(sorted({str(c) for c in cov_statuses if c})))
    note = " ".join(dict.fromkeys(bits))[:6000] if bits else "Часть внешних данных недоступна; охват неполный."
    coverage = "unknown" if not branches or all(s in ("unknown_coverage", "unknown") for s in statuses) else "partial"
    return coverage, note


async def _search_branch(
    conn,
    settings,
    search_id: str,
    *,
    cv_contexts: dict[str, dict[str, Any]],
    constraints_override: dict[str, Any] | None,
    shared_effective: dict[str, Any],
    shared_meta: dict[str, Any],
    shared_hash: str,
    allow_agencies: bool,
    completion_fn,
    blocked_companies: set[str],
    blocked_keywords: set[str],
    active_cv_docs: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Load/refresh every evaluated card of one search under its target context."""
    from . import evaluation
    from .evidence_match import _sha, norm_text

    cur = await conn.execute(
        "SELECT created_at, query, params, stats FROM searches WHERE id=?", (search_id,),
    )
    srow = await cur.fetchone()
    if srow is None:
        raise ReportError(
            "unknown_search_id", f"Поиск {search_id} не найден в локальной базе.",
            next_action="передайте точный search_id завершённого поиска текущего задания",
            search_id=search_id,
        )
    try:
        params = json.loads(srow["params"] or "{}")
        stats = json.loads(srow["stats"] or "{}")
    except (TypeError, ValueError):
        params, stats = {}, {}
    params = params if isinstance(params, dict) else {}
    stats = stats if isinstance(stats, dict) else {}
    pin = stats.get("cv_pinning") or {}
    cv_id = str(pin.get("cv_id") or params.get("cv_id") or "")
    role_domain = str(pin.get("role_domain") or params.get("role_domain") or "")
    if not cv_id:
        raise ReportError(
            "search_needs_cv_pin", f"Поиск {search_id} не имеет закреплённого CV.",
            next_action="повторите поиск с cv_id/role_domain или укажите точный завершённый search_id",
            search_id=search_id,
        )
    cv_ctx = cv_contexts.get(cv_id)
    if cv_ctx is None:
        raise ReportError(
            "invalid_cv", f"Закреплённый CV {cv_id} не найден среди двух активных канонических CV.",
            next_action="проверьте list_cvs(); не используйте архивный CV",
            search_id=search_id,
        )
    if constraints_override is not None:
        eff, meta = _normalize_target_constraints(constraints_override, settings, allow_agencies=allow_agencies)
        target_hash = _constraints_hash(eff)
    else:
        eff, meta, target_hash = shared_effective, shared_meta, shared_hash

    completion = await completion_fn(conn, search_id)
    selection_summary = completion.get("selection_summary") or {}
    raw_pending = int(completion.get("raw_findings_pending") or 0)
    raw_unresolved = int(completion.get("raw_findings_unresolved") or 0)
    queue_remaining = int(selection_summary.get("queue_total") or completion.get("promising_boundary_unverified_count") or 0)
    branch_status = str(completion.get("status") or "")
    full_status = str(completion.get("full_search_status") or "")
    cov_status = str(completion.get("coverage_status") or "")
    providers_summary: dict[str, Any] = {}
    raw_providers = stats.get("providers") if isinstance(stats.get("providers"), dict) else {}
    for src, item in raw_providers.items():
        if isinstance(item, dict):
            providers_summary[str(src)] = {
                "status": item.get("status"), "ok": item.get("ok"),
                "reason": item.get("error") or item.get("reason"),
            }
    branch: dict[str, Any] = {
        "search_id": search_id,
        "created_at": _utc_iso(srow["created_at"]),
        "query": srow["query"],
        "params": params,
        "cv_id": cv_id,
        "cv_filename": cv_ctx.get("filename"),
        "role_domain": role_domain,
        "constraints": eff,
        "constraints_hash": target_hash,
        "full_search_status": full_status,
        "coverage_status": cov_status,
        "completion_status": branch_status,
        "queue_remaining": queue_remaining,
        "raw_findings_pending": raw_pending,
        "raw_findings_unresolved": raw_unresolved,
        "unavailable_pages": completion.get("unavailable_pages") or [],
        "coverage_breakdown": (completion.get("research_coverage") or {}).get("coverage_breakdown") or {},
        "all_findings_accounted": completion.get("all_findings_accounted"),
        "stored_jobs": int(completion.get("search_stored_jobs") or completion.get("stored_jobs") or 0),
        "search_evaluated_current": int(completion.get("search_evaluated_current") or 0),
        "raw_cards_total": int(completion.get("raw_cards_total") or 0),
        "providers": providers_summary,
        "next_action": completion.get("next_action"),
        "selection": None,
        "records": [],
    }
    if branch_status in ("needs_selection_review", "needs_reconciliation") or queue_remaining > 0 or raw_pending or raw_unresolved:
        raise ReportError(
            "search_not_complete",
            f"Поиск {search_id} ещё не завершён: очередь глубокой проверки/сверка находок не закрыта.",
            next_action=str(completion.get("next_action") or (
                f"продолжите completion_check/evaluate_jobs для search_id={search_id}, "
                "пока queue_total=0 и все найденные карточки не будут учтены"
            )),
            search_id=search_id,
            branch=branch,
            branches=[branch],
        )
    if branch_status == "unknown_search_id":
        raise ReportError("unknown_search_id", f"Поиск {search_id} не найден.", search_id=search_id)
    if branch_status in ("needs_cv_pin", "invalid_cv", "empty") and not branch["stored_jobs"]:
        if branch_status == "empty":
            # Legitimate zero-result search if the visited sources did not
            # report technical failures; otherwise it is a failed search, not
            # evidence that the market has no vacancies.
            bad = {
                src: p for src, p in providers_summary.items()
                if str(p.get("status") or "").lower() in ("error", "blocked", "challenge_required", "manual_review", "browser_required")
                or (p.get("status") and str(p.get("status")).lower() not in ("ok", "empty", "skipped_by_domain", "not_configured"))
            }
            if bad:
                raise ReportError(
                    "search_failed_before_results",
                    f"Поиск {search_id} не дал результатов из-за технических сбоев источников — нельзя публиковать вывод, что вакансий нет.",
                    next_action="повторите проблемные источники/поиск и сохраните находки; затем вызовите prepare снова",
                    search_id=search_id,
                    failed_sources=bad,
                )
            branch["empty"] = True
            branch["full_search_status"] = "complete"
            branch["coverage_status"] = "complete"
            branch["completion_status"] = "complete"
            return branch
        return branch

    # Load every evaluated card snapshot for this search/CV, across all
    # recorded constraint hashes.  Never mix cards from incompatible contexts
    # into one ranking: re-evaluate those jobs under the target constraints.
    prefix = f"evc_{search_id}_{cv_id}_"
    cur = await conn.execute(
        "SELECT id, payload FROM response_snapshots WHERE kind='search_evaluated_card' AND id LIKE ?",
        (prefix + "%",),
    )
    raw_cards: dict[str, list[dict[str, Any]]] = {}
    for r in await cur.fetchall():
        try:
            payload = json.loads(r["payload"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("search_id") != search_id or payload.get("cv_id") != cv_id:
            continue
        card = payload.get("card")
        if not isinstance(card, dict):
            continue
        if card.get("cv_id") != cv_id:
            continue
        jid = str(card.get("job_id") or "")
        if not jid:
            continue
        raw_cards.setdefault(jid, []).append({
            "hash": str(payload.get("constraints_hash") or ""),
            "stored_at": str(payload.get("stored_at") or ""),
            "card": card,
            "snapshot_id": r["id"],
        })

    # Load stored search result flags for re-evaluation context.
    search_context_map: dict[str, dict[str, Any]] = {}
    cur = await conn.execute(
        "SELECT job_id, is_new, novelty FROM search_results WHERE search_id=?", (search_id,),
    )
    stored_ids: list[str] = []
    for r in await cur.fetchall():
        jid = str(r["job_id"])
        stored_ids.append(jid)
        search_context_map[jid] = {
            "is_new": bool(r["is_new"]), "novelty": r["novelty"], "seen_before": not bool(r["is_new"]),
        }
    stored_set = set(stored_ids)

    # Persist the latest selection snapshot for boundary/previous flags.
    try:
        cur = await conn.execute(
            "SELECT payload FROM response_snapshots WHERE id=? AND kind='selection'",
            (f"sel_{search_id}",),
        )
        sel_row = await cur.fetchone()
        if sel_row is not None:
            branch["selection"] = json.loads(sel_row["payload"] or "{}")
    except (TypeError, ValueError):
        branch["selection"] = None

    records: list[dict[str, Any]] = []
    re_evaluated_ids: list[str] = []
    for jid, entries in raw_cards.items():
        if jid not in stored_set and search_id:
            # snapshots may belong to a linked job outside search_results; keep
            # it as belonging to the search only when its snapshot says so.
            pass
        job = await db.get_job(conn, jid)
        if not job:
            continue
        desc_raw = str(job.get("description") or "")
        desc_clean = _clean_description(desc_raw)
        desc_shas = _desc_sha_pair(desc_raw)
        card = None
        payload = None
        eval_key = None
        # Prefer the target-context snapshot; otherwise the latest snapshot.
        target_entries = [e for e in entries if e["hash"] == target_hash]
        chosen_entry = None
        if target_entries:
            chosen_entry = sorted(target_entries, key=lambda e: e["stored_at"])[-1]
        else:
            chosen_entry = sorted(entries, key=lambda e: e["stored_at"])[-1]
        cand_card = copy.deepcopy(chosen_entry["card"]) if chosen_entry else None
        needs_eval = cand_card is None or chosen_entry["hash"] != target_hash
        if not needs_eval and cand_card is not None:
            if str(cand_card.get("match_engine_version") or (cand_card.get("match") or {}).get("match_engine_version") or "") != ENGINE_VERSION:
                needs_eval = True
            else:
                ev_key = (cand_card.get("match") or {}).get("evaluation_key")
                cur_e = await conn.execute(
                    "SELECT desc_sha256, cv_sha256, profile_version, engine_version, payload "
                    "FROM match_evaluations WHERE evaluation_key=?", (ev_key,),
                )
                er = await cur_e.fetchone()
                if er is None:
                    needs_eval = True
                else:
                    if (
                        er["desc_sha256"] not in desc_shas
                        or er["cv_sha256"] != cv_ctx.get("cv_sha256")
                        or str(er["profile_version"] or "") != cv_ctx.get("profile_version")
                        or er["engine_version"] != ENGINE_VERSION
                    ):
                        needs_eval = True
                    else:
                        try:
                            payload = json.loads(er["payload"] or "{}")
                        except (TypeError, ValueError):
                            payload = None
                        if not isinstance(payload, dict):
                            needs_eval = True
        if needs_eval:
            evaluated = await evaluation.evaluate_job(
                conn, settings, job, eff, cv_ctx["full_text"],
                cv_id=cv_id, cv_filename=cv_ctx.get("filename") or "",
                search_context=search_context_map.get(jid),
                semantic_assessment=None,
                include_matrix=False,
            )
            card = evaluated.get("card") or {}
            eval_key = (card.get("match") or {}).get("evaluation_key")
            cur_e = await conn.execute(
                "SELECT payload FROM match_evaluations WHERE evaluation_key=?", (eval_key,),
            )
            er = await cur_e.fetchone()
            payload = None
            if er is not None:
                try:
                    payload = json.loads(er["payload"] or "{}")
                except (TypeError, ValueError):
                    payload = None
            re_evaluated_ids.append(jid)
            # Persist the refreshed card under the target constraints hash so a
            # later completion_check/owner_shortlist uses the same context.
            full_rows = [dict(x) for x in (payload or {}).get("rows") or [] if isinstance(x, dict)]
            full_conds = [dict(x) for x in (payload or {}).get("conditions") or [] if isinstance(x, dict)]
            snap_card = copy.deepcopy(card)
            sm = dict(snap_card.get("match") or {})
            sm["evidence_matrix"] = full_rows
            sm["matrix_total"] = len(full_rows)
            sm["matrix_truncated"] = False
            sm["matrix_full_stored"] = True
            sreq = dict(snap_card.get("requirements") or {})
            sreq["evidence_matrix"] = full_rows
            sreq["matrix_total"] = len(full_rows)
            sreq["matrix_returned"] = len(full_rows)
            sreq["matrix_full_stored"] = True
            sreq["conditions_evidence"] = full_conds
            sreq["conditions_total"] = len(full_conds)
            snap_card["match"] = sm
            snap_card["requirements"] = sreq
            snap_id = f"evc_{search_id}_{cv_id}_{target_hash[:10]}_{jid}"
            await db.save_response_snapshot(
                conn, "search_evaluated_card", {
                    "search_id": search_id,
                    "job_id": jid,
                    "cv_id": cv_id,
                    "constraints_hash": target_hash,
                    "evaluation_key": eval_key,
                    "stored_at": now_iso(),
                    "card": snap_card,
                    "refreshed_by": "publish_job_report_v0.5.15",
                }, snapshot_id=snap_id,
            )
        else:
            card = cand_card
            eval_key = (card.get("match") or {}).get("evaluation_key")
            # Rehydrate complete matrix rows into the in-memory card when the
            # persisted snapshot came from the old truncated format.
            if payload is not None:
                full_rows = [dict(x) for x in payload.get("rows") or [] if isinstance(x, dict)]
                full_conditions = [dict(x) for x in payload.get("conditions") or [] if isinstance(x, dict)]
                m = dict(card.get("match") or {})
                m["evidence_matrix"] = full_rows
                m["matrix_total"] = len(full_rows)
                m["matrix_truncated"] = False
                card["match"] = m
                req = dict(card.get("requirements") or {})
                req["evidence_matrix"] = full_rows
                req["conditions_evidence"] = full_conditions
                card["requirements"] = req
        history = None
        card["_description_compare_text"] = re.sub(r"[^a-z0-9]+", " ", desc_clean.lower())[:12000]
        card["_source_job_description"] = desc_raw
        records.append({
            "job_id": jid,
            "card": card,
            "job": dict(job),
            "description": desc_clean,
            "description_raw": desc_raw,
            "payload": payload or {},
            "evaluation_key": eval_key,
            "search_id": search_id,
            "cv_id": cv_id,
            "cv_filename": cv_ctx.get("filename"),
            "role_domain": role_domain,
            "search_role_domain": role_domain,
            "constraints_hash": target_hash,
            "constraints_effective": eff,
            "direct_only_required": bool(meta.get("direct_only_required")),
            "source": "search_snapshot",
        })
    branch["re_evaluated_job_ids"] = re_evaluated_ids
    branch["evaluated_cards_loaded"] = len(records)
    branch["stored_result_ids"] = stored_ids
    branch["records"] = records
    return branch


def _domain_alignment(role_domain: str, title: str, description: str) -> int:
    text = f"{title} {description[:4000]}"
    low_t = title.lower()
    geo_title = bool(selection_mod.GEO_RE.search(title or ""))
    data_title = bool(selection_mod.DATA_RE.search(title or ""))
    geo_body = bool(selection_mod.GEO_RE.search(text))
    data_body = bool(selection_mod.DATA_RE.search(text))
    if role_domain == "engineering_geology":
        if geo_title and not data_title:
            return 2
        if geo_body and not data_body:
            return 1
        if geo_body and data_body:
            return 0
        return -1
    if role_domain == "data_engineering":
        if data_title and not geo_title:
            return 2
        if data_body and not geo_body:
            return 1
        if geo_body and data_body:
            return 0
        return -1
    return 0


def choose_interdisciplinary_record(
    records: list[dict[str, Any]], *, title: str, description: str,
) -> tuple[dict[str, Any], str]:
    """Choose one justified evaluation for a vacancy with two CVs.

    Domain alignment of the day-to-day duties comes first; then evidence
    quality (semantic matrix, full description, confidence, coverage).  A
    higher numeric CM alone never wins.  Rows from two CV matrices are never
    mixed and the full decision rationale is returned for local provenance.
    """
    if len(records) == 1:
        return records[0], "единственная доступная оценка"

    def _status_rank(card: dict[str, Any]) -> int:
        m = card.get("match") or {}
        st = str(m.get("match_status") or card.get("match_status") or "")
        if st == "evaluated" and not m.get("hard_block"):
            return 4
        if st == "evaluated":
            return 2
        if st == "preliminary_match":
            return 1
        return 0

    def _key(rec: dict[str, Any]) -> tuple:
        card = rec["card"]
        m = card.get("match") or {}
        rows = list(m.get("evidence_matrix") or [])
        sem = bool(m.get("semantic_used"))
        conf = str(card.get("match_confidence") or m.get("confidence") or "")
        conf_rank = {"high": 3, "medium": 2, "low": 1}.get(conf, 0)
        full = 1 if (card.get("description_status") == "full" or (m.get("description_completeness") or {}).get("is_full")) else 0
        domain = _domain_alignment(str(rec.get("role_domain") or ""), title, description)
        # Deliberately put CM last; it only breaks otherwise identical quality.
        cm = card.get("candidate_match_exact")
        if cm is None:
            cm = m.get("candidate_match_exact")
        return (
            domain,
            1 if sem else 0,
            _status_rank(card),
            0 if m.get("hard_block") else 1,
            conf_rank,
            full,
            min(len(rows), 40),
            -len(m.get("unknown_conditions") or []),
            float(cm) if cm is not None else -1.0,
            str(rec.get("cv_id") or ""),
        )

    ranked = sorted(records, key=_key, reverse=True)
    best = ranked[0]
    bm = best["card"].get("match") or {}
    b_cm = best["card"].get("candidate_match_exact")
    if b_cm is None:
        b_cm = bm.get("candidate_match_exact")
    rows = len(bm.get("evidence_matrix") or [])
    domain = _domain_alignment(str(best.get("role_domain") or ""), title, description)
    others = [
        f"{r.get('role_domain') or '—'}/{r.get('cv_filename') or r.get('cv_id')}"
        for r in ranked[1:]
    ]
    reason = (
        f"Выбрана оценка CV «{best.get('cv_filename') or best.get('cv_id')}» "
        f"({best.get('role_domain') or 'без направления'}): соответствие обязанностям={domain}, "
        f"semantic={bool(bm.get('semantic_used'))}, confidence={best['card'].get('match_confidence') or bm.get('confidence')}, "
        f"строк матрицы={rows}, CM_exact={b_cm}; альтернативы: {', '.join(others)}."
    )
    return best, reason


async def _standalone_cross_cv_records(
    conn, settings, candidate_job_rows: dict[str, dict[str, Any]],
    branch_records: dict[str, list[dict[str, Any]]],
    cv_contexts: dict[str, dict[str, Any]],
) -> None:
    """Add justified evaluations made separately with the other active CV.

    The skill requires interdisciplinary evaluations to be run outside the
    pinned search_id with only that CV's quotes.  Those rows live in
    match_evaluations but not in search snapshots; reconstruct their card from
    the stored semantic payload without mixing evidence rows from two CVs.
    """
    from . import evaluation

    if len(cv_contexts) < 2:
        return
    for jid, job in candidate_job_rows.items():
        desc_raw = str(job.get("description") or "")
        desc_shas = _desc_sha_pair(desc_raw)
        existing_cvs = {str(r.get("cv_id") or "") for r in branch_records.get(jid) or []}
        cur = await conn.execute(
            "SELECT job_id, desc_sha256, cv_sha256, profile_version, engine_version, semantic_hash, payload "
            "FROM match_evaluations WHERE job_id=? ORDER BY updated_at DESC", (jid,),
        )
        rows = list(await cur.fetchall())
        for row in rows:
            if row["engine_version"] != ENGINE_VERSION:
                continue
            if row["desc_sha256"] not in desc_shas:
                continue
            if str(row["semantic_hash"] or "") in ("", "none"):
                continue
            cv_match = None
            for cid, cctx in cv_contexts.items():
                if cctx.get("cv_sha256") == row["cv_sha256"] and cctx.get("profile_version") == str(row["profile_version"] or ""):
                    cv_match = (cid, cctx)
                    break
            if cv_match is None:
                continue
            cid, cctx = cv_match
            if cid in existing_cvs:
                continue
            try:
                payload = json.loads(row["payload"] or "{}")
            except (TypeError, ValueError):
                payload = {}
            if not isinstance(payload, dict) or not payload.get("semantic_used"):
                continue
            # Pick the branch context from a branch containing the job; its
            # pinned CV is irrelevant here — the evaluation remains labelled
            # by the separate CV and never changes the search pin.
            branch_rec = (branch_records.get(jid) or [None])[0]
            eff = (branch_rec or {}).get("constraints_effective") or {}
            branch_search_id = (branch_rec or {}).get("search_id")
            branch_domain = (branch_rec or {}).get("search_role_domain") or cctx.get("domain") or ""
            if not eff:
                continue
            evaluated = await evaluation.evaluate_job(
                conn, settings, job, eff, cctx["full_text"],
                cv_id=cid, cv_filename=cctx.get("filename") or "",
                search_context=None, semantic_assessment=None, include_matrix=False,
            )
            card = evaluated.get("card") or {}
            ev_key = (card.get("match") or {}).get("evaluation_key")
            cur_e = await conn.execute(
                "SELECT payload FROM match_evaluations WHERE evaluation_key=?", (ev_key,),
            )
            er = await cur_e.fetchone()
            new_payload = None
            if er is not None:
                try:
                    new_payload = json.loads(er["payload"] or "{}")
                except (TypeError, ValueError):
                    new_payload = None
            full_rows = [dict(x) for x in (new_payload or {}).get("rows") or [] if isinstance(x, dict)]
            full_conditions = [dict(x) for x in (new_payload or {}).get("conditions") or [] if isinstance(x, dict)]
            m = dict(card.get("match") or {})
            m["evidence_matrix"] = full_rows
            m["matrix_total"] = len(full_rows)
            card["match"] = m
            req = dict(card.get("requirements") or {})
            req["evidence_matrix"] = full_rows
            req["conditions_evidence"] = full_conditions
            card["requirements"] = req
            card["_description_compare_text"] = re.sub(r"[^a-z0-9]+", " ", _clean_description(desc_raw).lower())[:12000]
            rec = {
                "job_id": jid,
                "card": card,
                "job": job,
                "description": _clean_description(desc_raw),
                "description_raw": desc_raw,
                "payload": new_payload or {},
                "evaluation_key": ev_key,
                "search_id": branch_search_id,
                "cv_id": cid,
                "cv_filename": cctx.get("filename"),
                "role_domain": (cctx.get("domain") or branch_domain or ""),
                "search_role_domain": branch_domain,
                "constraints_hash": branch_rec.get("constraints_hash") if branch_rec else None,
                "constraints_effective": eff,
                "direct_only_required": bool((branch_rec or {}).get("direct_only_required")),
                "source": "cross_cv_standalone",
            }
            branch_records.setdefault(jid, []).append(rec)
            existing_cvs.add(cid)


def _history_active_matches(history: dict[str, Any]) -> list[dict[str, Any]]:
    active = {"submitted", "interview", "offer", "planned", "applying"}
    out: list[dict[str, Any]] = []
    for key in ("confirmed_matches", "evidence_matches"):
        for m in history.get(key) or []:
            if isinstance(m, dict) and str(m.get("status") or "").lower() in active:
                out.append(m)
    return out


def _history_possible_matches(history: dict[str, Any]) -> list[dict[str, Any]]:
    return [m for m in (history.get("possible_matches") or []) if isinstance(m, dict)]


def _blocklist_reason(
    job: dict[str, Any], company: str | None, description: str,
    blocked_companies: set[str], blocked_keywords: set[str],
) -> tuple[str, dict[str, Any]] | None:
    company_values = [str(job.get("company") or ""), str(company or "")]
    extra = {}
    try:
        extra = json.loads(job.get("extra") or "{}")
    except (TypeError, ValueError):
        extra = {}
    recruiter = extra.get("recruiter")
    if recruiter:
        company_values.append(str(recruiter))
    for comp in dict.fromkeys(v for v in company_values if v):
        hit = db.is_blocked(comp, None, blocked_companies, blocked_keywords)
        if hit:
            token = hit.split(":", 1)[1]
            return hit, {"job_company": comp, "normalized": db.normalize_company(comp), "matched": token}
    text = f"{job.get('title') or ''}\n{job.get('company') or ''}\n{description or ''}"
    keyword_hit = None
    low = text.lower()
    for kw in sorted(blocked_keywords):
        if kw and kw in low:
            keyword_hit = kw
            break
    if keyword_hit:
        return f"keyword:{keyword_hit}", {"matched_keyword": keyword_hit}
    return None


def _gate_failed(status: Any) -> bool:
    return str(status or "").strip().lower() in ("verified_fail", "fail", "failed")


def _candidate_disposition(
    cand: dict[str, Any], *,
    blocked_companies: set[str], blocked_keywords: set[str],
    direct_only_required: bool = False,
) -> dict[str, Any]:
    """Final-stage checks independent of which search/source produced a card."""
    card = cand["card"]
    job = cand["job"]
    desc = cand["description"]
    history = cand.get("history") or {}
    match = card.get("match") if isinstance(card.get("match"), dict) else {}
    gates = [g for g in (card.get("gates") or []) if isinstance(g, dict)]
    reasons: list[dict[str, Any]] = []

    active = _history_active_matches(history)
    if active:
        first = active[0]
        reasons.append({
            "kind": "already_applied", "gate": "history",
            "reason": f"подтверждённая активная заявка: {first.get('id')} статус={first.get('status')} "
                      f"(совпадение: {first.get('match_reason')}, job={first.get('job_id')})",
            "evidence": {"application_id": first.get("id"), "status": first.get("status"),
                         "match_reason": first.get("match_reason"), "job_id": first.get("job_id")},
        })
    extra = {}
    try:
        extra = json.loads(job.get("extra") or "{}")
    except (TypeError, ValueError):
        extra = {}
    gate_by = {str(g.get("gate") or ""): g for g in gates}
    if extra.get("vacancy_closed") is True or _gate_failed((gate_by.get("vacancy_open") or {}).get("status")):
        g = gate_by.get("vacancy_open") or {}
        reasons.append({
            "kind": "vacancy_closed", "gate": "vacancy_open",
            "reason": "вакансия закрыта: " + str(g.get("reason") or "vacancy_closed"),
            "evidence": {"vacancy_closed": extra.get("vacancy_closed"), "gate": g.get("status")},
        })

    # Final mandatory constraints from gates (direct employer, field pay,
    # location, start date, training ad, etc.).
    for g in gates:
        if _gate_failed(g.get("status")):
            reasons.append({
                "kind": "mandatory_failure", "gate": str(g.get("gate") or ""),
                "reason": f"{g.get('gate')}: {g.get('reason')}",
                "evidence": {"gate": g.get("gate"), "status": g.get("status"), "reason": g.get("reason")},
            })
    bl = _blocklist_reason(job, card.get("company"), desc, blocked_companies, blocked_keywords)
    if bl:
        reasons.append({
            "kind": "blocklist", "gate": "blocklist",
            "reason": f"блок-лист владельца: {bl[0]}",
            "evidence": bl[1],
        })
    if match.get("hard_block") and not any(r["kind"] == "mandatory_failure" for r in reasons):
        reasons.append({
            "kind": "hard_block", "gate": "hard_block",
            "reason": "подтверждённое обязательное препятствие: " + "; ".join(match.get("hard_block_reasons") or [])[:200],
            "evidence": {"hard_block_reasons": match.get("hard_block_reasons") or []},
        })
    # Andrew's standing direct-employer rule is applied here at the final
    # stage even when the original search snapshot was evaluated under an
    # empty/legacy constraint context.  Explicit agency wording excludes;
    # unverified/unknown remains viewable with an explicit check warning.
    direct_employer_unknown = False
    if direct_only_required:
        company_check = card.get("company") or job.get("company")
        url_check = job.get("apply_url") or job.get("url")
        posted_by, posted_reason, posted_conf = seller.classify_detailed(
            company_check, desc, extra.get("recruiter"), url_check,
        )
        has_direct_fail = any(
            r.get("kind") == "mandatory_failure" and r.get("gate") == "direct_employer"
            for r in reasons
        )
        if posted_by == "agency" and not has_direct_fail:
            reasons.append({
                "kind": "mandatory_failure", "gate": "direct_employer",
                "reason": f"direct_employer: только прямой работодатель; агентство/рекрутер: {posted_reason}",
                "evidence": {"posted_by": posted_by, "confidence": posted_conf,
                             "posted_by_reason": posted_reason},
            })
        elif posted_by != "employer" or posted_conf != "confirmed":
            direct_employer_unknown = True
    if reasons:
        return {"eligible": False, "disposition": "excluded", "reasons": reasons,
                "direct_employer_unknown": direct_employer_unknown}

    # Every finalist must have an agent semantic Evidence Matrix on the full
    # cleaned description.
    rows = list(match.get("evidence_matrix") or [])
    sem = bool(match.get("semantic_used"))
    mstatus = str(match.get("match_status") or card.get("match_status") or "")
    desc_status = str(card.get("description_status") or (match.get("description_completeness") or {}).get("description_status") or "")
    if not sem:
        return {
            "eligible": False, "disposition": "excluded_from_final",
            "reasons": [{
                "kind": "semantic_required", "gate": "semantic",
                "reason": "нет смысловой Evidence Matrix (только предварительная оценка) — финалист требует семантической проверки",
                "evidence": {"evaluation_key": (card.get("match") or {}).get("evaluation_key"),
                             "semantic_used": sem, "match_status": mstatus},
            }],
        }
    if mstatus in ("insufficient_evidence", "preliminary_match") or desc_status in ("partial", "card", "stub"):
        return {
            "eligible": False, "disposition": "excluded_from_final",
            "reasons": [{
                "kind": "insufficient_evidence", "gate": "description",
                "reason": f"неполное/краткое описание ({desc_status or mstatus}) — недостаточно данных для финала",
                "evidence": {"match_status": mstatus, "description_status": desc_status,
                             "description_chars": len(desc)},
            }],
        }
    if not selection_mod.view_eligible_card(card):
        cm = card.get("candidate_match_exact")
        if cm is None:
            cm = match.get("candidate_match_exact")
        if cm is not None and float(cm) < selection_mod.OWNER_VIEW_MIN_CM:
            reason = f"CM {float(cm):g} ниже порога просмотра {selection_mod.OWNER_VIEW_MIN_CM:g}"
            kind = "below_view_floor"
        elif match.get("description_completeness") and (
            (match.get("description_completeness") or {}).get("truncated")
            or (match.get("description_completeness") or {}).get("heading_truncated")
        ):
            reason = "описание обрезано — предварительный просмотр без полной матрицы запрещён"
            kind = "description_incomplete"
        else:
            reason = "не проходит условие списка просмотра (нет числовой CM или не выполнены условия предварительной оценки)"
            kind = "not_view_eligible"
        return {
            "eligible": False, "disposition": "excluded_from_final",
            "reasons": [{
                "kind": kind, "gate": "view_eligibility", "reason": reason,
                "evidence": {"candidate_match_exact": cm, "description_status": desc_status,
                             "semantic_used": sem},
            }],
        }
    possible = _history_possible_matches(history)
    return {
        "eligible": True, "disposition": "eligible", "reasons": [],
        "possible_repeats": possible,
        "direct_employer_unknown": direct_employer_unknown,
    }


def _question_text(card: dict[str, Any], history: dict[str, Any]) -> str | None:
    existing = auto_check_ru(card, history)
    if existing:
        return existing
    qs = [str(q) for q in (card.get("questions") or []) if q]
    if qs:
        return qs[0][:300]
    missing = (card.get("match") or {}).get("missing") or []
    if missing:
        return "; ".join(str(x) for x in missing[:2])[:240]
    return None


def _merge_variant_locations(job: dict[str, Any], variants: list[dict[str, Any]]) -> list[str]:
    out = list(_locations_from_job(job, {"location_options": []}))
    for variant in variants:
        for loc in _locations_from_job(variant, {"location_options": []}):
            if loc not in out:
                out.append(loc)
    return out[:50]


def _compact_history(history: dict[str, Any]) -> dict[str, Any]:
    return {
        "history_kind": history.get("history_kind"),
        "verdict": history.get("verdict"),
        "confirmed_count": int(history.get("confirmed_count") or 0),
        "evidence_count": int(history.get("evidence_count") or 0),
        "possible_count": int(history.get("possible_count") or 0),
        "application_status": history.get("application_status"),
        "application_date": history.get("application_date"),
        "confirmed_matches": [
            {k: m.get(k) for k in ("id", "job_id", "status", "match_reason", "evidence_source")}
            for m in (history.get("confirmed_matches") or [])[:3]
        ],
        "evidence_matches": [
            {k: m.get(k) for k in ("id", "job_id", "status", "match_reason", "evidence_source")}
            for m in (history.get("evidence_matches") or [])[:3]
        ],
        "possible_matches": [
            {k: m.get(k) for k in ("id", "job_id", "status", "match_reason")}
            for m in (history.get("possible_matches") or [])[:3]
        ],
    }


def _source_from_record(rec: dict[str, Any], history: dict[str, Any]) -> dict[str, Any]:
    card = rec["card"]
    match = card.get("match") if isinstance(card.get("match"), dict) else {}
    payload = rec.get("payload") or {}
    rows = list(payload.get("rows") or [])
    conds = list(payload.get("conditions") or [])
    desc_info = match.get("description_completeness") or payload.get("desc_info") or {}
    return {
        "description": rec.get("description") or "",
        "description_length": len(rec.get("description") or ""),
        "description_status": card.get("description_status") or desc_info.get("description_status"),
        "desc_info": desc_info if isinstance(desc_info, dict) else {},
        "semantic_used": bool(match.get("semantic_used")),
        "match_status": match.get("match_status") or card.get("match_status"),
        "candidate_match_exact": match.get("candidate_match_exact"),
        "opportunity_confirmed": card.get("opportunity_confirmed"),
        "requirements_reference": requirements_reference_from_payload(payload),
        "requirements_rows_total": len(rows),
        "conditions_rows_total": len(conds),
        "matrix_total": len(rows),
        "gates": [
            {k: g.get(k) for k in ("gate", "status", "reason") if k in g}
            for g in (card.get("gates") or []) if isinstance(g, dict)
        ],
        "unknown_conditions": list(match.get("unknown_conditions") or []),
        "missing": list(match.get("missing") or []),
        "questions": list(card.get("questions") or []),
        "hard_block": bool(match.get("hard_block")),
        "hard_block_reasons": list(match.get("hard_block_reasons") or []),
        "salary_conflict": card.get("salary_conflict"),
        "evaluation_key": rec.get("evaluation_key"),
        "cv_id": rec.get("cv_id"),
        "cv_filename": rec.get("cv_filename"),
        "role_domain": rec.get("role_domain"),
        "constraints_hash": rec.get("constraints_hash"),
        "source": rec.get("source"),
        "history": _compact_history(history or {}),
        "possible_matches": _history_possible_matches(history or {}),
        "match_competence": {
            "confidence": card.get("match_confidence") or match.get("confidence"),
            "missing": list(match.get("missing") or [])[:6],
        },
    }


def _apply_enrichment(base: dict[str, Any], enrichment: dict[str, Any]) -> dict[str, Any]:
    fields = copy.deepcopy(base)
    for key in (
        "title", "title_is_working", "company", "agency_name", "advertiser_type",
        "sector", "locations", "work_mode", "office_days_per_week",
        "schedule_note_ru", "salary", "summary_ru", "why_ru", "check_ru",
        "requirements", "source_url",
    ):
        if isinstance(enrichment, dict) and key in enrichment:
            fields[key] = copy.deepcopy(enrichment[key])
    return fields


def _validate_field_value(field: str, value: Any, job_state: dict[str, Any] | None = None) -> list[str]:
    """Validate one enrichment field; returns Russian error reasons."""
    if field in ("company", "agency_name"):
        if value is None:
            return []
        if not isinstance(value, str) or len(value) > 300:
            return [f"{field}: ожидается строка до 300 символов или null"]
        if "\x00" in value:
            return [f"{field}: недопустимый символ"]
        return []
    if field == "advertiser_type":
        if value not in ADVERTISER_TYPES + (None,):
            return ["advertiser_type: допустимо direct/agency/unknown или null"]
        return []
    if field == "sector":
        if value not in SECTORS + (None,):
            return ["sector: допустимо private/public/nonprofit/unknown или null"]
        return []
    if field == "work_mode":
        if value not in WORK_MODES + (None,):
            return ["work_mode: допустимо remote/hybrid/onsite/field/mixed/unknown или null"]
        return []
    if field == "title":
        if not isinstance(value, str) or not value.strip() or len(value) > 500:
            return ["title: ожидается непустая строка до 500 символов"]
        if "\x00" in value:
            return ["title: недопустимый символ"]
        return []
    if field == "title_is_working":
        if value is not None and not isinstance(value, bool):
            return ["title_is_working: ожидается true/false или null"]
        return []
    if field == "locations":
        if value is None:
            return []
        if not isinstance(value, list) or len(value) > 50:
            return ["locations: ожидается массив до 50 локаций или null"]
        for i, item in enumerate(value):
            if not isinstance(item, str) or not item.strip() or len(item) > 300:
                return [f"locations[{i}]: ожидается непустая строка до 300 символов"]
        return []
    if field == "office_days_per_week":
        if value is None:
            return []
        if (
            not isinstance(value, list) or len(value) != 2
            or any(isinstance(x, bool) or not isinstance(x, int) or not 0 <= x <= 7 for x in value)
            or value[0] > value[1]
        ):
            return ["office_days_per_week: ожидается [минимум, максимум] целых 0..7 или null"]
        return []
    if field == "schedule_note_ru":
        if value is None:
            return []
        if not isinstance(value, str) or len(value) > 1000:
            return ["schedule_note_ru: ожидается строка до 1000 символов или null"]
        return []
    if field == "salary":
        if value is None:
            return []
        if not isinstance(value, dict):
            return ["salary: ожидается объект зарплаты или null"]
        errors: list[str] = []
        unknown = set(value) - set(SALARY_KEYS)
        if unknown:
            errors.append("salary: неизвестные поля " + ", ".join(sorted(unknown)))
        if value.get("kind") not in SALARY_KINDS + (None,):
            errors.append("salary.kind: допустимо employer/estimate/unknown")
        if value.get("period") not in SALARY_PERIODS + (None,):
            errors.append("salary.period: допустимо year/month/week/day/hour/unknown")
        cur = value.get("currency")
        if cur is not None and (not isinstance(cur, str) or not _CURRENCY_RE.match(cur)):
            errors.append("salary.currency: три заглавные латинские буквы ISO 4217")
        lo, hi = value.get("minimum"), value.get("maximum")
        for name, val in (("minimum", lo), ("maximum", hi)):
            if val is not None and (
                isinstance(val, bool) or not isinstance(val, (int, float))
                or not math.isfinite(float(val)) or val < 0
            ):
                errors.append(f"salary.{name}: неотрицательное число или null")
        if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) and lo > hi:
            errors.append("salary.minimum: минимум больше максимума")
        if (lo is not None or hi is not None) and not cur:
            errors.append("salary.currency: валюта обязательна при указании суммы")
        raw = value.get("raw")
        if raw is not None and (not isinstance(raw, str) or len(raw) > 300):
            errors.append("salary.raw: строка до 300 символов")
        return errors
    if field == "source_url":
        if value is None:
            return []
        cleaned = _clean_url(value)
        if cleaned is None:
            return ["source_url: допустима только абсолютная HTTP(S)-ссылка без логина/пароля/пробелов"]
        if job_state is not None:
            job = job_state.get("job_row") or {}
            extra = {}
            try:
                extra = json.loads(job.get("extra") or "{}")
            except (TypeError, ValueError):
                extra = {}
            allowed = {
                _clean_url(job.get("url")), _clean_url(job.get("apply_url")),
                _clean_url(extra.get("canonical_url_key")),
            }
            if cleaned not in allowed:
                return ["source_url: ссылка должна быть сохранённым адресом этой вакансии (url/apply_url)"]
        return []
    if field in ("summary_ru", "why_ru", "check_ru"):
        if value is None:
            return []
        if not isinstance(value, str):
            return [f"{field}: ожидается строка или null"]
        return text_quality_issues(field, value)
    if field == "requirements":
        return []
    return []


def _must_confirm(job_state: dict[str, Any]) -> bool:
    base = job_state.get("base") or {}
    check = str(base.get("check_ru") or "").strip().lower()
    if check.startswith("сначала уточнить"):
        return True
    source = job_state.get("source") or {}
    if source.get("direct_employer_unknown"):
        return True
    if source.get("possible_matches") and not (
        source.get("history", {}).get("confirmed_count") or source.get("history", {}).get("evidence_count")
    ):
        return True
    for g in source.get("gates") or []:
        if str(g.get("status") or "").upper() == "UNKNOWN":
            return True
    return False


def refresh_job_state(job_state: dict[str, Any]) -> dict[str, Any]:
    """Recompute fields, missing enrichment list and quality issues."""
    base = job_state.get("base") or {}
    enrichment = job_state.get("enrichment") or {}
    source = job_state.get("source") or {}
    fields = _apply_enrichment(base, enrichment)
    issues: list[dict[str, Any]] = []
    missing: list[str] = []
    must_confirm = _must_confirm(job_state)
    job_state["must_confirm"] = must_confirm
    for field in (
        "title", "title_is_working", "company", "agency_name", "advertiser_type",
        "sector", "locations", "work_mode", "office_days_per_week",
        "schedule_note_ru", "salary", "source_url",
    ):
        for err in _validate_field_value(field, fields.get(field), job_state):
            issues.append({"path": field, "reason": err})
    for field in ("summary_ru", "why_ru", "check_ru"):
        value = fields.get(field)
        if value is None or (isinstance(value, str) and not value.strip()):
            if field == "summary_ru":
                missing.append("summary_ru")
            elif field == "why_ru":
                missing.append("why_ru")
            elif field == "check_ru":
                auto = str(base.get("check_ru") or "").strip()
                if auto or must_confirm:
                    missing.append("check_ru")
            continue
        if not isinstance(value, str):
            issues.append({"path": field, "reason": f"{field}: ожидается строка"})
            continue
        for err in text_quality_issues(field, value):
            issues.append({"path": field, "reason": err})
        if field == "check_ru" and must_confirm and not value.strip().lower().startswith("сначала уточнить"):
            issues.append({
                "path": "check_ru",
                "reason": "check_ru: при обязательных неизвестных/риске повтора начните со слов «Сначала уточнить»",
            })
    req_value = fields.get("requirements")
    if req_value is None:
        missing.append("requirements")
    else:
        payload_sim = {
            "rows": [r for r in (source.get("requirements_reference") or []) if r.get("matrix_kind") == "requirement"],
            "conditions": [r for r in (source.get("requirements_reference") or []) if r.get("matrix_kind") == "condition"],
            "desc_info": source.get("desc_info") or {},
        }
        normalized, req_issues = validate_requirements(
            req_value, description=str(source.get("description") or ""),
            payload=payload_sim, card={"match": {"description_completeness": source.get("desc_info") or {}}},
        )
        for it in req_issues:
            issues.append({"path": it.get("path"), "reason": it.get("reason")})
        if normalized is not None:
            fields["requirements"] = normalized
            if not (normalized.get("required") or normalized.get("preferred") or normalized.get("unspecified")):
                if normalized.get("coverage") != "unknown":
                    missing.append("requirements")
        else:
            missing.append("requirements")
    if not fields.get("title"):
        issues.append({"path": "title", "reason": "title: название вакансии не может быть пустым"})
    job_state["fields"] = fields
    job_state["missing_fields"] = list(dict.fromkeys(missing))
    job_state["quality_issues"] = issues
    return job_state


def _previous_enrichment_map(draft: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not isinstance(draft, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for jid, job in (draft.get("jobs") or {}).items():
        if isinstance(job, dict) and isinstance(job.get("enrichment"), dict):
            out[str(jid)] = copy.deepcopy(job["enrichment"])
    return out


def _auto_title(settings, branches: list[dict[str, Any]]) -> str:
    domains = {str(b.get("role_domain") or "") for b in branches}
    queries = [str(b.get("query") or "").strip() for b in branches if b.get("query")]
    if "engineering_geology" in domains and "data_engineering" in domains:
        base = "Инженерная геология и Environmental Data"
    elif "engineering_geology" in domains:
        base = "Инженерная геология и геотехника"
    elif "data_engineering" in domains:
        q = queries[0].lower() if queries else ""
        if any(w in q for w in ("data", "python", "software", "developer", "analyst", "automation", "qa", "test")):
            base = "Data Engineering, разработка, автоматизация и QA"
        else:
            base = "Вакансии по направлению данных и разработки"
    else:
        base = "Подборка вакансий"
    locs: list[str] = []
    for b in branches:
        # location is stored in search params; fall back to query path
        loc = str((b.get("params") or {}).get("location") or "").strip()
        if loc and loc.lower() != "uk" and loc not in locs:
            locs.append(loc)
    suffix = f" · {', '.join(locs[:2])}" if locs else " · Великобритания"
    return (base + suffix)[:500]


def _auto_area(branches: list[dict[str, Any]]) -> str | None:
    locs: list[str] = []
    for b in branches:
        loc = str((b.get("params") or {}).get("location") or "").strip()
        if not loc:
            continue
        if loc.lower() == "uk":
            loc = "Великобритания"
        if loc not in locs:
            locs.append(loc)
    if not locs:
        return None
    return ", ".join(locs)[:300]


def _validate_title_input(title: str | None) -> str | None:
    if title is None:
        return None
    t = str(title).strip()
    if not t or len(t) > 500:
        raise ReportError("invalid_title", "Заголовок подборки должен быть непустой строкой до 500 символов.")
    if not _CYRILLIC_RE.search(t):
        raise ReportError("invalid_title", "Заголовок подборки должен быть на русском языке.")
    return t


def _search_specs(
    search_ids: list[str] | None, searches: list[Any] | None,
) -> list[tuple[str, dict[str, Any] | None]]:
    specs: list[tuple[str, dict[str, Any] | None]] = []
    seen: set[str] = set()
    if searches:
        for item in searches:
            if isinstance(item, str):
                sid, cons = item.strip(), None
            elif isinstance(item, dict):
                sid = str(item.get("search_id") or item.get("id") or "").strip()
                cons = item.get("constraints") if isinstance(item.get("constraints"), dict) else None
            else:
                continue
            if not sid:
                raise ReportError("invalid_search_spec", "Каждый элемент searches должен содержать search_id.",
                                  details=[{"path": "searches", "reason": "пустой search_id"}])
            if sid in seen:
                continue
            seen.add(sid)
            specs.append((sid, cons))
    for sid in search_ids or []:
        sid = str(sid or "").strip()
        if sid and sid not in seen:
            seen.add(sid)
            specs.append((sid, None))
    if not specs:
        raise ReportError(
            "search_ids_required",
            "Нужно передать точные search_ids завершённых поисков текущего задания.",
            next_action="вызовите publish_job_report(action='prepare', search_ids=[...], constraints={...})",
        )
    return specs


async def _publish_publication_response(pub: dict[str, Any], *, action: str = "prepare") -> dict[str, Any]:
    response = pub.get("response") or {}
    out = {
        "ok": True,
        "action": action,
        "status": "published",
        "already_published": True,
        "published": True,
        "reused": True,
        "draft_id": pub.get("draft_id"),
        "external_report_id": pub.get("external_report_id"),
        "report_id": pub.get("report_id"),
        "url": pub.get("url"),
        "job_count": pub.get("job_count"),
        "created_at": pub.get("created_at"),
        "next_action": (
            "Отдайте Andrew подтверждённую ссылку из ответа и короткое число вакансий; "
            "не создавайте новую публикацию без явного нового запроса."
        ),
    }
    if response.get("short_message"):
        out["short_message"] = response["short_message"]
    return out


async def prepare_draft(
    conn,
    settings,
    *,
    search_ids: list[str] | None = None,
    searches: list[Any] | None = None,
    constraints: dict[str, Any] | None = None,
    top_n: int = DEFAULT_TOP_N,
    title: str | None = None,
    area: str | None = None,
    is_demo: bool = False,
    new_revision: bool = False,
    allow_agencies: bool = False,
    completion_fn,
) -> dict[str, Any]:
    from . import evaluation  # local import keeps module load light

    specs = _search_specs(search_ids, searches)
    all_search_ids = [sid for sid, _ in specs]
    try:
        top_n_int = int(top_n or DEFAULT_TOP_N)
    except (TypeError, ValueError):
        raise ReportError("invalid_top_n", "top_n должен быть целым числом 1..100.")
    top_n_int = max(1, min(MAX_JOBS, top_n_int))
    is_demo_flag = bool(is_demo)
    custom_title = _validate_title_input(title)
    custom_area = str(area).strip()[:300] if isinstance(area, str) and area.strip() else None
    if custom_area is not None and not _CYRILLIC_RE.search(custom_area):
        # Geography can keep Latin proper names (Blackpool/UK); allow it as-is.
        pass

    if not new_revision:
        pub = await load_publication(conn, search_ids=all_search_ids)
        if pub and pub.get("status") == "published":
            return await _publish_publication_response(pub, action="prepare")
        prev_draft = await find_latest_draft(conn, all_search_ids, include_published=False)
    else:
        prev_draft = None

    shared_effective, shared_meta = _normalize_target_constraints(
        constraints, settings, allow_agencies=allow_agencies,
    )
    shared_hash = _constraints_hash(shared_effective)
    # Validate search IDs before CV/context work so a typo gets a concrete error.
    for sid, _override in specs:
        cur = await conn.execute("SELECT 1 FROM searches WHERE id=?", (sid,))
        if await cur.fetchone() is None:
            raise ReportError(
                "unknown_search_id", f"Поиск {sid} не найден в локальной базе.",
                next_action="передайте точный search_id завершённого поиска текущего задания",
                search_id=sid,
            )
    cv_contexts = await _active_cv_contexts(conn, settings)
    if not cv_contexts:
        raise ReportError(
            "no_active_cv", "Не найдено ни одного активного канонического CV для контекста оценки.",
            next_action="вызовите list_cvs()/sync_cvs() и убедитесь, что активны два канонических CV",
        )
    blocked_companies, blocked_keywords = await db.load_blocked_norms(conn)

    branches: list[dict[str, Any]] = []
    raw_branch_errors: list[dict[str, Any]] = []
    for sid, override in specs:
        try:
            b = await _search_branch(
                conn, settings, sid,
                cv_contexts=cv_contexts,
                constraints_override=override,
                shared_effective=shared_effective,
                shared_meta=shared_meta,
                shared_hash=shared_hash,
                allow_agencies=allow_agencies,
                completion_fn=completion_fn,
                blocked_companies=blocked_companies,
                blocked_keywords=blocked_keywords,
                active_cv_docs={},
            )
            branches.append(b)
        except ReportError as exc:
            raw_branch_errors.append(exc.payload() | {"search_id": sid})
            if len(specs) == 1:
                raise
    if raw_branch_errors:
        raise ReportError(
            "search_not_complete",
            "Не все поиски задания завершены и готовы к финальной подборке.",
            next_action="устраните причины по каждому search_id и повторите prepare",
            branches=[{
                "search_id": b.get("search_id"),
                "full_search_status": b.get("full_search_status"),
                "coverage_status": b.get("coverage_status"),
                "queue_remaining": b.get("queue_remaining"),
                "raw_findings_pending": b.get("raw_findings_pending"),
                "raw_findings_unresolved": b.get("raw_findings_unresolved"),
                "next_action": b.get("next_action"),
            } for b in branches] + raw_branch_errors,
        )

    # Group every evaluated card by job, then add separately-run other-CV
    # evaluations where they exist for the same vacancy.
    records_by_job: dict[str, list[dict[str, Any]]] = {}
    candidate_job_rows: dict[str, dict[str, Any]] = {}
    for b in branches:
        for rec in b.get("records") or []:
            jid = str(rec.get("job_id") or "")
            if not jid:
                continue
            rec["_branch_search_id"] = b.get("search_id")
            records_by_job.setdefault(jid, []).append(rec)
            candidate_job_rows.setdefault(jid, rec["job"])
    await _standalone_cross_cv_records(
        conn, settings, candidate_job_rows, records_by_job, cv_contexts,
    )

    history_by_job = await db.history_summaries(
        conn, list(candidate_job_rows.values()),
    )

    chosen: dict[str, dict[str, Any]] = {}
    dispositions: dict[str, dict[str, Any]] = {}
    for jid, recs in records_by_job.items():
        job = candidate_job_rows[jid]
        desc = recs[0].get("description") or ""
        if len(recs) == 1:
            best, choice_reason = recs[0], "единственная доступная оценка"
        else:
            best, choice_reason = choose_interdisciplinary_record(
                recs, title=str(job.get("title") or ""), description=desc,
            )
        card = copy.deepcopy(best["card"])
        history = history_by_job.get(jid) or {}
        active = _history_active_matches(history)
        if active:
            statuses = {str(m.get("status") or "").lower() for m in active}
            card["history_status"] = "already_applied" if statuses & {"submitted", "interview", "offer"} else "application_in_progress"
        elif history.get("history_kind") == "prior_attempt":
            card["history_status"] = "prior_failed_or_withdrawn"
        else:
            card["history_status"] = "none"
        card["cv_id"] = best.get("cv_id")
        card["cv_filename"] = best.get("cv_filename")
        card["_description_compare_text"] = re.sub(
            r"[^a-z0-9]+", " ", desc.lower()
        )[:12000]
        cand = {
            "job_id": jid, "record": best, "card": card, "job": job,
            "description": desc, "payload": best.get("payload") or {},
            "history": history,
            "search_ids": sorted({str(r.get("search_id")) for r in recs if r.get("search_id")}),
            "cv_ids": sorted({str(r.get("cv_id")) for r in recs if r.get("cv_id")}),
        }
        chosen[jid] = cand | {"choice_reason": choice_reason, "records": recs}
        target_direct_only = any(bool(r.get("direct_only_required")) for r in recs)
        dispositions[jid] = _candidate_disposition(
            cand, blocked_companies=blocked_companies, blocked_keywords=blocked_keywords,
            direct_only_required=target_direct_only,
        )

    eligible_cards = [
        chosen[jid]["card"] for jid in chosen
        if dispositions[jid].get("eligible")
    ]
    shortlist = selection_mod.build_owner_shortlist(
        eligible_cards, top_n=top_n_int, include_reserve=True, clamp_top_n=False,
    )
    top_entries = list(shortlist.get("top") or [])
    reserve_entries = list(shortlist.get("reserve") or [])

    # Initial score-ordered top before final-stage exclusions (audit baseline).
    def _initial_sort_key(jid: str) -> tuple:
        cand = chosen[jid]
        card = cand["card"]
        score = selection_mod.owner_rank_score(card)
        cm = card.get("candidate_match_exact")
        if cm is None:
            cm = (card.get("match") or {}).get("candidate_match_exact") or 0
        ov = float(card.get("opportunity_confirmed", card.get("opportunity_value")) or 0)
        return (
            0 if score is not None else 1,
            -(float(score) if score is not None else ov),
            -float(cm),
            str(card.get("title") or ""),
            jid,
        )

    initial_ranked = sorted(chosen.keys(), key=_initial_sort_key)
    initial_top_ids = initial_ranked[:top_n_int]
    initial_position = {jid: i + 1 for i, jid in enumerate(initial_ranked)}

    coverage, coverage_note = _aggregate_coverage(branches)
    searched_candidates = [
        _utc_iso(b.get("created_at")) for b in branches if _utc_iso(b.get("created_at"))
    ]
    if searched_candidates:
        searched_at = min(searched_candidates)
    else:
        searched_at = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    auto_title = _auto_title(settings, branches)
    resolved_title = custom_title or auto_title
    resolved_area = custom_area or _auto_area(branches)
    if not top_entries and not coverage_note:
        coverage_note = None

    # Context key for draft reuse (sorted so request/input order does not matter).
    ctx_key_payload = {
        "searches": sorted([
            {"search_id": b.get("search_id"), "cv_id": b.get("cv_id"), "constraints_hash": b.get("constraints_hash")}
            for b in branches
        ], key=lambda x: str(x.get("search_id"))),
        "top_n": top_n_int,
        "is_demo": is_demo_flag,
        "allow_agencies": bool(allow_agencies),
    }
    context_key = _constraints_hash(ctx_key_payload)

    reuse = bool(
        prev_draft
        and not new_revision
        and prev_draft.get("status") != "published"
        and prev_draft.get("context_key") == context_key
    )
    prev_enrichment = _previous_enrichment_map(prev_draft if reuse else None)
    if reuse:
        draft_id = str(prev_draft.get("draft_id"))
        external_report_id = str(prev_draft.get("external_report_id"))
        created_at = str(prev_draft.get("created_at") or now_iso())
    else:
        draft_id = "jrd_" + uuid.uuid4().hex[:12]
        external_report_id = "wr-" + uuid.uuid4().hex
        created_at = now_iso()

    family_to_variants: dict[str, list[str]] = {}
    for entry in top_entries + reserve_entries:
        primary = str(entry.get("job_id") or "")
        others = [str(x) for x in (entry.get("same_role_other_job_ids") or []) if x]
        if primary and others:
            family_to_variants[primary] = others
    variant_to_primary: dict[str, str] = {}
    for primary, others in family_to_variants.items():
        for other in others:
            variant_to_primary[other] = primary

    def _variant_history_and_locations(primary: str, others: list[str]) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
        base_history = history_by_job.get(primary) or {}
        combined = copy.deepcopy(base_history) if base_history else {}
        possible: list[dict[str, Any]] = list(combined.get("possible_matches") or [])
        locs = _merge_variant_locations(
            candidate_job_rows.get(primary) or {},
            [candidate_job_rows.get(o) or {} for o in others],
        )
        merged_variants = []
        for other in others:
            ohist = history_by_job.get(other) or {}
            for m in _history_possible_matches(ohist):
                if m not in possible:
                    possible.append(m)
            merged_variants.append({
                "job_id": other,
                "title": (candidate_job_rows.get(other) or {}).get("title"),
                "company": (candidate_job_rows.get(other) or {}).get("company"),
                "url": (candidate_job_rows.get(other) or {}).get("url"),
                "possible_history": bool(_history_possible_matches(ohist)),
            })
        combined["possible_matches"] = possible
        combined["possible_count"] = len(possible)
        if possible and not combined.get("possible_matches"):
            combined["possible_matches"] = possible
        return combined, locs, {"variants": merged_variants, "locations": locs}

    jobs_map: dict[str, dict[str, Any]] = {}
    top_map: dict[str, int] = {}
    for entry in top_entries:
        jid = str(entry.get("job_id") or "")
        if not jid or jid not in chosen:
            continue
        rank = int(entry.get("rank") or (len(top_map) + 1))
        cand = chosen[jid]
        rec = cand["record"]
        job = cand["job"]
        card = cand["card"]
        desc = cand["description"]
        others = [str(x) for x in (entry.get("same_role_other_job_ids") or []) if x]
        combined_history, merged_locs, variant_info = _variant_history_and_locations(jid, others)
        base = extract_base_fields(
            job=job, card=card, description=desc, history=combined_history,
        )
        if merged_locs:
            base["locations"] = merged_locs
        possible_merged = variant_info["variants"]
        if others and possible_merged:
            if combined_history.get("possible_matches") and not str(base.get("check_ru") or "").lower().startswith("сначала уточнить"):
                base["check_ru"] = auto_check_ru(card, combined_history)
        source = _source_from_record(rec, combined_history)
        source["possible_matches"] = _history_possible_matches(combined_history)
        disp_for_job = dispositions.get(jid) or {}
        source["direct_employer_unknown"] = bool(disp_for_job.get("direct_employer_unknown"))
        source["description"] = desc
        if source["direct_employer_unknown"]:
            existing_check = str(base.get("check_ru") or "").strip()
            direct_q = "подтвердите, что это прямой работодатель, а не агентство"
            if not existing_check.lower().startswith("сначала уточнить"):
                base["check_ru"] = "Сначала уточнить: " + direct_q + "."
            elif direct_q not in existing_check.lower():
                rest = existing_check[len("Сначала уточнить:"):].strip()
                base["check_ru"] = ("Сначала уточнить: " + direct_q + (("; " + rest) if rest else "."))[:900]
        enrichment = copy.deepcopy(prev_enrichment.get(jid) or {})
        job_state: dict[str, Any] = {
            "job_id": jid,
            "rank": rank,
            "base": base,
            "enrichment": enrichment,
            "source": source,
            "job_row": job,
            "provenance": {
                "evaluation_key": rec.get("evaluation_key"),
                "cv_id": rec.get("cv_id"),
                "cv_filename": rec.get("cv_filename"),
                "role_domain": rec.get("role_domain"),
                "constraints_hash": rec.get("constraints_hash"),
                "search_ids": cand.get("search_ids") or [],
                "evaluation_source": rec.get("source"),
                "cv_choice_reason": cand.get("choice_reason"),
                "same_role_other_job_ids": others,
                "merged_job_ids": others,
                "merged_variants": variant_info["variants"],
                "initial_position": initial_position.get(jid),
                "matrix_total": source.get("matrix_total"),
                "semantic_used": source.get("semantic_used"),
                "candidate_match_exact": source.get("candidate_match_exact"),
                "opportunity_confirmed": source.get("opportunity_confirmed"),
                "owner_rank_score": selection_mod.owner_rank_score(card),
                "entered_from_position": (
                    initial_position.get(jid) if initial_position.get(jid, 99) > top_n_int else None
                ),
            },
            "history": _compact_history(combined_history),
        }
        jobs_map[jid] = refresh_job_state(job_state)
        top_map[jid] = rank

    reserve_rows: list[dict[str, Any]] = []
    reserve_map: dict[str, int] = {}
    reserve_cache: dict[str, dict[str, Any]] = {}
    for entry in reserve_entries:
        jid = str(entry.get("job_id") or "")
        if not jid or jid not in chosen:
            continue
        rpos = int(entry.get("rank") or 0)
        reserve_map[jid] = rpos
        cand = chosen[jid]
        card = cand["card"]
        reserve_cache[jid] = entry
        reserve_rows.append({
            "job_id": jid,
            "reserve_position": rpos,
            "rank": rpos,
            "title": cand["job"].get("title"),
            "company": cand["job"].get("company"),
            "location": cand["job"].get("location_text"),
            "owner_rank_score": entry.get("owner_rank_score"),
            "provisional": entry.get("provisional"),
            "candidate_match_exact": card.get("candidate_match_exact")
            or (card.get("match") or {}).get("candidate_match_exact"),
            "opportunity_confirmed": card.get("opportunity_confirmed"),
            "same_role_other_job_ids": list(entry.get("same_role_other_job_ids") or []),
            "question": _question_text(card, history_by_job.get(jid) or {}),
            "reason_in_reserve": (
                "ниже границы запрошенного топа после итогового ранжирования; "
                "семантическая матрица и финальные условия пройдены"
            ),
            "evaluation_key": (card.get("match") or {}).get("evaluation_key"),
            "cv_id": cand["record"].get("cv_id"),
        })

    # Registry for every evaluated candidate + merged duplicates.
    registry: list[dict[str, Any]] = []
    for jid in sorted(
        chosen.keys(),
        key=lambda j: (initial_position.get(j, 9999), j),
    ):
        cand = chosen[jid]
        card = cand["card"]
        disp = dispositions.get(jid) or {}
        item: dict[str, Any] = {
            "job_id": jid,
            "title": cand["job"].get("title"),
            "company": cand["job"].get("company"),
            "url": cand["job"].get("url"),
            "source": cand["job"].get("source"),
            "initial_position": initial_position.get(jid),
            "evaluation_key": (card.get("match") or {}).get("evaluation_key"),
            "cv_id": cand["record"].get("cv_id"),
            "owner_rank_score": selection_mod.owner_rank_score(card),
            "candidate_match_exact": card.get("candidate_match_exact")
            or (card.get("match") or {}).get("candidate_match_exact"),
            "opportunity_confirmed": card.get("opportunity_confirmed"),
            "possible_repeat": bool(_history_possible_matches(history_by_job.get(jid) or {})),
            "history_warning_ru": (
                "Возможный повтор: похожая заявка уже есть в истории, но она не подтверждена; "
                "перед решением сверьте её с работодателем."
                if _history_possible_matches(history_by_job.get(jid) or {}) else None
            ),
        }
        if jid in top_map:
            item.update({
                "disposition": "published",
                "published_rank": top_map[jid],
                "reason": "включена в итоговый топ",
                "evidence": {"evaluation_key": item["evaluation_key"]},
            })
        elif jid in variant_to_primary:
            primary = variant_to_primary[jid]
            item.update({
                "disposition": "merged",
                "merged_into": primary,
                "reason": "та же роль/публикация того же работодателя; офисы объединены в основной позиции",
                "evidence": {
                    "primary_job_id": primary,
                    "same_role_other_job_ids": family_to_variants.get(primary) or [],
                    "primary_published_rank": top_map.get(primary),
                    "primary_reserve_position": reserve_map.get(primary),
                },
            })
        elif jid in reserve_map:
            item.update({
                "disposition": "reserve",
                "reserve_position": reserve_map[jid],
                "reason": "прошла проверку, но осталась ниже границы запрошенного топа",
                "evidence": {"evaluation_key": item["evaluation_key"]},
            })
        elif disp.get("eligible"):
            item.update({
                "disposition": "reserve",
                "reason": "не попала в запрошенный топ после ранжирования",
                "evidence": {"evaluation_key": item["evaluation_key"]},
            })
        else:
            item.update({
                "disposition": disp.get("disposition") or "excluded",
                "reasons": disp.get("reasons") or [],
                "reason": "; ".join(str(r.get("reason")) for r in (disp.get("reasons") or []))[:600],
                "evidence": [r.get("evidence") for r in (disp.get("reasons") or [])],
            })
        registry.append(item)

    # Every initial-top item excluded or merged must carry a concrete basis.
    exclusions_from_initial_top: list[dict[str, Any]] = []
    for jid in initial_top_ids:
        if jid in top_map:
            continue
        reg = next((r for r in registry if r["job_id"] == jid), None)
        if reg is None:
            exclusions_from_initial_top.append({
                "job_id": jid,
                "initial_position": initial_position.get(jid),
                "disposition": "excluded",
                "reason": "позиция отсутствует в финальном пуле (не найдена в базе)",
                "evidence": {},
            })
            continue
        if reg.get("disposition") == "merged":
            exclusions_from_initial_top.append({
                "job_id": jid,
                "initial_position": initial_position.get(jid),
                "disposition": "merged",
                "merged_into": reg.get("merged_into"),
                "published_rank": top_map.get(reg.get("merged_into")),
                "reserve_position": reserve_map.get(reg.get("merged_into")),
                "reason": reg.get("reason"),
                "evidence": reg.get("evidence"),
            })
        elif reg.get("disposition") == "reserve":
            exclusions_from_initial_top.append({
                "job_id": jid,
                "initial_position": initial_position.get(jid),
                "disposition": "reserve",
                "reserve_position": reg.get("reserve_position"),
                "reason": reg.get("reason"),
                "evidence": reg.get("evidence"),
            })
        else:
            exclusions_from_initial_top.append({
                "job_id": jid,
                "initial_position": initial_position.get(jid),
                "disposition": reg.get("disposition"),
                "reason": reg.get("reason") or "исключена финальной проверкой",
                "evidence": reg.get("evidence") or {},
                "reasons": reg.get("reasons") or [],
            })

    # Boundary review: close reserves, classification contradictions, prior
    # strong findings and high-scoring candidates not yet semantically verified.
    boundary_review: list[dict[str, Any]] = []
    last_top_score = None
    if top_entries:
        last_top_score = top_entries[-1].get("owner_rank_score")
    seen_boundary: set[str] = set()
    for row in reserve_rows[:10]:
        jid = row["job_id"]
        if jid in seen_boundary:
            continue
        seen_boundary.add(jid)
        cand = chosen[jid]
        entry = reserve_cache.get(jid) or {}
        score = entry.get("owner_rank_score")
        gap = None
        if isinstance(last_top_score, (int, float)) and isinstance(score, (int, float)):
            gap = round(float(last_top_score) - float(score), 2)
        q = _question_text(cand["card"], cand["history"])
        can_overtake = bool(gap is not None and gap <= 5.0) or bool(entry.get("provisional"))
        boundary_review.append({
            "job_id": jid,
            "title": cand["job"].get("title"),
            "company": cand["job"].get("company"),
            "position": row["reserve_position"],
            "owner_rank_score": score,
            "gap_to_top": gap,
            "can_overtake_last_slot_if_clarified": can_overtake,
            "missing_fact_or_question": q,
            "classification_contradiction": bool(cand["card"].get("classification_contradiction")),
            "action": "рассмотреть при уточнении факта/переоценке; автоматически не поднимать",
        })
    for jid, cand in chosen.items():
        if jid in seen_boundary or jid in top_map:
            continue
        card = cand["card"]
        disp = dispositions.get(jid) or {}
        reasons_kinds = {r.get("kind") for r in disp.get("reasons") or []}
        if card.get("classification_contradiction"):
            seen_boundary.add(jid)
            boundary_review.append({
                "job_id": jid,
                "title": cand["job"].get("title"),
                "company": cand["job"].get("company"),
                "position": None,
                "owner_rank_score": selection_mod.owner_rank_score(card),
                "gap_to_top": None,
                "can_overtake_last_slot_if_clarified": None,
                "missing_fact_or_question": _question_text(card, cand["history"]),
                "classification_contradiction": True,
                "disposition": disp.get("disposition"),
                "reason": "; ".join(str(r.get("reason")) for r in disp.get("reasons") or [])[:400],
                "action": "перепроверить противоречие классификации по полному описанию",
            })
        elif "semantic_required" in reasons_kinds:
            seen_boundary.add(jid)
            boundary_review.append({
                "job_id": jid,
                "title": cand["job"].get("title"),
                "company": cand["job"].get("company"),
                "position": None,
                "owner_rank_score": selection_mod.owner_rank_score(card),
                "gap_to_top": None,
                "can_overtake_last_slot_if_clarified": False,
                "missing_fact_or_question": "нет смысловой Evidence Matrix; предварительная оценка не допускает в финал",
                "classification_contradiction": False,
                "action": "выполните evaluate_jobs с assessments для полного описания, затем prepare снова",
            })
    for b in branches:
        sel = b.get("selection") or {}
        for dec in (sel.get("decisions") or []):
            if not isinstance(dec, dict):
                continue
            flags = set(dec.get("flags") or [])
            if not (flags & {"previous_strong_find", "classification_contradiction"}):
                continue
            jid = str(dec.get("job_id") or "")
            if not jid or jid in seen_boundary or jid in top_map:
                continue
            if jid not in chosen:
                seen_boundary.add(jid)
                boundary_review.append({
                    "job_id": jid,
                    "title": dec.get("title"),
                    "company": dec.get("company"),
                    "position": None,
                    "owner_rank_score": None,
                    "gap_to_top": None,
                    "can_overtake_last_slot_if_clarified": True,
                    "missing_fact_or_question": "ранее отмечена как сильная находка/противоречие классификации; нет текущей семантической оценки",
                    "classification_contradiction": "classification_contradiction" in flags,
                    "previous_strong_find": "previous_strong_find" in flags,
                    "search_id": b.get("search_id"),
                    "action": "прочитать полное описание и выполнить evaluate_jobs(assessments=...), затем prepare снова",
                })
    # Keep previous strong finds and overtaking boundary candidates visible
    # even when many preliminary cards have no semantic matrix yet.
    boundary_review.sort(key=lambda x: (
        0 if x.get("previous_strong_find") else 1,
        0 if x.get("can_overtake_last_slot_if_clarified") else 1,
        0 if x.get("position") is not None else 1,
    ))
    boundary_review = boundary_review[:24]

    # Missing enrichment status for the prepared top.
    missing_fields_by_job: dict[str, list[str]] = {}
    quality_issues_by_job: dict[str, list[dict[str, Any]]] = {}
    for jid, js in jobs_map.items():
        refresh_job_state(js)
        if js.get("missing_fields"):
            missing_fields_by_job[jid] = list(js["missing_fields"])
        if js.get("quality_issues"):
            quality_issues_by_job[jid] = list(js["quality_issues"])

    empty_reason = None
    if not top_entries:
        reason_counts: dict[str, int] = {}
        for jid, disp in dispositions.items():
            for r in disp.get("reasons") or []:
                reason_counts[str(r.get("kind"))] = reason_counts.get(str(r.get("kind")), 0) + 1
        if chosen:
            bits = []
            if reason_counts.get("already_applied"):
                bits.append(f"подтверждённые активные заявки — {reason_counts['already_applied']}")
            if reason_counts.get("vacancy_closed"):
                bits.append(f"закрытые вакансии — {reason_counts['vacancy_closed']}")
            if reason_counts.get("blocklist"):
                bits.append(f"блок-лист — {reason_counts['blocklist']}")
            if reason_counts.get("mandatory_failure") or reason_counts.get("hard_block"):
                bits.append("обязательные условия/подтверждённые препятствия")
            if reason_counts.get("semantic_required") or reason_counts.get("insufficient_evidence"):
                bits.append("недостаточно доказательств/нет смысловой проверки")
            if reason_counts.get("below_view_floor") or reason_counts.get("not_view_eligible"):
                bits.append(f"ниже порога соответствия/просмотра — {reason_counts.get('below_view_floor', 0) + reason_counts.get('not_view_eligible', 0)}")
            empty_reason = (
                "После финальной проверки не осталось подходящих вакансий для списка"
                + (": " + "; ".join(bits) if bits else ".")
            )
        else:
            empty_reason = "По сохранённым результатам поисковых заданий не найдено оценённых вакансий для подборки."
        coverage_note = ((coverage_note + " ") if coverage_note else "") + empty_reason
        coverage_note = coverage_note[:6000]

    status = "needs_enrichment" if missing_fields_by_job or quality_issues_by_job else "ready"
    draft: dict[str, Any] = {
        "schema": "job_report_draft-v1",
        "draft_id": draft_id,
        "external_report_id": external_report_id,
        "created_at": created_at,
        "updated_at": now_iso(),
        "context_key": context_key,
        "status": status,
        "search_ids": all_search_ids,
        "top_n": top_n_int,
        "is_demo": is_demo_flag,
        "allow_agencies": bool(allow_agencies),
        "metadata": {
            "title": resolved_title,
            "area": resolved_area,
            "searched_at": searched_at,
            "coverage": coverage,
            "coverage_note_ru": coverage_note,
            "is_demo": is_demo_flag,
            "empty_reason_ru": empty_reason,
        },
        "constraints": {
            "shared": shared_effective,
            "meta": shared_meta,
            "hash": shared_hash,
            "branches": [
                {"search_id": b.get("search_id"), "constraints": b.get("constraints"),
                 "constraints_hash": b.get("constraints_hash")}
                for b in branches
            ],
        },
        "searches": [
            {
                "search_id": b.get("search_id"),
                "query": b.get("query"),
                "cv_id": b.get("cv_id"),
                "cv_filename": b.get("cv_filename"),
                "role_domain": b.get("role_domain"),
                "full_search_status": b.get("full_search_status"),
                "coverage_status": b.get("coverage_status"),
                "stored_jobs": b.get("stored_jobs"),
                "search_evaluated_current": b.get("search_evaluated_current"),
                "queue_remaining": b.get("queue_remaining"),
                "raw_findings_pending": b.get("raw_findings_pending"),
                "raw_findings_unresolved": b.get("raw_findings_unresolved"),
                "unavailable_pages": b.get("unavailable_pages") or [],
                "coverage_breakdown": b.get("coverage_breakdown") or {},
                "re_evaluated_job_ids": b.get("re_evaluated_job_ids") or [],
            }
            for b in branches
        ],
        "coverage": {
            "coverage": coverage,
            "coverage_note_ru": coverage_note,
            "branches": [
                {
                    "search_id": b.get("search_id"),
                    "full_search_status": b.get("full_search_status"),
                    "coverage_status": b.get("coverage_status"),
                    "coverage_breakdown": b.get("coverage_breakdown") or {},
                    "unavailable_pages": b.get("unavailable_pages") or [],
                    "all_findings_accounted": b.get("all_findings_accounted"),
                }
                for b in branches
            ],
        },
        "order": [jid for jid, _ in sorted(top_map.items(), key=lambda kv: kv[1])],
        "jobs": jobs_map,
        "reserve": reserve_rows,
        "registry": registry,
        "initial_top_ids": initial_top_ids,
        "exclusions_from_initial_top": exclusions_from_initial_top,
        "boundary_review": boundary_review,
        "missing_fields_by_job": missing_fields_by_job,
        "quality_issues_by_job": quality_issues_by_job,
        "publication": None,
        "stats": {
            "evaluated_candidates": len(chosen),
            "eligible_before_top_limit": len(eligible_cards),
            "published_candidates": len(top_map),
            "reserve_candidates": len(reserve_rows),
            "initial_top_size": len(initial_top_ids),
            "reused_draft": reuse,
        },
    }
    await save_draft(conn, draft)
    await conn.commit()

    jobs_brief = []
    for jid in draft["order"]:
        js = jobs_map[jid]
        fields = js.get("fields") or {}
        sal = fields.get("salary") or {}
        jobs_brief.append({
            "rank": js["rank"],
            "job_id": jid,
            "title": fields.get("title"),
            "company": fields.get("company"),
            "advertiser_type": fields.get("advertiser_type"),
            "locations": fields.get("locations") or [],
            "work_mode": fields.get("work_mode"),
            "office_days_per_week": fields.get("office_days_per_week"),
            "salary": fields.get("salary"),
            "candidate_match": fields.get("candidate_match"),
            "opportunity_value": fields.get("opportunity_value"),
            "source_url": fields.get("source_url"),
            "missing_fields": js.get("missing_fields") or [],
            "must_confirm": bool(js.get("must_confirm")),
            "possible_repeat": bool((js.get("history") or {}).get("possible_matches")),
            "history_warning_ru": (
                "Возможный повтор: похожая заявка уже есть в истории, но она не подтверждена; "
                "перед решением сверьте её с работодателем."
                if (js.get("history") or {}).get("possible_matches") else None
            ),
        })

    next_action = (
        "Вызовите publish_job_report(action='get', draft_id=..., job_ids=[...], include_descriptions=true) "
        "для полных описаний и матрицы, затем update с summary_ru/why_ru/check_ru/requirements "
        "(частями по job_id), после чего publish."
        if status == "needs_enrichment"
        else "Вызовите publish_job_report(action='publish', draft_id=...) — подборка готова к отправке."
    )
    if not draft["order"]:
        next_action = "Проверьте причину пустой подборки; publish отправит честный пустой отчёт с пояснением охвата."
    return {
        "ok": True,
        "action": "prepare",
        "status": status,
        "already_published": False,
        "draft_id": draft_id,
        "top_n": top_n_int,
        "count": len(draft["order"]),
        "order": draft["order"],
        "title": resolved_title,
        "area": resolved_area,
        "searched_at": searched_at,
        "coverage": coverage,
        "coverage_note_ru": coverage_note,
        "is_demo": is_demo_flag,
        "searches": draft["searches"],
        "jobs": jobs_brief,
        "missing_fields_by_job": missing_fields_by_job,
        "quality_issues_by_job": quality_issues_by_job,
        "boundary_review": boundary_review,
        "exclusions_from_initial_top": exclusions_from_initial_top,
        "stats": draft["stats"],
        "next_action": next_action,
    }


# ---------------------------------------------------------------------------
# Draft enrichment (update)
# ---------------------------------------------------------------------------

_CLARIFY_FIELDS = {
    "title", "title_is_working", "company", "agency_name", "advertiser_type",
    "sector", "locations", "work_mode", "office_days_per_week",
    "schedule_note_ru", "salary", "source_url",
}


def _normalize_updates(updates: Any) -> list[dict[str, Any]]:
    if isinstance(updates, dict):
        out = []
        for jid, item in updates.items():
            if isinstance(item, dict):
                out.append({**item, "job_id": str(item.get("job_id") or jid)})
        return out
    if isinstance(updates, list):
        return [dict(x) for x in updates if isinstance(x, dict)]
    return []


async def update_draft(
    conn, settings, *,
    draft_id: str,
    updates: Any,
) -> dict[str, Any]:
    draft = await load_draft(conn, draft_id)
    if draft is None:
        raise ReportError("unknown_draft_id", f"Черновик {draft_id} не найден.",
                          next_action="вызовите prepare снова или проверьте draft_id")
    if draft.get("status") == "published":
        raise ReportError(
            "draft_already_published",
            "Опубликованный отчёт неизменяем; для новой редакции создайте новый черновик (prepare new_revision=true).",
            next_action="prepare(new_revision=true) создаст новый external_report_id и новый URL",
        )
    items = _normalize_updates(updates)
    if not items:
        raise ReportError("updates_required", "Передайте updates: список изменений карточек по job_id.")
    jobs_map = draft.get("jobs") or {}
    errors: list[dict[str, Any]] = []
    updated_ids: list[str] = []
    for idx, upd in enumerate(items):
        jid = str(upd.get("job_id") or "")
        base_path = f"updates[{idx}]"
        if not jid:
            errors.append({"path": base_path + ".job_id", "reason": "Не указан job_id."})
            continue
        if jid not in jobs_map:
            reserve_ids = [r.get("job_id") for r in draft.get("reserve") or []]
            errors.append({
                "path": base_path + ".job_id",
                "reason": f"job_id {jid} не входит в финальный топ черновика.",
                "available_job_ids": list(draft.get("order") or []),
                "reserve_job_ids": reserve_ids[:20],
            })
            continue
        job_state = jobs_map[jid]
        job_errors: list[dict[str, Any]] = []
        staged = copy.deepcopy(job_state.get("enrichment") or {})
        staged_clarifications = list(job_state.get("clarifications") or [])
        for key, value in upd.items():
            if key == "job_id":
                continue
            path = f"{base_path}.{key}"
            if key in FORBIDDEN_UPDATE_KEYS:
                job_errors.append({
                    "path": path,
                    "reason": "Это поле вычисляется MCP и не может быть изменено моделью (факты, оценка, ранг, ID, адрес/авторизация).",
                })
                continue
            if key not in ENRICHMENT_KEYS:
                job_errors.append({
                    "path": path,
                    "reason": "Неизвестное поле карточки. Разрешённые поля: " + ", ".join(sorted(ENRICHMENT_KEYS)),
                })
                continue
            if key == "clarifications":
                if not isinstance(value, list):
                    job_errors.append({"path": path, "reason": "Ожидается массив подтверждённых уточнений."})
                    continue
                for ci, cl in enumerate(value):
                    cpath = f"{path}[{ci}]"
                    if not isinstance(cl, dict):
                        job_errors.append({"path": cpath, "reason": "Ожидается объект уточнения."})
                        continue
                    cfield = str(cl.get("field") or "")
                    cref = str(cl.get("source_ref") or "").strip()
                    cvalue = cl.get("value")
                    if cfield not in _CLARIFY_FIELDS:
                        job_errors.append({"path": cpath + ".field", "reason": "Поле не допускает подтверждённого уточнения."})
                        continue
                    if not cref or len(cref) > 1000:
                        job_errors.append({"path": cpath + ".source_ref", "reason": "Нужна локальная ссылка/ссылка на первоисточник."})
                        continue
                    for err in _validate_field_value(cfield, cvalue, job_state):
                        job_errors.append({"path": cpath + ".value", "reason": err})
                    if not job_errors:
                        staged[cfield] = copy.deepcopy(cvalue)
                        staged_clarifications.append({
                            "field": cfield, "value": copy.deepcopy(cvalue),
                            "source_ref": cref, "recorded_at": now_iso(),
                        })
                continue
            if key == "requirements":
                payload_sim = {
                    "rows": [r for r in (job_state.get("source") or {}).get("requirements_reference") or [] if r.get("matrix_kind") == "requirement"],
                    "conditions": [r for r in (job_state.get("source") or {}).get("requirements_reference") or [] if r.get("matrix_kind") == "condition"],
                    "desc_info": (job_state.get("source") or {}).get("desc_info") or {},
                }
                normalized, req_issues = validate_requirements(
                    value,
                    description=str((job_state.get("source") or {}).get("description") or ""),
                    payload=payload_sim,
                    card={"match": {"description_completeness": payload_sim["desc_info"]}},
                )
                for it in req_issues:
                    job_errors.append({"path": path + str(it.get("path") or "").replace("requirements", "", 1), "reason": it.get("reason")})
                if not req_issues and normalized is not None:
                    staged["requirements"] = normalized
                continue
            for err in _validate_field_value(key, value, job_state):
                job_errors.append({"path": path, "reason": err})
            if key in ("summary_ru", "why_ru", "check_ru"):
                if value is not None and not isinstance(value, str):
                    job_errors.append({"path": path, "reason": f"{key}: ожидается строка или null."})
                elif isinstance(value, str) and not value.strip():
                    job_errors.append({"path": path, "reason": f"{key}: строка не может быть пустой (передайте null, чтобы очистить)."})
            if job_errors:
                continue
            staged[key] = copy.deepcopy(value)
        # check_ru prefix rule uses job must_confirm state
        if "check_ru" in staged and isinstance(staged["check_ru"], str):
            if job_state.get("must_confirm") or _must_confirm(job_state):
                if not staged["check_ru"].strip().lower().startswith("сначала уточнить"):
                    job_errors.append({
                        "path": base_path + ".check_ru",
                        "reason": "При обязательных неизвестных/риске повтора check_ru должен начинаться со слов «Сначала уточнить».",
                    })
        if job_errors:
            errors.extend(job_errors)
            continue
        # Reject any accidental extra keys in the stored enrichment.
        staged_clean = {k: v for k, v in staged.items() if k in ENRICHMENT_KEYS and k != "job_id"}
        job_state["enrichment"] = staged_clean
        job_state["clarifications"] = staged_clarifications
        refresh_job_state(job_state)
        updated_ids.append(jid)
    if updated_ids:
        draft["status"] = (
            "needs_enrichment"
            if any(js.get("missing_fields") or js.get("quality_issues") for js in jobs_map.values())
            else "ready"
        )
        draft["missing_fields_by_job"] = {
            jid: list(js.get("missing_fields") or [])
            for jid, js in jobs_map.items() if js.get("missing_fields")
        }
        draft["quality_issues_by_job"] = {
            jid: list(js.get("quality_issues") or [])
            for jid, js in jobs_map.items() if js.get("quality_issues")
        }
        await save_draft(conn, draft)
        await conn.commit()
    remaining = {
        jid: list(js.get("missing_fields") or [])
        for jid, js in jobs_map.items() if js.get("missing_fields")
    }
    remaining_issues = {
        jid: list(js.get("quality_issues") or [])
        for jid, js in jobs_map.items() if js.get("quality_issues")
    }
    return {
        "ok": True,
        "action": "update",
        "draft_id": draft["draft_id"],
        "updated_job_ids": updated_ids,
        "errors": errors,
        "error_count": len(errors),
        "status": draft.get("status"),
        "missing_fields_by_job": remaining,
        "quality_issues_by_job": remaining_issues,
        "next_action": (
            "Исправьте поля с ошибками/заполните оставшиеся missing_fields и вызовите update повторно."
            if errors or remaining or remaining_issues
            else "Все карточки заполнены; вызовите publish_job_report(action='publish', draft_id=...)."
        ),
    }


# ---------------------------------------------------------------------------
# Report payload construction
# ---------------------------------------------------------------------------

def _canonical_requirements_object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {"coverage": "unknown", "required": [], "preferred": [], "unspecified": []}
    return {
        "coverage": value.get("coverage") if value.get("coverage") in COVERAGE_VALUES else "unknown",
        "required": [str(x) for x in (value.get("required") or []) if str(x).strip()],
        "preferred": [str(x) for x in (value.get("preferred") or []) if str(x).strip()],
        "unspecified": [str(x) for x in (value.get("unspecified") or []) if str(x).strip()],
    }


def build_report_payload(draft: dict[str, Any]) -> dict[str, Any]:
    """Build the exact schema v1.0 report object from the persisted draft."""
    meta = draft.get("metadata") or {}
    jobs_out: list[dict[str, Any]] = []
    jobs_map = draft.get("jobs") or {}
    for rank, jid in enumerate(draft.get("order") or [], 1):
        js = jobs_map.get(jid)
        if not isinstance(js, dict):
            raise ReportError(
                "draft_integrity_error",
                f"В порядке черновика указан отсутствующий job_id {jid}; публикация остановлена.",
                next_action="вызовите prepare снова, чтобы пересобрать черновик",
                draft_id=draft.get("draft_id"), missing_job_id=jid,
            )
        fields = js.get("fields") or _apply_enrichment(js.get("base") or {}, js.get("enrichment") or {})
        requirements = _canonical_requirements_object(fields.get("requirements"))
        job_obj: dict[str, Any] = {
            "job_id": jid,
            "rank": rank,
            "title": fields.get("title"),
            "company": fields.get("company"),
            "advertiser_type": fields.get("advertiser_type") or "unknown",
            "sector": fields.get("sector") or "unknown",
            "agency_name": fields.get("agency_name"),
            "locations": list(fields.get("locations") or []),
            "work_mode": fields.get("work_mode") or "unknown",
            "office_days_per_week": fields.get("office_days_per_week"),
            "schedule_note_ru": fields.get("schedule_note_ru"),
            "salary": fields.get("salary"),
            "candidate_match": fields.get("candidate_match"),
            "opportunity_value": fields.get("opportunity_value"),
            "summary_ru": fields.get("summary_ru"),
            "why_ru": fields.get("why_ru"),
            "check_ru": fields.get("check_ru"),
            "requirements": requirements,
            "source_url": fields.get("source_url"),
        }
        if fields.get("title_is_working"):
            job_obj["title_is_working"] = True
        jobs_out.append(job_obj)
    return {
        "schema_version": SCHEMA_VERSION,
        "external_report_id": draft["external_report_id"],
        "title": meta.get("title"),
        "searched_at": meta.get("searched_at"),
        "area": meta.get("area"),
        "coverage": meta.get("coverage") or "unknown",
        "coverage_note_ru": meta.get("coverage_note_ru"),
        "is_demo": bool(meta.get("is_demo") or draft.get("is_demo")),
        "jobs": jobs_out,
    }


def _privacy_guard(report: dict[str, Any], settings) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    applicant = getattr(settings, "applicant", None) or {}
    blob = json.dumps(report, ensure_ascii=False).lower()
    for key, label in (("email", "email"), ("phone", "phone"), ("home_postcode", "postcode"),
                       ("address_line1", "address")):
        val = str(applicant.get(key) or "").strip()
        if len(val) >= 5 and val.lower() in blob:
            issues.append({"path": "$", "reason": f"В теле отчёта обнаружены личные данные кандидата ({label}); публикация остановлена."})
    return issues


def validate_draft_for_publish(draft: dict[str, Any], settings) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Strict pre-publication validation of membership, ranks, freshness fields and text."""
    issues: list[dict[str, Any]] = []
    jobs_map = draft.get("jobs") or {}
    order = list(draft.get("order") or [])
    if len(order) != len(set(order)):
        issues.append({"path": "order", "reason": "В порядке черновика есть повторяющиеся job_id."})
    for jid in order:
        if jid not in jobs_map:
            issues.append({"path": "order", "reason": f"job_id {jid} отсутствует в карточках черновика."})
    if len(jobs_map) != len(order):
        extra = sorted(set(jobs_map) - set(order))
        if extra:
            issues.append({"path": "jobs", "reason": "В черновике есть карточки вне итогового порядка: " + ", ".join(extra[:5])})
    if len(order) > MAX_JOBS:
        issues.append({"path": "jobs", "reason": f"Число вакансий {len(order)} превышает лимит {MAX_JOBS}."})
    if not isinstance(draft.get("external_report_id"), str) or not draft["external_report_id"].strip():
        issues.append({"path": "external_report_id", "reason": "Не задан внешний идемпотентный ID черновика."})
    for jid in order:
        js = jobs_map.get(jid)
        if not isinstance(js, dict):
            continue
        refresh_job_state(js)
        source = js.get("source") or {}
        if not (js.get("provenance") or {}).get("evaluation_key"):
            issues.append({"path": f"{jid}.evaluation_key", "reason": "У карточки отсутствует привязка к сохранённой оценке."})
        if not source.get("semantic_used"):
            issues.append({"path": f"{jid}.semantic", "reason": "Финалист не имеет смысловой Evidence Matrix."})
        for mf in js.get("missing_fields") or []:
            issues.append({"path": f"{jid}.{mf}", "reason": f"Не заполнено обязательное содержательное поле: {mf}"})
        for qi in js.get("quality_issues") or []:
            issues.append({"path": f"{jid}.{qi.get('path')}", "reason": qi.get("reason")})
    if issues:
        return {}, issues
    report = build_report_payload(draft)
    issues.extend(validate_report_local(report))
    issues.extend(_privacy_guard(report, settings))
    return report, issues


# ---------------------------------------------------------------------------
# Get / status / explanation
# ---------------------------------------------------------------------------

def _requirements_draft_from_ref(ref: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in ref or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("requirement_type") or "") in _DUTY_ONLY_TYPES:
            continue
        norm = re.sub(r"\s+", " ", str(row.get("normalized") or row.get("original_text") or "").lower()).strip()
        if not norm or norm in seen:
            continue
        seen.add(norm)
        enriched = dict(row)
        enriched["suggested_bucket"] = _hint_requirement_category(row)
        out.append(enriched)
    return out


async def get_report_view(
    conn, settings,
    *,
    draft_id: str | None = None,
    report_id: str | None = None,
    search_ids: list[str] | None = None,
    job_ids: list[str] | None = None,
    rank: int | None = None,
    include_descriptions: bool = False,
    include_matrix: bool = True,
    include_registry: bool = False,
    offset: int = 0,
    limit: int = 2,
) -> dict[str, Any]:
    if not draft_id and report_id:
        pub = await load_publication(conn, report_id=report_id)
        if pub:
            draft_id = pub.get("draft_id")
    if not draft_id and search_ids:
        pub = await load_publication(conn, search_ids=search_ids)
        if pub:
            draft_id = pub.get("draft_id")
        else:
            draft = await find_latest_draft(conn, search_ids)
            if draft:
                draft_id = draft.get("draft_id")
    if not draft_id:
        raise ReportError("draft_id_required", "Укажите draft_id (или report_id / search_ids завершённой подборки).")
    draft = await load_draft(conn, draft_id)
    if draft is None:
        raise ReportError("unknown_draft_id", f"Черновик {draft_id} не найден.",
                          next_action="запросите prepare снова; для чужого/старого отчёта локальная связь отсутствует")
    pub = await load_publication(conn, draft_id=draft["draft_id"])
    published_card_map: dict[str, dict[str, Any]] = {}
    if pub and pub.get("status") == "published":
        req_snap = await load_request_snapshot(conn, draft["draft_id"])
        if req_snap:
            try:
                body = json.loads(req_snap.get("body_json") or "{}")
                for job in body.get("jobs") or []:
                    if isinstance(job, dict) and job.get("job_id"):
                        published_card_map[str(job["job_id"])] = job
            except (TypeError, ValueError):
                pass
    order = list(draft.get("order") or [])
    jobs_map = draft.get("jobs") or {}
    summary: dict[str, Any] = {
        "ok": True,
        "action": "status",
        "draft_id": draft["draft_id"],
        "status": draft.get("status"),
        "external_report_id": draft.get("external_report_id"),
        "title": (draft.get("metadata") or {}).get("title"),
        "area": (draft.get("metadata") or {}).get("area"),
        "searched_at": (draft.get("metadata") or {}).get("searched_at"),
        "coverage": (draft.get("metadata") or {}).get("coverage"),
        "coverage_note_ru": (draft.get("metadata") or {}).get("coverage_note_ru"),
        "is_demo": bool(draft.get("is_demo")),
        "count": len(order),
        "order": order,
        "missing_fields_by_job": {
            jid: list(js.get("missing_fields") or [])
            for jid, js in jobs_map.items() if js.get("missing_fields")
        },
        "quality_issues_by_job": {
            jid: list(js.get("quality_issues") or [])
            for jid, js in jobs_map.items() if js.get("quality_issues")
        },
        "reserve_count": len(draft.get("reserve") or []),
        "boundary_review": draft.get("boundary_review") or [],
        "exclusions_from_initial_top": draft.get("exclusions_from_initial_top") or [],
        "publication": None,
    }
    if pub:
        summary["publication"] = {
            k: pub.get(k) for k in (
                "draft_id", "external_report_id", "report_id", "url", "job_count",
                "created_at", "published_at", "status", "request_sha256", "error",
            )
        }
        summary["published_url"] = pub.get("url")
    if include_registry:
        summary["registry"] = draft.get("registry") or []
    if job_ids is None and rank is None and not include_descriptions and not include_matrix:
        return summary

    targets: list[str] = []
    if rank is not None:
        try:
            r = int(rank)
        except (TypeError, ValueError):
            r = 0
        if 1 <= r <= len(order):
            targets = [order[r - 1]]
        else:
            raise ReportError("rank_not_found", f"В этом отчёте нет позиции №{rank} (всего {len(order)}).")
    elif job_ids:
        for jid in job_ids:
            jid = str(jid)
            if jid not in jobs_map:
                raise ReportError(
                    "unknown_job_id", f"job_id {jid} не входит в этот черновик/отчёт.",
                    details=[{"path": "job_ids", "reason": "Неизвестный job_id", "value": jid}],
                    available_job_ids=order,
                )
            if jid not in targets:
                targets.append(jid)
    else:
        start = max(0, int(offset or 0))
        take = max(1, min(20, int(limit or 2)))
        targets = order[start:start + take]
        offset = start

    out_jobs: list[dict[str, Any]] = []
    max_bytes = 30000
    used_ids: list[str] = []
    for jid in targets:
        js = jobs_map[jid]
        refresh_job_state(js)
        source = js.get("source") or {}
        fields = js.get("fields") or {}
        detail: dict[str, Any] = {
            "job_id": jid,
            "rank": js.get("rank"),
            "title": fields.get("title"),
            "base": js.get("base") or {},
            "fields": fields,
            "enrichment": js.get("enrichment") or {},
            "missing_fields": js.get("missing_fields") or [],
            "quality_issues": js.get("quality_issues") or [],
            "must_confirm": bool(js.get("must_confirm")),
            "clarifications": js.get("clarifications") or [],
            "provenance": js.get("provenance") or {},
            "history": js.get("history") or {},
            "possible_repeat": bool((js.get("history") or {}).get("possible_matches")),
            "history_warning_ru": (
                "Возможный повтор: похожая заявка уже есть в истории, но она не подтверждена; "
                "перед решением сверьте её с работодателем."
                if (js.get("history") or {}).get("possible_matches") else None
            ),
            "description_chars": source.get("description_length") or len(source.get("description") or ""),
            "matrix_total": source.get("matrix_total"),
            "requirements_rows_total": source.get("requirements_rows_total"),
            "conditions_rows_total": source.get("conditions_rows_total"),
        }
        if include_descriptions:
            detail["description"] = source.get("description") or ""
        if include_matrix:
            detail["requirements_reference"] = _requirements_draft_from_ref(
                source.get("requirements_reference") or []
            )
        if jid in published_card_map:
            detail["published_card"] = published_card_map[jid]
        trial = out_jobs + [detail]
        approx = len(json.dumps({
            **summary, "action": "get_jobs", "jobs": trial,
        }, ensure_ascii=False).encode("utf-8"))
        if out_jobs and approx > max_bytes:
            break
        out_jobs.append(detail)
        used_ids.append(jid)

    next_offset = None
    if not job_ids and rank is None:
        next_idx = offset + len(used_ids)
        if next_idx < len(order):
            next_offset = next_idx
    remaining = [jid for jid in targets if jid not in used_ids]
    response = {
        **summary,
        "action": "get_jobs",
        "returned": len(out_jobs),
        "offset": offset,
        "has_more": bool(next_offset is not None or remaining),
        "next_offset": next_offset,
        "remaining_job_ids": remaining,
        "jobs": out_jobs,
        "next_action": (
            "Передайте summary_ru/why_ru/check_ru/requirements через action='update' по job_id; "
            "используйте description и requirements_reference для полного разбора требований."
            if draft.get("status") != "published"
            else "Отчёт опубликован; объяснения берите из published_card этого снимка."
        ),
    }
    return response


# ---------------------------------------------------------------------------
# Publish (single POST, exact snapshot, idempotent retries)
# ---------------------------------------------------------------------------

async def _draft_stale_jobs(conn, settings, draft: dict[str, Any]) -> list[dict[str, Any]]:
    cv_contexts = await _active_cv_contexts(conn, settings)
    stale: list[dict[str, Any]] = []
    for jid in draft.get("order") or []:
        js = (draft.get("jobs") or {}).get(jid) or {}
        prov = js.get("provenance") or {}
        ev_key = prov.get("evaluation_key")
        cv_id = str(prov.get("cv_id") or "")
        cv_ctx = cv_contexts.get(cv_id)
        job = await db.get_job(conn, jid)
        reason = None
        if job is None:
            reason = "вакансия отсутствует в локальной базе"
        elif cv_ctx is None:
            reason = "закреплённый CV больше не активен/не найден"
        elif not ev_key:
            reason = "у карточки нет evaluation_key"
        else:
            desc_shas = _desc_sha_pair(str(job.get("description") or ""))
            cur = await conn.execute(
                "SELECT desc_sha256, cv_sha256, profile_version, engine_version, payload "
                "FROM match_evaluations WHERE evaluation_key=?", (ev_key,),
            )
            er = await cur.fetchone()
            if er is None:
                reason = "сохранённая оценка не найдена в match_evaluations"
            elif er["desc_sha256"] not in desc_shas:
                reason = "описание вакансии изменилось после оценки"
            elif er["cv_sha256"] != cv_ctx.get("cv_sha256"):
                reason = "CV изменился после оценки"
            elif str(er["profile_version"] or "") != cv_ctx.get("profile_version"):
                reason = "профиль кандидата изменился после оценки"
            elif er["engine_version"] != ENGINE_VERSION:
                reason = "движок оценки изменился"
            else:
                try:
                    ep = json.loads(er["payload"] or "{}")
                except (TypeError, ValueError):
                    ep = {}
                if not isinstance(ep, dict):
                    reason = "payload оценки повреждён"
                elif not (ep.get("rows") or ep.get("conditions")):
                    mstatus = (ep.get("scoring") or {}).get("match_status")
                    if mstatus != "insufficient_evidence":
                        reason = "в сохранённой оценке отсутствует матрица требований"
        if reason:
            stale.append({"job_id": jid, "reason": reason})
    return stale


def _order_hash(order: list[str]) -> str:
    return hashlib.sha256(json.dumps(order, ensure_ascii=False).encode("utf-8")).hexdigest()


def _publish_success_response(
    pub: dict[str, Any], draft: dict[str, Any] | None, *, reused: bool,
) -> dict[str, Any]:
    meta = (draft or {}).get("metadata") or {}
    coverage = meta.get("coverage") or "unknown"
    note = meta.get("coverage_note_ru")
    n = int(pub.get("job_count") or 0)
    word = _vacancy_word(n)
    lines = [
        f"Нашёл {n} {word} для просмотра. Заявки не отправлял.",
        f"[Открыть подборку из {n} {_vacancy_word_gen(n)}]({pub.get('url')})",
    ]
    if coverage != "complete" and note:
        lines.append(str(note)[:200])
    return {
        "ok": True,
        "action": "publish",
        "published": True,
        "status": "published",
        "already_published": bool(reused),
        "reused": bool(reused),
        "draft_id": pub.get("draft_id"),
        "external_report_id": pub.get("external_report_id"),
        "report_id": pub.get("report_id"),
        "url": pub.get("url"),
        "job_count": n,
        "created_at": pub.get("created_at"),
        "published_at": pub.get("published_at"),
        "coverage": coverage,
        "coverage_note_ru": note,
        "title": meta.get("title"),
        "suggested_answer": "\n".join(lines),
        "next_action": (
            "Отдайте Andrew короткий ответ с этой единственной подтверждённой ссылкой; "
            "не дублируйте карточки в чате без просьбы; заявки не отправляйте."
        ),
    }


def _vacancy_word(n: int) -> str:
    mod10, mod100 = n % 10, n % 100
    if mod10 == 1 and mod100 != 11:
        return "вариант"
    if 2 <= mod10 <= 4 and not 12 <= mod100 <= 14:
        return "варианта"
    return "вариантов"


def _vacancy_word_gen(n: int) -> str:
    mod10, mod100 = n % 10, n % 100
    if mod10 == 1 and mod100 != 11:
        return "варианта"
    if 2 <= mod10 <= 4 and not 12 <= mod100 <= 14:
        return "вариантов"
    return "вариантов"


async def _send_saved_request(
    conn, settings, draft: dict[str, Any], req_snap: dict[str, Any],
    pub: dict[str, Any], *, transport=None, sleep_fn=None,
) -> dict[str, Any]:
    key, _key_source = resolve_publish_key(settings)
    if not key:
        err = ReportError(
            "publish_key_missing",
            "Ключ публикации Job Review не настроен; подборка сохранена локально, отправка не выполнялась.",
            next_action=(
                "Настройте JOB_REVIEW_PUBLISH_KEY или secrets/job_review_publish_key.txt "
                "и повторите publish_job_report(action='publish', draft_id=...)."
            ),
            retryable=False,
            draft_id=draft["draft_id"],
            saved_locally=True,
        )
        pub["status"] = "pending_confirmation"
        pub["error"] = "publish_key_missing"
        await save_publication(conn, pub)
        await conn.commit()
        raise err
    base_url = resolve_base_url(settings)
    body_json = str(req_snap.get("body_json") or "")
    body_bytes = body_json.encode("utf-8")
    body_sha = hashlib.sha256(body_bytes).hexdigest()
    stored_sha = str(req_snap.get("request_sha256") or req_snap.get("body_sha256") or "")
    if stored_sha and stored_sha != body_sha:
        raise ReportError(
            "saved_request_corrupted",
            "Сохранённый снимок запроса повреждён; публикация остановлена.",
            next_action="вызовите prepare снова и проверьте черновик перед повторной публикацией",
            draft_id=draft["draft_id"],
        )
    expected_count = int(req_snap.get("job_count") if req_snap.get("job_count") is not None else len(draft.get("order") or []))
    external_report_id = str(req_snap.get("external_report_id") or draft["external_report_id"])
    if external_report_id != str(draft["external_report_id"]):
        raise ReportError(
            "external_id_mismatch",
            "Снимок запроса и черновик имеют разные external_report_id; отправка остановлена.",
            draft_id=draft["draft_id"],
        )
    result = await publish_http(
        base_url, key, body_bytes,
        external_report_id=external_report_id,
        timeout_s=float(os.environ.get("JOB_REVIEW_PUBLISH_TIMEOUT_S") or 30.0),
        transport=transport,
        sleep_fn=sleep_fn or asyncio.sleep,
    )
    if result.get("ok"):
        payload = result.get("payload")
        validated, err_msg = validate_publish_response(
            payload, base_url=base_url, expected_job_count=expected_count,
        )
        if validated is None:
            pub["status"] = "pending_confirmation"
            pub["error"] = "unconfirmed_response: " + str(err_msg or "некорректный ответ")
            pub["response"] = payload if isinstance(payload, dict) else {}
            pub["request_sha256"] = body_sha
            await save_publication(conn, pub)
            await conn.commit()
            raise ReportError(
                "unconfirmed_response",
                "Ответ сервера не подтвердил публикацию: " + str(err_msg or "некорректный ответ")
                + " Подборка сохранена локально; публикация не подтверждена.",
                next_action=(
                    "Не выдавайте ссылку. Повторите publish_job_report(action='publish', draft_id=...) — "
                    "будет отправлен тот же снимок и external_report_id."
                ),
                retryable=True,
                draft_id=draft["draft_id"],
                http_status=result.get("status_code"),
                saved_locally=True,
            )
        published_at = now_iso()
        pub.update({
            "report_id": validated["report_id"],
            "url": validated["url"],
            "job_count": validated["job_count"],
            "created_at": validated["created_at"],
            "published_at": published_at,
            "status": "published",
            "request_sha256": body_sha,
            "response": {**validated, "http_status": result.get("status_code")},
            "error": None,
        })
        await save_publication(conn, pub)
        draft["status"] = "published"
        draft["publication"] = {
            "report_id": validated["report_id"], "url": validated["url"],
            "job_count": validated["job_count"], "created_at": validated["created_at"],
            "published_at": published_at, "external_report_id": external_report_id,
            "request_sha256": body_sha, "state": "published",
        }
        await save_draft(conn, draft)
        await conn.commit()
        return _publish_success_response(pub, draft, reused=False)

    status_code = result.get("status_code")
    err_code = str(result.get("error_code") or "publish_error")
    err_message = str(result.get("error_message") or "")
    details = result.get("details") or []
    attempts = int(result.get("attempts") or 1)
    # Ambiguous outcomes (timeout / network / 5xx / malformed 2xx body) must
    # resend the exact stored body+external_report_id on the next attempt.
    ambiguous = (
        status_code is None
        or (isinstance(status_code, int) and status_code >= 500)
        or err_code == "invalid_json_response"
    )
    if ambiguous:
        pub["status"] = "pending_confirmation"
        pub["error"] = f"{err_code}: {err_message}"[:500]
        pub["request_sha256"] = body_sha
        await save_publication(conn, pub)
        await conn.commit()
        raise ReportError(
            "publication_not_confirmed",
            "Подборка сохранена локально, но публикация не подтверждена: "
            + (err_message or err_code) + ". Ссылка не создана/не подтверждена.",
            next_action=(
                "Повторите publish_job_report(action='publish', draft_id='%s') — будет отправлен "
                "тот же точный снимок и тот же external_report_id; не запускайте новый поиск." % draft["draft_id"]
            ),
            retryable=True,
            draft_id=draft["draft_id"],
            http_status=status_code,
            attempts=attempts,
            saved_locally=True,
            safe_error=err_message[:400],
        )

    pub["status"] = "failed"
    pub["request_sha256"] = body_sha
    pub["error"] = f"{err_code}: {err_message}"[:500]
    await save_publication(conn, pub)
    await conn.commit()

    if status_code == 409:
        raise ReportError(
            "external_report_id_conflict",
            "Сервер Job Review сообщил конфликт external_report_id: тот же ID уже связан с другим содержимым. "
            "Новый ID автоматически не создаётся.",
            next_action=(
                "Проверьте, не публиковался ли уже этот снимок; для осознанно новой редакции "
                "вызовите prepare(new_revision=true) и опубликуйте новый отчёт с новым ID."
            ),
            draft_id=draft["draft_id"],
            http_status=status_code,
            retryable=False,
        )
    if status_code in (401, 403):
        raise ReportError(
            "publish_auth_failed" if status_code == 401 else "publish_forbidden",
            "Сервер отклонил ключ публикации ("
            + ("401 unauthorized" if status_code == 401 else "403 forbidden")
            + "). Значение ключа не выводится.",
            next_action=(
                "Проверьте, что настроен действующий ключ публикации Job Review; "
                "не используйте пароль владельца и не вставляйте ключ в чат."
            ),
            draft_id=draft["draft_id"],
            http_status=status_code,
            retryable=False,
        )
    if status_code == 413:
        raise ReportError(
            "payload_too_large",
            "Тело отчёта превышает предел 2 МиБ.",
            next_action="Сократите тексты/списки требований и повторите publish; новый ID не требуется, отчёт не создан.",
            draft_id=draft["draft_id"],
            http_status=status_code,
            details=details,
            retryable=False,
        )
    if status_code == 422:
        safe_details = [
            {"path": d.get("path"), "reason": d.get("reason")}
            for d in details[:30] if isinstance(d, dict)
        ] if isinstance(details, list) else []
        raise ReportError(
            "validation_error",
            "Сервер Job Review отклонил поля отчёта (422). Отчёт не создан.",
            next_action=(
                "Исправьте указанные поля через publish_job_report(action='update', draft_id=...) "
                "и повторите publish; тот же external_report_id безопасен, поскольку отчёт не создан."
            ),
            draft_id=draft["draft_id"],
            http_status=status_code,
            details=safe_details or [{"path": "$", "reason": err_message[:300]}],
            retryable=False,
        )
    if status_code == 429:
        raise ReportError(
            "rate_limited",
            "Сервер ограничил частоту публикаций (429). Подборка сохранена локально, отчёт не создан.",
            next_action="Подождите Retry-After и повторите publish_job_report(action='publish', draft_id=...).",
            draft_id=draft["draft_id"],
            http_status=status_code,
            retryable=True,
        )
    raise ReportError(
        "http_error",
        f"Публикация отклонена сервером (HTTP {status_code}): {err_code}. Подборка сохранена локально.",
        next_action="Проверьте причину и повторите publish с тем же draft_id.",
        draft_id=draft["draft_id"],
        http_status=status_code,
        attempts=attempts,
        details=details if isinstance(details, list) else [],
        retryable=bool(result.get("retryable")),
    )


async def publish_draft(
    conn, settings, *,
    draft_id: str | None = None,
    search_ids: list[str] | None = None,
    completion_fn,
    transport=None,
    sleep_fn=None,
) -> dict[str, Any]:
    if not draft_id and search_ids:
        pub = await load_publication(conn, search_ids=search_ids)
        if pub and pub.get("status") == "published":
            draft = await load_draft(conn, pub.get("draft_id")) if pub.get("draft_id") else None
            return _publish_success_response(pub, draft, reused=True)
        draft = await find_latest_draft(conn, search_ids, include_published=True)
        if draft is None:
            raise ReportError(
                "prepare_required", "Для этих поисков ещё нет черновика; сначала вызовите prepare.",
                next_action="publish_job_report(action='prepare', search_ids=[...], constraints={...})",
            )
        draft_id = draft.get("draft_id")
    if not draft_id:
        raise ReportError("draft_id_required", "Укажите draft_id (или search_ids) для публикации.")
    draft = await load_draft(conn, draft_id)
    if draft is None:
        raise ReportError("unknown_draft_id", f"Черновик {draft_id} не найден.",
                          next_action="вызовите prepare снова")
    pub = await load_publication(conn, draft_id=draft["draft_id"]) or {
        "draft_id": draft["draft_id"],
        "external_report_id": draft["external_report_id"],
        "search_ids": _search_ids_key(draft.get("search_ids") or []),
        "status": "prepared",
    }
    if pub.get("status") == "published":
        return _publish_success_response(pub, draft, reused=True)

    # 1) A previous POST with an ambiguous outcome must be retried byte-for-byte
    #    with the same body and external_report_id.
    req_snap = await load_request_snapshot(conn, draft["draft_id"])
    if pub.get("status") == "pending_confirmation" and req_snap and req_snap.get("body_json"):
        return await _send_saved_request(
            conn, settings, draft, req_snap, pub, transport=transport, sleep_fn=sleep_fn,
        )

    # 2) Before the initial publication, rebuild stale evaluations (changed
    #    description/CV/profile/engine) while preserving saved enrichment.
    stale = await _draft_stale_jobs(conn, settings, draft)
    rebuilt_info: list[dict[str, Any]] = []
    if stale:
        rebuilt_info = stale
        branch_specs = []
        stored_branches = ((draft.get("constraints") or {}).get("branches") or [])
        for b in stored_branches:
            branch_specs.append({
                "search_id": b.get("search_id"),
                "constraints": b.get("constraints"),
            })
        prep = await prepare_draft(
            conn, settings,
            searches=branch_specs or None,
            search_ids=[s for s in (draft.get("search_ids") or []) if s] if not branch_specs else None,
            constraints=(draft.get("constraints") or {}).get("shared") or {},
            top_n=int(draft.get("top_n") or DEFAULT_TOP_N),
            title=(draft.get("metadata") or {}).get("title"),
            area=(draft.get("metadata") or {}).get("area"),
            is_demo=bool(draft.get("is_demo")),
            new_revision=False,
            allow_agencies=bool(draft.get("allow_agencies")),
            completion_fn=completion_fn,
        )
        if prep.get("already_published"):
            new_pub = await load_publication(conn, draft_id=prep.get("draft_id"))
            if new_pub:
                new_draft = await load_draft(conn, prep.get("draft_id"))
                return _publish_success_response(new_pub, new_draft, reused=True)
        new_draft_id = prep.get("draft_id") or draft["draft_id"]
        new_draft = await load_draft(conn, new_draft_id)
        if new_draft is None:
            raise ReportError("draft_integrity_error", "После пересборки устаревших оценок черновик не найден.")
        draft = new_draft
        draft_id = draft["draft_id"]
        pub = await load_publication(conn, draft_id=draft_id) or {
            "draft_id": draft_id,
            "external_report_id": draft["external_report_id"],
            "search_ids": _search_ids_key(draft.get("search_ids") or []),
            "status": "prepared",
        }
        if draft.get("status") != "ready":
            raise ReportError(
                "draft_rebuilt_needs_enrichment",
                "Оценки устарели и пересобраны; у подборки появились незаполненные поля — публикация отложена.",
                next_action=(
                    "Проверьте новые missing_fields_by_job и заполните их через update, затем повторите publish."
                ),
                draft_id=draft_id,
                rebuilt_stale_job_ids=rebuilt_info,
                missing_fields_by_job=prep.get("missing_fields_by_job") or {},
                quality_issues_by_job=prep.get("quality_issues_by_job") or {},
                order=prep.get("order") or [],
            )
        # A stale evaluation whose semantic matrix was invalidated (e.g. the
        # advert text changed) must not silently disappear from the list.
        new_order = set(draft.get("order") or [])
        lost = [s for s in rebuilt_info if s.get("job_id") not in new_order]
        if lost:
            raise ReportError(
                "draft_rebuilt_needs_enrichment",
                "Устаревшие оценки пересобраны, но часть позиций потеряла актуальную смысловую проверку "
                "и не может молча исчезнуть из подборки.",
                next_action=(
                    "Прочитайте изменённые описания, выполните evaluate_jobs с новыми assessments для "
                    "указанных job_id, затем prepare + update + publish."
                ),
                draft_id=draft_id,
                rebuilt_stale_job_ids=rebuilt_info,
                lost_job_ids=lost,
                order=prep.get("order") or [],
                missing_fields_by_job=prep.get("missing_fields_by_job") or {},
                quality_issues_by_job=prep.get("quality_issues_by_job") or {},
            )

    # 3) Strict validation of membership, ranks, fields and text before POST.
    report, issues = validate_draft_for_publish(draft, settings)
    if issues:
        return {
            "ok": False,
            "action": "publish",
            "error": "Черновик не прошёл проверку перед публикацией; отчёт не отправлялся.",
            "code": "draft_validation_failed",
            "retryable": False,
            "draft_id": draft["draft_id"],
            "details": issues[:80],
            "next_action": (
                "Исправьте поля с ошибками через publish_job_report(action='update', draft_id=...), "
                "затем повторите publish."
            ),
        }
    body_json = json.dumps(report, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    body_bytes = body_json.encode("utf-8")
    if len(body_bytes) > MAX_BODY_BYTES:
        return ReportError(
            "payload_too_large",
            f"Тело отчёта {len(body_bytes)} байт превышает предел 2 МиБ.",
            next_action="Сократите тексты/требования через update и повторите publish.",
            draft_id=draft["draft_id"],
        ).payload()
    request_sha = hashlib.sha256(body_bytes).hexdigest()
    req_payload = {
        "draft_id": draft["draft_id"],
        "external_report_id": draft["external_report_id"],
        "body_json": body_json,
        "body_sha256": request_sha,
        "request_sha256": request_sha,
        "job_count": len(report["jobs"]),
        "order": [j["job_id"] for j in report["jobs"]],
        "order_hash": _order_hash([j["job_id"] for j in report["jobs"]]),
        "built_at": now_iso(),
        "title": report["title"],
        "coverage": report["coverage"],
        "is_demo": report["is_demo"],
        "rebuilt_stale_job_ids": rebuilt_info,
    }
    # Save exact body + pending state BEFORE the HTTP request and commit.
    await save_request_snapshot(conn, draft["draft_id"], req_payload)
    pub = {
        **pub,
        "draft_id": draft["draft_id"],
        "external_report_id": draft["external_report_id"],
        "search_ids": _search_ids_key(draft.get("search_ids") or []),
        "request_sha256": request_sha,
        "status": "pending_confirmation",
        "error": "request_sent_pending_response",
    }
    await save_publication(conn, pub)
    await conn.commit()
    result = await _send_saved_request(
        conn, settings, draft, req_payload, pub, transport=transport, sleep_fn=sleep_fn,
    )
    result["rebuilt_stale_job_ids"] = rebuilt_info
    return result


# ---------------------------------------------------------------------------
# Public action dispatcher (called by the MCP tool)
# ---------------------------------------------------------------------------

async def run_action(
    settings,
    completion_fn,
    *,
    action: str = "prepare",
    search_ids: list[str] | None = None,
    searches: list[Any] | None = None,
    constraints: dict[str, Any] | None = None,
    top_n: int = DEFAULT_TOP_N,
    draft_id: str | None = None,
    report_id: str | None = None,
    title: str | None = None,
    area: str | None = None,
    is_demo: bool = False,
    new_revision: bool = False,
    allow_agencies: bool = False,
    updates: Any = None,
    job_ids: list[str] | None = None,
    rank: int | None = None,
    include_descriptions: bool = False,
    include_matrix: bool = False,
    include_registry: bool = False,
    offset: int = 0,
    limit: int = 2,
) -> dict[str, Any]:
    act = str(action or "prepare").strip().lower()
    if act in ("status", "summary"):
        act = "status"
        async with db.connect(settings.db_path) as conn:
            try:
                return await get_report_view(
                    conn, settings, draft_id=draft_id, report_id=report_id,
                    search_ids=search_ids, job_ids=None, rank=None,
                    include_descriptions=False, include_matrix=False,
                    include_registry=include_registry,
                )
            except ReportError as exc:
                return exc.payload()
    try:
        async with db.connect(settings.db_path) as conn:
            if act == "prepare":
                return await prepare_draft(
                    conn, settings, search_ids=search_ids, searches=searches,
                    constraints=constraints, top_n=top_n, title=title, area=area,
                    is_demo=is_demo, new_revision=new_revision, allow_agencies=allow_agencies,
                    completion_fn=completion_fn,
                )
            if act == "update":
                if not draft_id:
                    return ReportError("draft_id_required", "Для update нужен draft_id.").payload()
                return await update_draft(conn, settings, draft_id=draft_id, updates=updates)
            if act == "publish":
                return await publish_draft(
                    conn, settings, draft_id=draft_id, search_ids=search_ids,
                    completion_fn=completion_fn,
                )
            if act in ("get", "get_job", "explain"):
                return await get_report_view(
                    conn, settings, draft_id=draft_id, report_id=report_id,
                    search_ids=search_ids, job_ids=job_ids, rank=rank,
                    include_descriptions=include_descriptions, include_matrix=include_matrix,
                    include_registry=include_registry, offset=offset, limit=limit,
                )
            return ReportError(
                "unknown_action",
                f"Неизвестное действие {action!r}; допустимо prepare/update/publish/get/status.",
            ).payload()
    except ReportError as exc:
        return exc.payload()






