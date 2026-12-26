"""Pydantic models shared between providers, persistence and MCP tools."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class JobCard(BaseModel):
    """A job listing as reported by one provider or an observation."""

    source: str
    source_job_id: str | None = None
    url: str | None = None
    apply_url: str | None = None
    title: str | None = None
    company: str | None = None
    location_text: str | None = None
    salary_raw: str | None = None
    salary_min: float | None = None
    salary_max: float | None = None
    salary_period: str | None = None
    contract_type: str | None = None
    work_from_home: bool | None = None
    description: str | None = None
    posted_at: datetime | None = None
    extra: dict[str, Any] = Field(default_factory=dict)


class ProviderReport(BaseModel):
    provider: str
    ok: bool
    status: str = "ok"  # ok | empty | partial | not_configured | skipped_by_domain | blocked | browser_required | error
    jobs: int = 0
    new_jobs: int = 0
    error: str | None = None
    fetched_url: str | None = None
    duration_ms: int = 0
    method: str = "http"  # http | browser | api
    query: str | None = None
    browser_required: bool = False
    browser_fallback: str | None = None
    reused: bool = False
    stop_reason: str | None = None
    pages_fetched: int | None = None
    agency_filtered: int | None = None


class SearchParams(BaseModel):
    query: str
    alt_queries: list[str] = Field(default_factory=list)
    location: str = "UK"
    radius_miles: int = 40
    max_days_old: int = 14
    work_from_home: bool | None = None
    min_salary: int | None = None
    sources: list[str] | None = None
    limit_per_source: int = 25
    profile: str | None = None
    location_policy: str = "auto"  # auto | uk_wide | commute_only
    exclude_training: bool = True  # drop paid-course ads (training offers)
    drop_mismatch: bool = True  # drop on_site+mismatch from results (auto)
    drop_req_gap: bool = True   # drop jobs with unmet hard requirements
    cv_id: str | None = None
    role_domain: str | None = None


class JobBrief(BaseModel):
    """Compact row shown in search results."""

    job_id: str
    rank: int = 0
    score: float = 0.0
    is_new: bool = False
    title: str | None = None
    company: str | None = None
    location_text: str | None = None
    salary_raw: str | None = None
    salary_annum: int | None = None
    work_from_home: bool | None = None
    posted_at: datetime | None = None
    sources: list[str] = Field(default_factory=list)
    url: str | None = None
    apply_method: str | None = None
    already_applied: bool = False


class SearchResult(BaseModel):
    search_id: str
    params: SearchParams
    reports: list[ProviderReport]
    total_found: int
    new_jobs: int
    stored: int
    top: list[JobBrief]
    next_cursor: str | None = None


class ObservationIn(BaseModel):
    """A job seen by an external browser (Indeed, CV-Library, LinkedIn...).

    Accepts canonical field names (`location_text`, `salary_raw`, `work_mode`)
    and their common equivalents (`location`, `salary`, `text`, `workMode`),
    while rejecting genuinely unknown fields instead of silently dropping data.
    """

    model_config = ConfigDict(extra="forbid")

    source: str
    url: str | None = None
    title: str | None = None
    company: str | None = None
    location_text: str | None = None
    salary_raw: str | None = None
    salary_source: str | None = None
    description: str | None = None
    posted_at: datetime | None = None
    contract_type: str | None = None
    work_from_home: bool | None = None
    work_mode: str | None = None
    rotation_pattern: str | None = None
    source_job_id: str | None = None
    requisition_id: str | None = None
    observed_at: datetime | None = None
    discovered_via: str | None = None
    verification_status: str | None = None
    attractiveness_reasons: list[str] | None = None
    source_page_url: str | None = None

    @field_validator("attractiveness_reasons", mode="before")
    @classmethod
    def _canonical_reasons(cls, value: Any) -> list[str] | None:
        if value is None:
            return None
        if isinstance(value, str):
            return [x.strip() for x in re.split(r"[;\n]+", value) if x.strip()][:10]
        if isinstance(value, (list, tuple)):
            return [str(x).strip() for x in value if str(x).strip()][:10]
        raise ValueError("attractiveness_reasons must be a list of strings or a ';'-separated string")

    @field_validator("posted_at", mode="before")
    @classmethod
    def _parse_relative_posted_at(cls, value: Any) -> Any:
        if value is None or isinstance(value, datetime):
            return value
        if isinstance(value, str):
            raw = value.strip().lower()
            if not raw:
                return None
            m = re.match(r"^(\d+)\s*d\+?$", raw) or re.search(
                r"(\d+)\+?\s*(minute|hour|day|week|month)s?\s+ago", raw
            )
            if m:
                n = int(m.group(1))
                unit = m.group(2) if m.lastindex and m.lastindex >= 2 else "day"
                delta = {
                    "minute": timedelta(minutes=n),
                    "hour": timedelta(hours=n),
                    "day": timedelta(days=n),
                    "week": timedelta(weeks=n),
                    "month": timedelta(days=30 * n),
                }.get(unit, timedelta(days=n))
                return datetime.now(UTC) - delta
            if raw in ("today", "just posted", "new"):
                return datetime.now(UTC)
        return value

    @field_validator("verification_status")
    @classmethod
    def _canonical_verification_status(cls, value: str | None) -> str | None:
        if value is None:
            return None
        raw = str(value).strip().lower().replace(" ", "_").replace("-", "_")
        return raw[:60] or None

    @model_validator(mode="before")
    @classmethod
    def _canonicalize_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)

        def _merge(target: str, *aliases: str) -> None:
            for alias in aliases:
                if alias not in d:
                    continue
                value = d.pop(alias)
                if value is None or (isinstance(value, str) and not value.strip()):
                    continue
                cur = d.get(target)
                if cur is None or (isinstance(cur, str) and not cur.strip()):
                    d[target] = value
                    continue
                if str(cur).strip() != str(value).strip():
                    raise ValueError(
                        f"conflicting values for {target!r} and alias {alias!r}"
                    )

        _merge("company", "employer", "employer_name")
        _merge("location_text", "location", "locationText", "job_location")
        _merge("salary_raw", "salary", "salaryText")
        _merge("description", "text")
        _merge("work_mode", "workMode", "work_type")
        _merge("rotation_pattern", "rotationPattern", "work_pattern", "rotation")
        _merge("source_job_id", "sourceJobId", "external_id")
        _merge("requisition_id", "requisitionId", "req_id")
        _merge("source_page_url", "search_url", "source_search_url")
        # Known metadata emitted by browser extraction (derived/provenance only).
        for meta in ("canonical_url_key", "external_identity", "frame_url", "extraction"):
            d.pop(meta, None)
        return d

    @field_validator("source")
    @classmethod
    def _source_required(cls, value: str) -> str:
        src = (value or "").strip().lower()
        if not src:
            raise ValueError("source is required")
        return src

    @field_validator("work_mode")
    @classmethod
    def _canonical_work_mode(cls, value: str | None) -> str | None:
        if value is None:
            return None
        raw = str(value).strip().lower().replace(" ", "_")
        norm = raw.replace("-", "_")
        mapping = {
            "remote": "remote", "home": "remote", "wfh": "remote",
            "work_from_home": "remote", "fully_remote": "remote",
            "hybrid": "hybrid", "part_remote": "hybrid", "flexible_hybrid": "hybrid",
            "on_site": "on_site", "onsite": "on_site", "office": "on_site",
            "office_based": "on_site", "in_person": "on_site",
            "field": "field", "field_based": "field", "onsite_field": "field",
            "onshore_field": "field", "onshore": "field",
            "offshore": "offshore", "offshore_field": "offshore",
            "offshore_based": "offshore", "offshore_rotation": "offshore",
            "offshore_rotational": "offshore", "offshore_work": "offshore",
            "unknown": "", "none": "", "": "",
        }
        if norm not in mapping:
            low = str(value).strip().lower()
            # Preserve real meaning for labelled portal values without
            # collapsing ambiguous multi-format text to one mode.
            if "hybrid" in low and "remote" in low:
                return None
            if "offshore" in low and not re.search(r"\bonshore\b", low):
                return "offshore"
            if "onshore" in low or "field" in low:
                return "field"
            if "hybrid" in low:
                return "hybrid"
            if "remote" in low or "home" in low:
                return "remote"
            if re.search(r"\bon[-\s]?site\b|\bonsite\b|office", low):
                return "on_site"
            raise ValueError(
                f"unsupported work_mode {value!r}; use remote|hybrid|on_site|field|offshore "
                "(pass rotation/FIFO/residential separately in rotation_pattern)"
            )
        return mapping[norm] or None

    @field_validator("rotation_pattern")
    @classmethod
    def _canonical_rotation_pattern(cls, value: str | None) -> str | None:
        if value is None:
            return None
        raw = str(value).strip().lower().replace(" ", "_").replace("-", "_")
        mapping = {
            "rotation": "rotation", "rotational": "rotation",
            "rota": "rotation", "rotating": "rotation",
            "fifo": "fifo", "fly_in_fly_out": "fifo", "fly_in_fly_out_rotation": "fifo",
            "residential": "residential", "resident": "residential",
            "local_resident": "residential", "no_rotation": "residential",
            "unknown": "", "none": "", "": "",
        }
        if raw not in mapping:
            low = str(value).strip().lower()
            if re.search(r"\bfifo\b|fly[-\s]?in[-\s]?fly[-\s]?out", low):
                return "fifo"
            if re.search(r"residential|\bresident\b|live\s+locally|no\s+rotation", low):
                return "residential"
            if re.search(r"rotat|\brota\b|\d{1,2}\s*/\s*\d{1,2}|\b\d{1,2}\s*(?:weeks?|days?)\s+on\b", low):
                return "rotation"
            raise ValueError(
                f"unsupported rotation_pattern {value!r}; use rotation|fifo|residential"
            )
        return mapping[raw] or None

    @field_validator("salary_source")
    @classmethod
    def _canonical_salary_source(cls, value: str | None) -> str | None:
        if value is None:
            return None
        raw = str(value).strip().lower().replace(" ", "_").replace("-", "_")
        if not raw:
            return None
        if raw in {"estimate", "estimated", "predicted", "aggregator", "aggregator_estimate", "salary_estimate"}:
            return "aggregator_estimate"
        if raw in {"advertised", "employer", "employer_advertised", "job_advert", "stated"}:
            return "advertised" if raw not in {"employer"} else "employer"
        if raw == "unknown":
            return None
        raise ValueError(
            f"unsupported salary_source {value!r}; use advertised|employer|aggregator_estimate"
        )


class ApplyPlan(BaseModel):
    application_id: str
    job: dict[str, Any]
    cv: dict[str, Any] | None = None
    cv_alternatives: list[dict[str, Any]] = Field(default_factory=list)
    apply_url: str | None = None
    apply_method: str
    applicant: dict[str, Any] = Field(default_factory=dict)
    steps: list[str] = Field(default_factory=list)
    cautions: list[str] = Field(default_factory=list)


class ApplicationStatus(BaseModel):
    application_id: str
    job_id: str
    status: str
    created_at: str | None = None
    updated_at: str | None = None
    submitted_at: str | None = None
    job_title: str | None = None
    company: str | None = None
    cv_id: str | None = None
    notes: str | None = None
    evidence: dict[str, Any] = Field(default_factory=dict)
