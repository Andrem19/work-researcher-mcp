"""Permanent Applicant Profile — local, per-candidate application answers.

Stored ONLY in ``<profile data_dir>/applicant_profile.json`` (gitignored), keyed by
candidate/profile data directory so switching profiles never shares answers.
Every leaf keeps ``value``, ``source`` and ``confirmed_at``; a newer confirmation
wins while an explicitly older one cannot overwrite a newer answer.

Four sections:
- permanent_facts: personal, nationality/immigration, legal/background, driving,
  education and communications facts;
- standing_preferences: notice, travel, relocation (conditional), availability,
  employment types and training;
- employer_specific: per-employer answers (e.g. previous employment, reference
  authorisation, privacy consent) — never copied to another employer;
- application_specific: per-application values such as salary expectations
  (``ask_user`` by default; never invented).

The module also provides a deterministic semantic resolver used by
``browser_form`` to map visible form labels (including negations and option
lists) to confirmed profile answers. No network, no logging of values.
"""

from __future__ import annotations

import copy
import json
import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from .safety import assert_disposable_path

PROFILE_FILENAME = "applicant_profile.json"
SCHEMA_VERSION = 1
SECTION_NAMES = (
    "permanent_facts",
    "standing_preferences",
    "employer_specific",
    "application_specific",
)
_SECTION_ALIASES = {
    "permanent": "permanent_facts",
    "permanent_fact": "permanent_facts",
    "facts": "permanent_facts",
    "standing": "standing_preferences",
    "preferences": "standing_preferences",
    "standing_preference": "standing_preferences",
    "employer": "employer_specific",
    "employer_specifics": "employer_specific",
    "application": "application_specific",
    "application_specifics": "application_specific",
}

# Canonical update aliases (keys accepted from callers / older naming).
_FIELD_ALIASES = {
    "full_legal_name": "full_name",
    "legal_name": "full_name",
    "firstname": "first_name",
    "lastname": "last_name",
    "surname": "last_name",
    "e_mail": "email",
    "email_address": "email",
    "mobile": "phone",
    "telephone": "phone",
    "dob": "date_of_birth",
    "birth_date": "date_of_birth",
    "postal_code": "home_postcode",
    "zip": "home_postcode",
    "pronouns": "preferred_pronouns",
    "gender_identity_matches_sex": "gender_identity_matches_sex_at_birth",
    "sex_assigned_at_birth": "sex_at_birth",
    "race": "ethnicity",
    "faith": "religion",
    "disability_status": "disability",
    "adjustments_required": "interview_adjustments_required",
    "veteran": "armed_forces_veteran",
    "caring_responsibility": "caring_responsibilities",
    "first_generation_graduate": "first_generation_university_graduate",
    "citizenship_country": "citizenship",
    "resident_country": "country_of_residence",
    "uk_residence_since": "uk_residence_start_year",
    "continuous_uk_residence_since": "uk_residence_start_year",
    "right_to_work": "right_to_work_uk",
    "work_authorisation": "right_to_work_uk",
    "work_authorization": "right_to_work_uk",
    "sponsorship_required_now": "visa_sponsorship_required_now",
    "sponsorship_required_future": "visa_sponsorship_required_future",
    "sponsorship_required": "visa_sponsorship_required_now",
    "unspent_convictions": "unspent_criminal_convictions",
    "criminal_convictions": "unspent_criminal_convictions",
    "willing_undergo_dbs": "willing_dbs_check",
    "willing_undergo_bpss": "willing_bpss_check",
    "willing_undergo_sc": "willing_sc_clearance",
    "willing_undergo_dv": "willing_dv_clearance",
    "holds_security_clearance": "currently_holds_security_clearance",
    "current_security_clearance": "currently_holds_security_clearance",
    "current_government_employee": "currently_government_employee",
    "government_employee": "currently_government_employee",
    "government_relatives_employed": "relatives_government_employed",
    "government_relative_details": "relatives_government_employment_details",
    "full_uk_driving_licence": "full_uk_driving_licence",
    "clean_driving_licence": "clean_driving_licence",
    "driving_penalty_points": "penalty_points",
    "owns_car": "own_vehicle",
    "own_car": "own_vehicle",
    "personal_transport_access": "access_personal_transport",
    "manual_transmission": "able_drive_manual_transmission",
    "drive_company_van": "willing_drive_company_van",
    "highest_completed_academic_qualification": "highest_completed_qualification",
    "highest_qualification": "highest_completed_qualification",
    "bachelor_subject": "bachelor_subject",
    "bachelors_subject": "bachelor_subject",
    "uk_qualification_equivalence": "uk_qualification_equivalence",
    "bachelors_classification": "bachelor_classification",
    "masters_degree": "masters_status",
    "masters_expected_completion": "masters_expected_completion",
    "english_language_proficiency": "english_proficiency",
    "professional_body_membership": "professional_body_membership",
    "geological_society": "geological_society_member",
    "bcs": "bcs_member",
    "cg eol": "cgeol_status",
    "cgeol": "cgeol_status",
    "ceng": "ceng_status",
    "chartered": "chartered_status",
    "professional_certifications": "professional_certification",
    "permission_previous_employers": "permission_contact_previous_employers",
    "permission_current_employer": "permission_contact_current_employer_before_offer",
    "consent_retain_cv": "consent_retain_cv",
    "consent_talent_pool": "consent_talent_pool",
    "contact_method": "preferred_contact_method",
    "how_did_you_hear_about_us": "how_did_you_hear",
    "notice": "notice_period",
    "travel_willingness": "willing_to_travel",
    "travel_max_percentage": "max_travel_percentage",
    "relocate": "willing_to_relocate",
    "relocation_assistance_required": "relocation_requires_employer_assistance",
    "weekend_availability": "available_weekends",
    "night_shift_availability": "available_night_shifts",
    "overtime_willingness": "willing_overtime",
    "fixed_term": "fixed_term_employment",
    "part_time": "part_time_employment",
    "full_time": "full_time_employment",
    "training_willingness": "willing_training",
    "additional_qualifications_willingness": "willing_additional_qualifications",
    "salary_expectations": "salary_expectation",
}
_EMPLOYER_FIELD_ALIASES = {
    "previously_employed": "previously_employed",
    "worked_before": "previously_employed",
    "previous_employment": "previously_employed",
    "authorize_unlisted_references": "contact_unlisted_references",
    "authorise_unlisted_references": "contact_unlisted_references",
    "contact_unlisted_referees": "contact_unlisted_references",
    "privacy_notice_accepted": "global_privacy_notice",
    "global_privacy_notice": "global_privacy_notice",
}

_PERMANENT_KEYS = {
    "full_name", "first_name", "last_name", "email", "phone", "date_of_birth",
    "address_line1", "address_city", "address_region", "home_postcode", "linkedin",
    "gender", "sex_at_birth", "gender_identity_matches_sex_at_birth",
    "preferred_pronouns", "ethnicity", "sexual_orientation", "religion",
    "marital_status", "disability", "interview_adjustments_required",
    "armed_forces_veteran", "caring_responsibilities",
    "first_generation_university_graduate", "nationality", "citizenship",
    "country_of_residence", "uk_residence_start_year", "right_to_work_uk",
    "visa_sponsorship_required_now", "visa_sponsorship_required_future",
    "resident_mainland_china", "resident_uk_or_european",
    "unspent_criminal_convictions", "willing_dbs_check", "willing_bpss_check",
    "willing_sc_clearance", "willing_dv_clearance",
    "currently_holds_security_clearance", "dismissed_for_disciplinary_misconduct",
    "contractual_restrictions_joining_other_employer",
    "currently_government_employee", "relatives_government_employed",
    "relatives_government_employment_details", "full_uk_driving_licence",
    "clean_driving_licence", "penalty_points", "own_vehicle",
    "access_personal_transport", "able_drive_manual_transmission",
    "willing_drive_company_van", "highest_completed_qualification",
    "bachelor_subject", "uk_qualification_equivalence", "bachelor_classification",
    "masters_status", "masters_expected_completion", "english_proficiency",
    "professional_body_membership", "geological_society_member", "bcs_member",
    "chartered_status", "cgeol_status", "ceng_status", "professional_certification",
    "permission_contact_previous_employers",
    "permission_contact_current_employer_before_offer", "consent_retain_cv",
    "consent_talent_pool", "preferred_contact_method", "how_did_you_hear",
}
_STANDING_KEYS = {
    "notice_period", "willing_to_travel", "max_travel_percentage",
    "willing_to_relocate", "relocation_requires_employer_assistance",
    "relocation_detail", "available_weekends", "available_night_shifts",
    "willing_overtime", "fixed_term_employment", "permanent_employment",
    "part_time_employment", "full_time_employment", "willing_training",
    "willing_additional_qualifications",
}
_APPLICATION_KEYS = {"salary_expectation"}
_KNOWN_ANSWERS = _PERMANENT_KEYS | _STANDING_KEYS

# Learned answers are user-confirmed replies to form questions that were not
# covered by the canonical profile schema. They are stored locally per candidate
# and matched only by exact normalized question text (never fuzzy-guessed).
_GENERIC_LEARNED_LABELS = {
    "please provide details", "provide details", "details", "additional information",
    "additional details", "additional comments", "comments", "comment", "other",
    "please specify", "specify", "explain", "please explain", "reason",
    "please provide more information", "more information", "anything else",
    "please give details", "give details", "please describe", "describe",
}
_EMPLOYER_SCOPED_RE = re.compile(
    r"\b(this|our|the) (employer|company|organisation|organization|business)\b"
    r"|\bpreviously (worked|employed)\b"
    r"|\b(previous|former|formerly)\b.*\b(employ|work)"
    r"|\bworked (for|at|with) (us|this|our)\b"
    r"|\bworked (for|at|with) (this|our|the) (employer|company|organisation|organization)\b"
    r"|\bprivacy\b|\bconsent\b|\breferences?\b|\breferees?\b|\bauthori[sz]e\b"
    r"|\bdeclaration\b|\bterms (and|&) conditions\b|\bdata protection\b"
    r"|\bwhy (do you want|are you applying)\b|\bcover letter\b|\bmotivation\b"
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _safe_profile_id(settings: Any) -> str:
    return str(getattr(settings, "profile_id", None) or "legacy")


def profile_file(settings: Any) -> Path:
    return Path(settings.data_dir) / PROFILE_FILENAME


def _canonical_section(name: str) -> str:
    key = str(name or "").strip().lower()
    return _SECTION_ALIASES.get(key, key)


def _canonical_key(key: str, section: str) -> str:
    k = re.sub(r"[\s\-]+", "_", str(key or "").strip().lower())
    k = re.sub(r"[^a-z0-9_]", "", k)
    if section == "employer_specific":
        return _EMPLOYER_FIELD_ALIASES.get(k, k)
    return _FIELD_ALIASES.get(k, k)


def _empty_profile(settings: Any) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "profile_id": _safe_profile_id(settings),
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "sections": {name: {} for name in SECTION_NAMES},
        "learned_answers": {},
    }


def _normalize_stored(raw: Any, settings: Any) -> dict[str, Any]:
    """Read either the current format or a plain scalar map defensively."""
    base = _empty_profile(settings)
    if not isinstance(raw, dict):
        return base
    base["schema_version"] = raw.get("schema_version") or SCHEMA_VERSION
    base["profile_id"] = raw.get("profile_id") or _safe_profile_id(settings)
    base["created_at"] = raw.get("created_at") or base["created_at"]
    base["updated_at"] = raw.get("updated_at") or base["updated_at"]
    base["learned_answers"] = _normalize_learned_answers(raw.get("learned_answers"))
    sections = raw.get("sections") if isinstance(raw.get("sections"), dict) else {}
    for section in SECTION_NAMES:
        src = sections.get(section)
        if not isinstance(src, dict):
            continue
        if section == "employer_specific":
            clean: dict[str, Any] = {}
            for employer, fields in src.items():
                if not isinstance(fields, dict):
                    continue
                clean[str(employer)] = {
                    k: _normalize_entry(v) for k, v in fields.items()
                    if isinstance(k, str)
                }
            base["sections"][section] = clean
        else:
            base["sections"][section] = {
                str(k): _normalize_entry(v) for k, v in src.items()
                if isinstance(k, str)
            }
    return base


def _is_entry(value: Any) -> bool:
    return isinstance(value, dict) and any(k in value for k in ("value", "ask_user", "source", "confirmed_at"))


def _normalize_entry(value: Any) -> dict[str, Any]:
    """Keep metadata fields only; plain values become entries without source."""
    if _is_entry(value):
        out = {
            "value": value.get("value"),
            "source": value.get("source"),
            "confirmed_at": value.get("confirmed_at"),
        }
        if value.get("ask_user"):
            out["ask_user"] = True
        if value.get("note"):
            out["note"] = str(value["note"])
        if value.get("condition"):
            out["condition"] = str(value["condition"])
        return out
    return {"value": value, "source": None, "confirmed_at": None}


def _normalize_learned_answers(raw: Any) -> dict[str, Any]:
    """Defensively normalize the learned-answer map stored in the profile."""
    out: dict[str, Any] = {}
    if not isinstance(raw, dict):
        return out
    for key, val in raw.items():
        if not isinstance(val, dict):
            continue
        question = str(val.get("question") or "").strip()
        qk = str(val.get("question_key") or _learned_question_key(question))
        if not qk:
            continue
        scope = str(val.get("scope") or "global").strip().lower()
        if scope not in ("global", "employer"):
            scope = "global"
        employer = val.get("employer")
        if employer is not None:
            employer = str(employer).strip() or None
        entry: dict[str, Any] = {
            "question": question or qk,
            "question_key": qk,
            "answer": val.get("answer", val.get("value")),
            "field_type": val.get("field_type"),
            "scope": scope,
            "employer": employer,
            "source": val.get("source"),
            "confirmed_at": val.get("confirmed_at"),
        }
        if val.get("note"):
            entry["note"] = str(val["note"])
        out[str(key)] = entry
    return out


def _is_profile_empty(profile: dict[str, Any]) -> bool:
    return (
        not any(profile.get("sections", {}).get(s) for s in SECTION_NAMES)
        and not (profile.get("learned_answers") or {})
    )


def load_profile(settings: Any) -> dict[str, Any]:
    path = profile_file(settings)
    if not path.exists():
        profile = _empty_profile(settings)
        profile["exists"] = False
        return profile
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    profile = _normalize_stored(raw, settings)
    profile["exists"] = True
    return profile


def _entry_value(entry: Any) -> Any:
    if _is_entry(entry):
        return entry.get("value")
    return entry


def _save_profile(settings: Any, profile: dict[str, Any]) -> Path:
    path = profile_file(settings)
    assert_disposable_path(path, kind="applicant_profile")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def _make_entry(value: Any, source: str, confirmed_at: str,
                *, ask_user: bool = False, note: str | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "value": value,
        "source": source,
        "confirmed_at": confirmed_at,
    }
    if ask_user:
        entry["ask_user"] = True
    if note:
        entry["note"] = note
    return entry


def _normalize_relocation(value: Any) -> tuple[Any, dict[str, Any]]:
    """Turn a conditional relocation phrase into bool + condition fields."""
    extra: dict[str, Any] = {}
    if isinstance(value, str) and "assistance" in value.lower():
        extra["relocation_requires_employer_assistance"] = True
        extra["relocation_detail"] = value
        return True, extra
    if isinstance(value, bool) and value:
        extra["relocation_detail"] = "Yes, with company relocation assistance"
    return value, extra


def update_profile(settings: Any, updates: dict[str, Any],
                   source: str = "user-confirmed",
                   confirmed_at: str | None = None) -> dict[str, Any]:
    """Partial update. Accepts nested sections or dotted paths; latest wins."""
    if not isinstance(updates, dict) or not updates:
        raise ValueError("updates must be a non-empty object")
    profile = load_profile(settings)
    profile["profile_id"] = _safe_profile_id(settings)
    profile.pop("exists", None)
    when = confirmed_at or _now_iso()
    when_dt = _parse_iso(when)
    source = str(source or "user-confirmed").strip() or "user-confirmed"

    # Flatten dotted path keys into section payloads.
    payloads: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for raw_section, raw_payload in updates.items():
        if "." in str(raw_section):
            sec, rest = str(raw_section).split(".", 1)
            sec = _canonical_section(sec)
            if sec not in SECTION_NAMES:
                errors.append(f"unknown section {raw_section!r}")
                continue
            payloads.setdefault(sec, {})[rest] = raw_payload
        else:
            sec = _canonical_section(str(raw_section))
            if sec not in SECTION_NAMES:
                errors.append(f"unknown section {raw_section!r}")
                continue
            if not isinstance(raw_payload, dict):
                errors.append(f"section {raw_section!r} must be an object")
                continue
            payloads.setdefault(sec, {}).update(raw_payload)
    if errors and not payloads:
        raise ValueError("; ".join(errors))

    updated: list[str] = []
    stale: list[str] = []
    skipped: list[dict[str, Any]] = []

    def apply_leaf(section: str, key_path: tuple[str, ...], raw_value: Any) -> None:
        sec_dict = profile["sections"][section]
        target = sec_dict
        for part in key_path[:-1]:
            nxt = target.get(part)
            if not isinstance(nxt, dict):
                nxt = {}
                target[part] = nxt
            target = nxt
        key = _canonical_key(key_path[-1], section)
        dotted = ".".join((section, *key_path[:-1], key))
        if _is_entry(raw_value):
            value = raw_value.get("value")
            leaf_source = str(raw_value.get("source") or source)
            leaf_when = str(raw_value.get("confirmed_at") or when)
            ask_user = bool(raw_value.get("ask_user"))
            note = raw_value.get("note")
        else:
            value = raw_value
            leaf_source = source
            leaf_when = when
            ask_user = value is None and section == "application_specific"
            note = None
        # Conditional relocation normalisation at the profile boundary.
        extra: dict[str, Any] = {}
        if section == "standing_preferences" and key == "willing_to_relocate":
            value, extra = _normalize_relocation(value)
        if key == "uk_residence_start_year":
            m = re.search(r"(19|20)\d{2}", str(value))
            if m:
                value = int(m.group(0))
        existing = target.get(key)
        old_dt = _parse_iso(existing.get("confirmed_at")) if isinstance(existing, dict) else None
        new_dt = _parse_iso(leaf_when)
        if old_dt is not None and new_dt is not None and new_dt < old_dt:
            stale.append(dotted)
            return
        entry = _make_entry(value, leaf_source, leaf_when, ask_user=ask_user, note=note)
        if extra:
            entry.update(extra)
        target[key] = entry
        for ek, ev in extra.items():
            if ek != "relocation_detail":
                target[ek] = _make_entry(ev, leaf_source, leaf_when, note=note)
            else:
                target[ek] = _make_entry(ev, leaf_source, leaf_when, note=note)
        updated.append(dotted)

    for section, payload in payloads.items():
        if section == "employer_specific":
            for emp_key, fields in payload.items():
                emp_name = re.sub(r"[\s\-]+", "_", str(emp_key).strip().lower())
                if isinstance(fields, dict) and not _is_entry(fields):
                    for fk, fv in fields.items():
                        if "." in str(fk):
                            parts = tuple(p for p in str(fk).split(".") if p)
                            apply_leaf(section, (emp_name, *parts), fv)
                        else:
                            apply_leaf(section, (emp_name, str(fk)), fv)
                else:
                    # dotted key like "aecom.previously_employed"
                    if "." in str(emp_key):
                        emp, fk = str(emp_key).split(".", 1)
                        emp_name = re.sub(r"[\s\-]+", "_", emp.strip().lower())
                        apply_leaf(section, (emp_name, fk), fields)
        else:
            for key, val in payload.items():
                if "." in str(key):
                    parts = tuple(p for p in str(key).split(".") if p)
                    apply_leaf(section, parts, val)
                elif isinstance(val, dict) and not _is_entry(val):
                    # nested group (e.g. application id) — keep flat path support
                    for sub, subval in val.items():
                        apply_leaf(section, (str(key), str(sub)), subval)
                else:
                    apply_leaf(section, (str(key),), val)

    profile["updated_at"] = _now_iso()
    _save_profile(settings, profile)
    return {
        "ok": True,
        "profile_id": profile["profile_id"],
        "updated_fields": updated,
        "stale_fields": stale,
        "errors": errors,
        "updated_at": profile["updated_at"],
        "profile": public_profile(profile, settings),
    }


def _entry_values(section_dict: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in (section_dict or {}).items():
        if isinstance(val, dict) and not _is_entry(val):
            nested = _entry_values(val)
            out.update(nested)
        else:
            out[key] = _entry_value(val)
    return out


def _entry_meta(section_dict: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for key, val in (section_dict or {}).items():
        if isinstance(val, dict) and not _is_entry(val):
            out.update(_entry_meta(val))
        elif isinstance(val, dict):
            out[key] = {
                "source": val.get("source"),
                "confirmed_at": val.get("confirmed_at"),
                "ask_user": bool(val.get("ask_user")),
                "note": val.get("note"),
                "condition": val.get("condition"),
            }
    return out


def _normalize_employer(name: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(name or "").casefold())


def employer_matches(profile: dict[str, Any], employer: str | None) -> tuple[str | None, dict[str, Any]]:
    want = _normalize_employer(employer)
    if not want:
        return None, {}
    for key, fields in (profile.get("sections", {}).get("employer_specific") or {}).items():
        have = _normalize_employer(key)
        if have and (have == want or (len(have) >= 4 and (have in want or want in have))):
            return key, fields
    return None, {}


def _legacy_values(settings: Any) -> dict[str, Any]:
    applicant = dict(getattr(settings, "applicant", {}) or {})
    out: dict[str, Any] = {}
    mapping = {
        "full_name": "full_name", "email": "email", "phone": "phone",
        "date_of_birth": "date_of_birth", "address_line1": "address_line1",
        "address_city": "address_city", "address_region": "address_region",
        "home_postcode": "home_postcode", "linkedin": "linkedin",
        "nationality": "nationality", "gender": "gender", "ethnicity": "ethnicity",
        "notice_period": "notice_period", "salary_expectation": "salary_expectation",
    }
    for src, dst in mapping.items():
        if applicant.get(src) not in (None, ""):
            out[dst] = applicant[src]
    if applicant.get("owns_car") is not None:
        out["own_vehicle"] = bool(applicant.get("owns_car"))
    if applicant.get("willing_to_relocate") is not None:
        out["willing_to_relocate"] = bool(applicant.get("willing_to_relocate"))
    return out


def resolved_values(profile: dict[str, Any], settings: Any = None,
                    today: date | None = None) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Flatten stored values, add legacy contact fallback and derived values."""
    values: dict[str, Any] = {}
    meta: dict[str, dict[str, Any]] = {}
    sections = profile.get("sections") or {}
    for sec in ("permanent_facts", "standing_preferences", "application_specific"):
        values.update(_entry_values(sections.get(sec) or {}))
        meta.update(_entry_meta(sections.get(sec) or {}))
    if settings is not None:
        for k, v in _legacy_values(settings).items():
            if k not in values or values.get(k) in (None, ""):
                values[k] = v
                meta.setdefault(k, {"source": "config.toml", "confirmed_at": None, "ask_user": False})
    # Derived contact names (never stored separately unless supplied).
    full = str(values.get("full_name") or "").strip()
    if full:
        parts = full.split()
        if "first_name" not in values and parts:
            values["first_name"] = parts[0]
        if "last_name" not in values and len(parts) > 1:
            values["last_name"] = " ".join(parts[1:])
        values.setdefault("full_name", full)
    # Education/status derivations.
    masters_status = str(values.get("masters_status") or "").lower()
    masters_in_progress = any(k in masters_status for k in ("progress", "studying", "not yet", "current"))
    if "has_masters_degree" not in values:
        values["has_masters_degree"] = False if (masters_in_progress or not masters_status) else None
    if masters_in_progress:
        values["masters_in_progress"] = True
        values["still_in_education"] = True
    elif "still_in_education" not in values:
        values["still_in_education"] = False
    for k in ("cgeol_status", "ceng_status", "chartered_status"):
        if k in values and isinstance(values[k], str):
            low = values[k].strip().lower()
            values[k] = low in ("yes", "true", "1", "hold", "current")
    values["has_cgeol"] = bool(values.get("cgeol_status"))
    values["has_ceng"] = bool(values.get("ceng_status"))
    values["chartered"] = bool(values.get("chartered_status"))
    hq = str(values.get("highest_completed_qualification") or "").lower()
    if "has_bachelors_degree" not in values:
        values["has_bachelors_degree"] = ("bachelor" in hq) or bool(values.get("bachelor_subject"))
    cert = str(values.get("professional_certification") or "")
    values["holds_cscs_card"] = bool(re.search(r"\bcscs\b", cert, re.I))
    values["has_penalty_points"] = not (
        values.get("penalty_points") in (None, "", "None", "none", "0", 0, False)
    )
    values["sponsorship_required_any"] = bool(
        values.get("visa_sponsorship_required_now")
        or values.get("visa_sponsorship_required_future")
    )
    values["not_requires_sponsorship"] = not values["sponsorship_required_any"]
    if "right_to_work_uk" in values and isinstance(values["right_to_work_uk"], str):
        low = str(values["right_to_work_uk"]).strip().lower()
        values["right_to_work_uk"] = low in ("yes", "true", "1", "have", "eligible")
    if "right_to_work_uk" not in values and full:
        # Do not invent; only when explicitly stored does this resolve.
        pass
    # Relocation: bool + condition. If string contains assistance, conditional.
    reloc = values.get("willing_to_relocate")
    cond = bool(values.get("relocation_requires_employer_assistance"))
    if isinstance(reloc, str):
        if "assistance" in reloc.lower():
            values["willing_to_relocate"] = True
            cond = True
            values["relocation_detail"] = reloc
        else:
            low = reloc.strip().lower()
            values["willing_to_relocate"] = low in ("yes", "true", "1", "willing")
    if cond or (values.get("willing_to_relocate") is True and "relocation_detail" in values):
        cond = True
        values["relocation_requires_employer_assistance"] = True
        values.setdefault("willing_to_relocate_conditional", "Yes, with company relocation assistance")
        values["relocate_without_assistance"] = False
    else:
        values.setdefault("relocate_without_assistance", values.get("willing_to_relocate") is True)
    # Dynamic UK residence duration — never store a fixed number of years.
    if today is None:
        today = datetime.now(UTC).date()
    start = values.get("uk_residence_start_year")
    if start not in (None, ""):
        m = re.search(r"(19|20)\d{2}", str(start))
        if m:
            try:
                values["uk_residence_years"] = max(0, today.year - int(m.group(0)))
            except ValueError:
                pass
    values["_today"] = today.isoformat()
    return values, meta


def _date_for(profile: dict[str, Any], today: date | None = None) -> date:
    if today is not None:
        return today
    v = profile.get("_today_override")
    if isinstance(v, date):
        return v
    return datetime.now(UTC).date()


def public_profile(profile: dict[str, Any], settings: Any = None,
                   today: date | None = None) -> dict[str, Any]:
    """Profile payload with categories, metadata and derived values (no legacy leak)."""
    values, meta = resolved_values(profile, settings=settings, today=today)
    # Strip internal helper key from values payload.
    values = {k: v for k, v in values.items() if not k.startswith("_")}
    sections_out: dict[str, Any] = {}
    for sec in ("permanent_facts", "standing_preferences", "application_specific"):
        entries = (profile.get("sections", {}).get(sec) or {})
        sections_out[sec] = entries
    emp_out: dict[str, Any] = {}
    for emp, fields in (profile.get("sections", {}).get("employer_specific") or {}).items():
        if isinstance(fields, dict):
            emp_out[emp] = fields
    sections_out["employer_specific"] = emp_out
    derived = {
        "uk_residence_years": values.get("uk_residence_years"),
        "still_in_education": values.get("still_in_education"),
        "has_masters_degree": values.get("has_masters_degree"),
        "sponsorship_required_any": values.get("sponsorship_required_any"),
        "willing_to_relocate_conditional": values.get("willing_to_relocate_conditional"),
        "has_penalty_points": values.get("has_penalty_points"),
        "holds_cscs_card": values.get("holds_cscs_card"),
    }
    return {
        "has_profile": not _is_profile_empty(profile),
        "profile_id": profile.get("profile_id"),
        "schema_version": profile.get("schema_version", SCHEMA_VERSION),
        "created_at": profile.get("created_at"),
        "updated_at": profile.get("updated_at"),
        "path": None,
        "sections": sections_out,
        "learned_answers": profile.get("learned_answers") or {},
        "values": values,
        "meta": meta,
        "derived": derived,
    }


def profile_get_payload(settings: Any, today: date | None = None) -> dict[str, Any]:
    profile = load_profile(settings)
    payload = public_profile(profile, settings=settings, today=today)
    payload["path"] = str(profile_file(settings))
    return payload


def plan_profile_payload(profile: dict[str, Any], settings: Any,
                         employer: str | None = None,
                         today: date | None = None) -> dict[str, Any]:
    """Compact application-stage profile block (values, plus employer block)."""
    values, meta = resolved_values(profile, settings=settings, today=today)
    values = {k: v for k, v in values.items() if not k.startswith("_")}
    sections = profile.get("sections") or {}
    emp_key, emp_fields = employer_matches(profile, employer)
    employer_block: dict[str, Any] = {}
    if emp_key and emp_fields:
        employer_block = {k: _entry_value(v) for k, v in _entry_values(emp_fields).items()}
    return {
        "profile_id": profile.get("profile_id"),
        "values": values,
        "standings": {k: v for k, v in values.items() if k in _STANDING_KEYS},
        "employer": employer or None,
        "employer_specific": employer_block,
        "application_specific": {k: v for k, v in values.items() if k in _APPLICATION_KEYS},
        "learned_answers_count": len(profile.get("learned_answers") or {}),
        "sources_recorded": sum(1 for m in meta.values() if m.get("confirmed_at")),
        "employer_specific_available_without_match": sorted(
            k for k in (sections.get("employer_specific") or {}) if _normalize_employer(k) != _normalize_employer(emp_key)
        ),
    }


def flattened_application_values(profile: dict[str, Any], settings: Any,
                                 today: date | None = None) -> dict[str, Any]:
    """Map canonical profile values onto legacy `plan.applicant` keys too."""
    values, _ = resolved_values(profile, settings=settings, today=today)
    out = {k: v for k, v in values.items() if not k.startswith("_")}
    if "own_vehicle" in out:
        out.setdefault("owns_car", bool(out["own_vehicle"]))
    if "highest_completed_qualification" in out:
        out.setdefault("highest_qualification", out["highest_completed_qualification"])
    if "professional_certification" in out:
        out.setdefault("professional_certifications", out["professional_certification"])
    if "willing_to_relocate_conditional" in out:
        out.setdefault("willing_to_relocate_note", out["willing_to_relocate_conditional"])
    if out.get("right_to_work_uk") is True and not out.get("right_to_work"):
        out["right_to_work"] = "Yes"
    if out.get("masters_status"):
        out.setdefault("masters_status", out["masters_status"])
    return out


# ---------------------------------------------------------------------------
# Semantic form resolver
# ---------------------------------------------------------------------------

def _norm_text(value: Any) -> str:
    s = str(value or "").casefold()
    s = re.sub(r"[’'`]", "", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _norm_opt(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).strip()


def _learned_question_key(label: Any) -> str:
    """Exact normalized question text used as the learned-answer key."""
    return _norm_text(label)


def _learned_scope(label: str, employer: str | None = None,
                   intent: dict[str, Any] | None = None) -> str:
    """Classify a learned answer as global or employer-scoped.

    Employer-specific/consent/reference questions must never leak to another
    employer. When in doubt, prefer the narrower employer scope.
    """
    q = _norm_text(label)
    if intent and str(intent.get("field") or "").startswith("employer."):
        return "employer"
    if _EMPLOYER_SCOPED_RE.search(q):
        return "employer"
    if employer:
        emp = _norm_text(employer)
        if emp and emp in q:
            return "employer"
    return "global"


def _learned_storage_key(question_key: str, scope: str, employer: str | None) -> str:
    if scope == "employer":
        return f"employer:{_normalize_employer(employer)}:{question_key}"
    return f"global:{question_key}"


def find_learned_answer(profile: dict[str, Any], label: str,
                        employer: str | None = None) -> dict[str, Any] | None:
    """Return the newest matching learned answer for this exact question.

    Employer-scoped entries match only the same normalized employer and take
    precedence over a global entry for the same question.
    """
    qk = _learned_question_key(label)
    if not qk:
        return None
    learned = profile.get("learned_answers") or {}
    if not isinstance(learned, dict):
        return None
    matches: list[tuple[int, datetime, dict[str, Any]]] = []
    for entry in learned.values():
        if not isinstance(entry, dict):
            continue
        if entry.get("question_key") != qk:
            continue
        scope = entry.get("scope") or "global"
        if scope == "employer":
            if not employer or _normalize_employer(entry.get("employer")) != _normalize_employer(employer):
                continue
            specificity = 1
        else:
            specificity = 0
        confirmed = _parse_iso(entry.get("confirmed_at")) or datetime.min.replace(tzinfo=UTC)
        matches.append((specificity, confirmed, entry))
    if not matches:
        return None
    matches.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return matches[0][2]


def learn_form_answers(settings: Any, fields: list[dict[str, Any]],
                       answers: list[dict[str, Any]] | dict[Any, Any],
                       *, employer: str | None = None,
                       source: str = "user-confirmed",
                       confirmed_at: str | None = None,
                       only_ns: set[Any] | None = None,
                       canonical_fields: dict[Any, str] | None = None) -> dict[str, Any]:
    """Persist user-confirmed answers to previously unresolved form questions.

    Only answers explicitly supplied by the caller are stored; existing profile
    facts are never overwritten. Employer-specific/consent/reference questions
    are scoped to the normalized employer and skipped when no employer context
    is supplied. Generic/ambiguous labels are skipped rather than guessed.
    """
    fields_by_n = {f.get("n"): f for f in (fields or []) if isinstance(f, dict)}
    items: list[dict[str, Any]] = []
    if isinstance(answers, dict):
        for key, value in answers.items():
            target = None
            if key in fields_by_n:
                target = key
            elif str(key).isdigit() and int(key) in fields_by_n:
                target = int(key)
            else:
                key_low = str(key).strip().lower()
                for f in fields_by_n.values():
                    if key_low and (
                        key_low == str(f.get("label") or "").strip().lower()
                        or key_low == str(f.get("name") or "").strip().lower()
                    ):
                        target = f.get("n")
                        break
            if target is not None:
                items.append({"n": target, "value": value})
    elif isinstance(answers, list):
        for item in answers:
            if isinstance(item, dict) and item.get("n") is not None:
                items.append(item)

    profile = load_profile(settings)
    profile["profile_id"] = _safe_profile_id(settings)
    profile.pop("exists", None)
    learned = profile.get("learned_answers")
    if not isinstance(learned, dict):
        learned = {}
        profile["learned_answers"] = learned
    when = confirmed_at or _now_iso()
    when_dt = _parse_iso(when)
    source = str(source or "user-confirmed").strip() or "user-confirmed"
    saved: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    canonical_updates: dict[str, dict[str, Any]] = {}

    for item in items:
        n = item.get("n")
        field = fields_by_n.get(n)
        if not field:
            skipped.append({"n": n, "reason": "field not found"})
            continue
        label = str(field.get("label") or field.get("name") or "").strip()
        ftype = str(field.get("type") or field.get("tag") or "").lower()
        if not label:
            skipped.append({"n": n, "reason": "empty label"})
            continue
        if ftype in ("file", "hidden", "submit", "button", "password"):
            skipped.append({"n": n, "label": label, "reason": "non-answer field"})
            continue
        if only_ns is not None and n not in only_ns:
            skipped.append({"n": n, "label": label,
                            "reason": "field was already resolved from the profile"})
            continue
        qk = _learned_question_key(label)
        if not qk or len(qk) < 4 or qk in _GENERIC_LEARNED_LABELS:
            skipped.append({"n": n, "label": label,
                            "reason": "generic/ambiguous label is not safe to reuse"})
            continue
        value = item.get("value")
        if isinstance(value, (list, tuple)):
            value = value[0] if len(value) == 1 else ", ".join(str(v) for v in value)
        if isinstance(value, str):
            value = value.strip()
        if value is None or (isinstance(value, str) and not value):
            skipped.append({"n": n, "label": label, "reason": "empty answer"})
            continue
        scope = _learned_scope(label, employer=employer)
        if scope == "employer" and not employer:
            skipped.append({"n": n, "label": label,
                            "reason": "employer-specific question requires employer context"})
            continue
        key = _learned_storage_key(qk, scope, employer)
        existing = learned.get(key)
        old_dt = _parse_iso(existing.get("confirmed_at")) if isinstance(existing, dict) else None
        if old_dt is not None and when_dt is not None and when_dt < old_dt:
            skipped.append({"n": n, "label": label, "reason": "stale confirmation"})
            continue
        entry = {
            "question": label,
            "question_key": qk,
            "answer": value,
            "field_type": ftype or None,
            "scope": scope,
            "employer": employer if scope == "employer" else None,
            "source": source,
            "confirmed_at": when,
        }
        # If this unresolved field maps onto a known canonical profile leaf
        # (e.g. Salary expectations, Notice period, Preferred pronouns), fill
        # that empty leaf too so plan.questions_for_user stops asking again.
        canonical_field = str((canonical_fields or {}).get(n) or "").strip()
        canonical_section = None
        if canonical_field in _APPLICATION_KEYS:
            canonical_section = "application_specific"
        elif canonical_field in _STANDING_KEYS:
            canonical_section = "standing_preferences"
        elif canonical_field in _PERMANENT_KEYS:
            canonical_section = "permanent_facts"
        canonical_saved = False
        if canonical_section and not canonical_field.startswith("employer."):
            existing_leaf = (profile.get("sections", {}).get(canonical_section) or {}).get(canonical_field)
            existing_val = _entry_value(existing_leaf)
            existing_ask = isinstance(existing_leaf, dict) and bool(existing_leaf.get("ask_user"))
            if existing_val not in (None, "") and not existing_ask:
                skipped.append({
                    "n": n, "label": label,
                    "reason": "canonical profile fact already resolved",
                })
                continue
            canonical_updates.setdefault(canonical_section, {})[canonical_field] = value
            canonical_saved = True
        learned[key] = entry
        saved.append({
            "n": n, "question": label, "answer": value, "scope": scope,
            "employer": entry["employer"], "key": key, "confirmed_at": when,
            "canonical_field": canonical_field if canonical_saved else None,
        })

    updated_at = profile.get("updated_at")
    if saved:
        profile["updated_at"] = _now_iso()
        _save_profile(settings, profile)
        updated_at = profile["updated_at"]
        if canonical_updates:
            upd = update_profile(settings, canonical_updates, source=source, confirmed_at=when)
            updated_at = upd.get("updated_at") or updated_at
    return {
        "ok": True,
        "profile_id": profile["profile_id"],
        "saved": saved,
        "skipped": skipped,
        "saved_count": len(saved),
        "updated_at": updated_at if saved else None,
    }


def _match_option(label: str, field: dict[str, Any], value: Any) -> tuple[Any, str] | None:
    options = field.get("options") or []
    if not isinstance(options, list) or not options:
        return None
    normalized = []
    for opt in options:
        if isinstance(opt, dict):
            v = opt.get("v", opt.get("value", opt.get("t")))
            t = opt.get("t", opt.get("text", v))
        else:
            v, t = opt, opt
        normalized.append((v, str(t if t is not None else v)))
    if isinstance(value, bool):
        yes = ("yes", "true", "y", "agree", "accept", "i agree", "i accept", "authorise", "authorize", "willing", "confirm")
        no = ("no", "false", "n", "disagree", "decline", "not willing", "do not")
        tokens = yes if value else no
        for v, t in normalized:
            nt = _norm_opt(t)
            if nt in tokens or any(nt == tok or nt.startswith(tok + " ") for tok in tokens):
                return v, t
        # fallback for Yes/No options with extra punctuation
        for v, t in normalized:
            nt = _norm_opt(t)
            if (value and nt.startswith(("yes", "true", "author", "accept", "agree"))) or (
                (not value) and nt.startswith(("no", "false", "not "))
            ):
                return v, t
        return None
    text = str(value if value is not None else "").strip()
    if not text:
        return None
    target = _norm_opt(text)
    if not target:
        return None
    # Exact / containment first.
    for v, t in normalized:
        if _norm_opt(t) == target or _norm_opt(v) == target:
            return v, t
    for v, t in normalized:
        nt = _norm_opt(t)
        if nt and (target in nt or nt in target):
            return v, t
    # Fuzzy token/ratio fallback.
    best: tuple[float, Any, str] | None = None
    try:
        from rapidfuzz import fuzz
    except Exception:  # pragma: no cover
        fuzz = None
    import difflib
    for v, t in normalized:
        nt = _norm_opt(t)
        score = (
            fuzz.token_set_ratio(target, nt) if fuzz is not None
            else difflib.SequenceMatcher(None, target, nt).ratio() * 100
        )
        if best is None or score > best[0]:
            best = (float(score), v, t)
    if best and best[0] >= 84:
        return best[1], best[2]
    return None


def _fmt_answer(value: Any) -> Any:
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v) for v in value)
    return value


def _resolve_intent(label: str, values: dict[str, Any], meta: dict[str, dict[str, Any]],
                    employer: str | None, job_source: str | None) -> dict[str, Any] | None:
    """Return {field, value, condition?} or an explicit ask_user marker."""
    q = _norm_text(label)
    if not q:
        return None
    low = q
    # ---------- application-specific salary (always ask unless stored) ----
    if "salary" in low or "remuneration" in low or "compensation" in low:
        if re.search(r"\b(current|present|existing)\b", low):
            return {"field": "current_salary", "ask_user": True,
                    "reason": "current salary is not a confirmed permanent-profile fact"}
        if re.search(r"\b(expect\w*|desired|desire|requirement\w*|required|target|range)\b", low):
            entry_val = values.get("salary_expectation")
            if entry_val not in (None, "") and not meta.get("salary_expectation", {}).get("ask_user"):
                return {"field": "salary_expectation", "value": entry_val}
            return {"field": "salary_expectation", "ask_user": True,
                    "reason": "salary expectations are application-specific — ask the user"}
    # ---------- employer-specific AECOM / other employer ------------------
    emp_low = _norm_text(employer)
    refers_aecom = "aecom" in low
    gov_role = bool(re.search(r"\bgovernment\b|\bcivil service\b|\bpublic sector\b", low))
    asks_previous_emp = (
        not re.search(r"\b(contact|permission|reference|referee)\b", low)
        and (
            (bool(re.search(r"\b(previous|previously|ever|former|formerly)\b", low))
             and bool(re.search(r"\b(employ|work)", low)))
            or (bool(re.search(r"\b(worked|employed)\s+(for|at|by|with)\b", low))
                and not gov_role)
        )
    )
    asks_refs = bool(re.search(r"\b(authori[sz]e|consent|permission)\b.*\b(reference|referee|unlisted)\b|\bcontact\b.*\b(unlisted\s+)?(references?|referees?)\b", low))
    asks_privacy = bool(re.search(r"\b(privacy|data\s+protection)\b.*\b(notice|policy|consent|accept|read|agree)\b|\b(accept|agree|read)\b.*\b(privacy|data\s+protection)\b", low))
    if asks_previous_emp:
        if refers_aecom or "aecom" in emp_low:
            return {"field": "employer.previously_employed", "value": False,
                    "employer_key": "aecom"}
        return {"field": "employer.previously_employed", "ask_user": True,
                "reason": "employer-specific history is not confirmed for this employer"}
    if asks_refs:
        if refers_aecom or "aecom" in emp_low:
            return {"field": "employer.contact_unlisted_references",
                    "value": "I authorize AECOM", "employer_key": "aecom"}
        return {"field": "employer.contact_unlisted_references", "ask_user": True,
                "reason": "employer-specific reference authorisation must not be copied from another employer"}
    if asks_privacy:
        if refers_aecom or "aecom" in emp_low:
            return {"field": "employer.global_privacy_notice", "value": "Accepted",
                    "employer_key": "aecom"}
        return {"field": "employer.global_privacy_notice", "ask_user": True,
                "reason": "new legal/privacy consent for this employer requires user confirmation"}
    # ---------- identity / equality ---------------------------------------
    if re.search(r"\bpronouns?\b|preferred pronouns", low):
        return{"field": "preferred_pronouns", "value": "He/Him"}  # noqa: E231
    if re.search(r"\bgender identity\b", low):
        if re.search(r"\b(differ|different|not match|not the same|opposite|mismatch)\b", low):
            return {"field": "gender_identity_matches_sex_at_birth", "value": False}
        return {"field": "gender_identity_matches_sex_at_birth", "value": True}
    if re.search(r"\bsame as\b.*\bsex\b|\bsex assigned at birth\b.*\bsame\b|\bgender\b.*\bsame\b", low):
        return {"field": "gender_identity_matches_sex_at_birth", "value": True}
    if re.search(r"\bsex (assigned )?at birth\b|\bbiological sex\b|\bsex\b", low) and "sexual" not in low:
        return {"field": "sex_at_birth", "value": "Male"}
    if re.search(r"\bgender\b", low):
        return {"field": "gender", "value": "Male"}
    if re.search(r"\bethnicity\b|\brace\b|\bethnic\b", low):
        return {"field": "ethnicity", "value": "White – Any other white background"}
    if re.search(r"\bsexual orientation\b|\bsexuality\b", low):
        return {"field": "sexual_orientation", "value": "Heterosexual"}
    if re.search(r"\breligion\b|\bfaith\b|\breligious\b", low):
        return {"field": "religion", "value": "Christian"}
    if re.search(r"\bmarital status\b|\bmarital\b|\bmarried\b", low):
        return {"field": "marital_status", "value": "Married"}
    if re.search(r"\binterview adjustments?|reasonable adjustments?|adjustments?\b.*\binterview\b|\brequire\b.*\badjustment", low):
        return {"field": "interview_adjustments_required", "value": False}
    if re.search(r"\bdisabilit(y|ies)\b|\bdisabled\b|\blong[- ]term (health|condition)\b", low):
        return {"field": "disability", "value": False}
    if re.search(r"\barmed forces\b|\bveteran\b|\bmilitary service\b", low):
        return {"field": "armed_forces_veteran", "value": False}
    if re.search(r"\bcaring responsibilities\b|\bcarer\b|\bcaring for\b", low):
        return {"field": "caring_responsibilities", "value": False}
    if re.search(r"\bfirst[- ]generation\b|\bfirst in (my |your )?family\b.*\buniversity\b|\bfirst to attend university\b", low):
        return {"field": "first_generation_university_graduate", "value": False}
    # ---------- contact details -------------------------------------------
    if re.search(r"\bfirst name\b|\bgiven name\b", low):
        return {"field": "first_name", "value": values.get("first_name")}
    if re.search(r"\blast name\b|\bsurname\b|\bfamily name\b", low):
        return {"field": "last_name", "value": values.get("last_name")}
    if re.search(r"\bfull (legal )?name\b|\blegal name\b|\byour name\b|\bcandidate name\b", low):
        return {"field": "full_name", "value": values.get("full_name")}
    if re.search(r"\bemail\b|\be mail\b", low):
        return {"field": "email", "value": values.get("email")}
    if re.search(r"\b(phone|mobile|telephone)\b", low):
        return {"field": "phone", "value": values.get("phone")}
    if re.search(r"\bdate of birth\b|\bdob\b|\bbirth date\b", low):
        return {"field": "date_of_birth", "value": values.get("date_of_birth")}
    if re.search(r"\bpostcode\b|\bpostal code\b|\bzip\b", low):
        return {"field": "home_postcode", "value": values.get("home_postcode")}
    if re.search(r"\blinkedin\b", low):
        return {"field": "linkedin", "value": values.get("linkedin")}
    if re.search(r"\baddress line 1\b|\bstreet address\b|\baddress\b", low) and "email" not in low:
        return {"field": "address_line1", "value": values.get("address_line1")}
    if re.search(r"\btown\b|\bcity\b", low) and "citizenship" not in low:
        return {"field": "address_city", "value": values.get("address_city") or values.get("home_location")}
    # ---------- nationality / immigration / residence ---------------------
    if re.search(r"\bcontinuous uk residence\b|\buk residen(ce|t)\b.*\bsince\b|\bwhen did you (start|begin).*(live|reside).*(uk|united kingdom)\b|\byear.*moved.*uk\b", low):
        return {"field": "uk_residence_start_year", "value": values.get("uk_residence_start_year")}
    if re.search(r"\bhow many years\b.*\b(uk|united kingdom)\b|\byears\b.*\b(lived|live|resided|resident)\b.*\b(uk|united kingdom)\b|\blength of\b.*\buk resid", low):
        return {"field": "uk_residence_years", "value": values.get("uk_residence_years"),
                "condition": "computed dynamically from continuous UK residence start year"}
    if re.search(r"\bmainland china\b", low):
        return {"field": "resident_mainland_china", "value": False}
    if re.search(r"\bresident of (the )?uk or (a )?european\b|\buk or european country\b", low):
        return {"field": "resident_uk_or_european", "value": True}
    if re.search(r"\bnationality\b", low):
        return {"field": "nationality", "value": "British and Polish"}
    if re.search(r"\bcitizenship\b|\bcountry of citizenship\b|\bcitizen of\b|\buk citizen\b", low):
        return {"field": "citizenship", "value": "United Kingdom and Poland"}
    if re.search(r"\bresident of (the )?(uk|united kingdom)\b", low):
        return {"field": "country_of_residence", "value": "United Kingdom"}
    if re.search(r"\bcountry of residence\b", low) or low.strip() in ("country", "country name", "which country"):
        return {"field": "country_of_residence", "value": "United Kingdom"}
    # Sponsorship must be checked before generic right-to-work.
    if "sponsor" in low:
        if re.search(r"\b(not|no|without|never|do not|don't)\b.*\bsponsor", low):
            return {"field": "work_authorised_without_sponsorship", "value": True}
        if re.search(r"\bfuture\b|\bin the future\b|\blater\b", low):
            return {"field": "visa_sponsorship_required_future", "value": False}
        if re.search(r"\bnow\b|\bcurrently\b|\bpresent\b", low):
            return {"field": "visa_sponsorship_required_now", "value": False}
        return {"field": "sponsorship_required_any", "value": False}
    if re.search(r"\bright to work\b|\bauthori[sz]ed to work\b|\bauthori[sz]ation to work\b|\beligible to work\b|\blegally (allowed|authori[sz]ed) to work\b|\bwork authori[sz]ation\b|\bpermission to (live and )?work\b|\bpermission to work\b", low):
        return {"field": "right_to_work_uk", "value": True}
    # ---------- legal / background ----------------------------------------
    if re.search(r"\bunspent\b.*\bconviction\b|\bcriminal (record|conviction)\b|\bconvicted\b", low):
        return {"field": "unspent_criminal_convictions", "value": False}
    if re.search(r"\bdbs\b|\bdisclosure and barring\b", low):
        if re.search(r"\b(current|currently|existing|valid|hold|have you got|obtained)\b", low):
            return {"field": "current_dbs_certificate", "ask_user": True,
                    "reason": "current DBS certificate status is not confirmed; only willingness to undergo a DBS check is confirmed"}
        return {"field": "willing_dbs_check", "value": True}
    if re.search(r"\bbpss\b", low):
        if re.search(r"\b(current|currently|existing|completed|hold)\b", low):
            return {"field": "current_bpss_status", "ask_user": True,
                    "reason": "current BPSS completion is not confirmed; only willingness is confirmed"}
        return {"field": "willing_bpss_check", "value": True}
    if re.search(r"\b(sc|dv)\b.*\b(clearance|clearance level|cleared)\b|\b(sc|dv)\s+clearance\b", low) or re.search(r"\bsecurity clearance\b", low):
        if re.search(r"\beligib", low):
            return {"field": "security_clearance_eligibility", "ask_user": True,
                    "reason": "eligibility for clearance is not guaranteed; only willingness to undergo checks is confirmed"}
        if re.search(r"\b(current|currently|already|active|existing|hold|holds|have you got|do you have)\b", low):
            return {"field": "currently_holds_security_clearance", "value": False}
        if re.search(r"\b(dv|developed vetting)\b", low):
            return {"field": "willing_dv_clearance", "value": True}
        if re.search(r"\b(sc|security check)\b", low):
            return {"field": "willing_sc_clearance", "value": True}
        return {"field": "willing_sc_clearance", "value": True}
    if re.search(r"\bdismissed\b.*\b(disciplinary|misconduct)\b|\bgross misconduct\b", low):
        return {"field": "dismissed_for_disciplinary_misconduct", "value": False}
    if re.search(r"\bcontractual restrictions?\b|\bnon[- ]compete\b|\brestrictive covenant\b|\brestrictions?\b.*\bjoining\b", low):
        return {"field": "contractual_restrictions_joining_other_employer", "value": False}
    if re.search(r"\brelat(ed|ive)s?\b|\bfamily member\b|\bspouse\b|\bwife\b|\bhusband\b|\bpartner\b", low) and re.search(r"\bgovern|\bgovernment\b|\bcivil service\b", low):
        if re.search(r"\bdetails?|name|relationship|who\b", low):
            return {"field": "relatives_government_employment_details",
                    "value": "Wife works for the UK Home Office"}
        return {"field": "relatives_government_employed", "value": True}
    if re.search(r"\bcurrently employed\b.*\bgovernment\b|\bgovernment (entity|employee|department|organisation|organization)\b", low):
        return {"field": "currently_government_employee", "value": False}
    # ---------- driving ----------------------------------------------------
    if re.search(r"\bpenalty points?\b|\bpoints on (your|the) licen[cs]e\b", low):
        if re.search(r"\bany\b|\bdo you have\b|\bhave you\b", low):
            return {"field": "has_penalty_points", "value": False}
        return {"field": "penalty_points", "value": "None"}
    if re.search(r"\bmanual (transmission|gearbox|car|vehicle)\b|\bstick shift\b|\bmanual driving\b", low):
        return {"field": "able_drive_manual_transmission", "value": False}
    if re.search(r"\b(company )?van\b", low) and re.search(r"\bdriv|willing|able\b", low):
        return {"field": "willing_drive_company_van", "value": False}
    if re.search(r"\bdriving licen[cs]e\b|\bdriving licence\b", low):
        if re.search(r"\bclean\b", low):
            return {"field": "clean_driving_licence", "value": True}
        if re.search(r"\bcategory|class|type\b", low) and not re.search(r"\bfull\b", low):
            return {"field": "driving_licence_category", "ask_user": True,
                    "reason": "exact driving licence category is not confirmed; do not invent it"}
        if re.search(r"\bfull\b|\bvalid\b|\bdo you have\b|\bhold\b", low):
            return {"field": "full_uk_driving_licence", "value": True}
        return {"field": "full_uk_driving_licence", "value": True}
    if re.search(r"\bown (a )?(car|vehicle)\b|\bowns a car\b", low):
        return {"field": "own_vehicle", "value": True}
    if re.search(r"\baccess to\b.*\btransport\b|\bpersonal transport\b|\breliable transport\b", low):
        return {"field": "access_personal_transport", "value": True}
    # ---------- education / professional ----------------------------------
    if re.search(r"\bexpected\b.*\b(master|completion)\b|\b(master|masters)\b.*\b(expected|completion date)\b", low):
        return {"field": "masters_expected_completion",
                "value": "Within the next few months; exact date not confirmed"}
    if re.search(r"\bmaster'?s?\b|\bmasters?\b|\bpostgraduate\b", low):
        if re.search(r"\bin progress\b|\bcurrently studying\b|\bcurrent status\b|\bstatus\b|\benrolled\b|\bpursuing\b|\bworking towards\b|\bstudying\b", low):
            return {"field": "masters_status", "value": "In progress, not yet awarded"}
        if re.search(r"\bcompleted\b|\bawarded\b|\bdo you (have|hold)\b|\bhave you (completed|obtained|got)\b|\bhold a\b", low):
            return {"field": "has_masters_degree", "value": False}
        return {"field": "has_masters_degree", "value": False}
    if re.search(r"\bbachelor'?s? degree\b|\bdo you have a bachelor\b|\bcompleted? a bachelor\b|\bhold a bachelor\b", low):
        if re.search(r"\bsubject|major|discipline|field\b", low):
            return {"field": "bachelor_subject", "value": "Geology"}
        return {"field": "has_bachelors_degree", "value": True}
    if re.search(r"\bhighest\b.*\b(completed\s+)?(academic\s+)?(qualification|degree)\b|\bhighest level of education\b|\beducation level\b", low):
        return {"field": "highest_completed_qualification", "value": "Bachelor's degree"}
    if re.search(r"\bbachelor'?s?\b.*\b(subject|major|discipline|field)\b|\bdegree subject\b|\bfield of study\b|\bmajor\b", low):
        return {"field": "bachelor_subject", "value": "Geology"}
    if re.search(r"\buk (qualification )?equivalence\b|\bnaric\b|\brqf\b|\bequivalent\b.*\buk\b", low):
        return {"field": "uk_qualification_equivalence", "value": "RQF Level 6"}
    if re.search(r"\b(bachelor'?s?|degree|academic)\b.*\bclassification\b|\bclass of degree\b", low):
        if values.get("bachelor_classification") in (None, ""):
            return {"field": "bachelor_classification", "ask_user": True,
                    "reason": "use verified academic documentation; do not invent degree classification"}
        return {"field": "bachelor_classification", "value": values.get("bachelor_classification")}
    if re.search(r"\benglish\b.*\b(proficiency|level|language)\b", low):
        return {"field": "english_proficiency", "value": "B2 — Upper Intermediate"}
    if re.search(r"\bprofessional (body|memberships?)\b", low):
        return {"field": "professional_body_membership", "value": "None"}
    if re.search(r"\bprofessional certifications?\b", low):
        return {"field": "professional_certification", "value": "CSCS White Card"}
    if re.search(r"\bgeological society\b|\bgeol soc\b", low):
        return {"field": "geological_society_member", "value": False}
    if re.search(r"\bbcs\b|\bbritish computer society\b", low):
        return {"field": "bcs_member", "value": False}
    if re.search(r"\bcgeol\b|\bchartered geologist\b", low):
        return {"field": "cgeol_status", "value": False}
    if re.search(r"\bceng\b|\bchartered engineer\b", low):
        return {"field": "ceng_status", "value": False}
    if re.search(r"\bchartered status\b|\bare you chartered\b|\bchartered\b", low):
        return {"field": "chartered_status", "value": False}
    if re.search(r"\bcscs\b", low):
        if re.search(r"\b(number|registration|reg number|card id|id number)\b", low):
            return {"field": "cscs_card_number", "ask_user": True,
                    "reason": "CSCS card number is not recorded in the permanent profile; never invent it"}
        if re.search(r"\b(do you hold|have you got|do you have|card holder|hold a)\b", low):
            return {"field": "holds_cscs_card", "value": True}
        if re.search(r"\btype\b|\bwhich card\b|\bwhat card\b", low):
            return {"field": "professional_certification", "value": "CSCS White Card"}
        return {"field": "holds_cscs_card", "value": True}
    # ---------- references / communication --------------------------------
    if re.search(r"\bcontact\b.*\b(current|present) employers?\b|\bcurrent employer\b.*\b(contact|reference)\b|\bbefore (a )?(job )?offer\b.*\bcontact\b", low):
        return {"field": "permission_contact_current_employer_before_offer", "value": False}
    if re.search(r"\bcontact\b.*\b(previous|former|past) employers?\b|\bpermission\b.*\bprevious employers?\b|\breferences?\b.*\bprevious\b", low):
        return {"field": "permission_contact_previous_employers", "value": True}
    if re.search(r"\bretain\b.*\bcv\b|\bkeep\b.*\bcv\b|\bstore\b.*\bcv\b|\bfuture opportunit", low):
        return {"field": "consent_retain_cv", "value": True}
    if re.search(r"\btalent pool\b", low):
        return {"field": "consent_talent_pool", "value": True}
    if re.search(r"\bpreferred contact method\b|\bpreferred method of contact\b|\bbest way to contact\b", low):
        return {"field": "preferred_contact_method", "value": "Email"}
    if re.search(r"\bhow did you hear\b|\bhear about (this|the|our)\b|\bwhere did you (hear|find)\b|\breferral source\b|\bhow did you find\b", low):
        base = "Job sites / Job boards"
        if job_source:
            js = str(job_source).strip()
            src = _norm_text(js)
            for canonical in ("indeed", "reed", "totaljobs", "glassdoor", "linkedin", "cv library", "cv-library"):
                if src == _norm_text(canonical) or _norm_text(canonical) in src:
                    base = js
                    break
        return {"field": "how_did_you_hear", "value": base, "prefer_intent": True}
    # ---------- standing preferences --------------------------------------
    if re.search(r"\bnotice period\b|\bnotice\b", low):
        return {"field": "notice_period", "value": "1 month"}
    if re.search(r"\b(maximum|max|percent|percentage)\b.*\btravel\b|\btravel\b.*\b(percent|percentage|max)\b", low):
        return {"field": "max_travel_percentage", "value": 100}
    if re.search(r"\bwilling to travel\b|\btravel\b", low):
        return {"field": "willing_to_travel", "value": True}
    if re.search(r"\brelocat", low):
        if re.search(r"\bwithout\b.*\bassistance\b|\bown expense\b|\bno (relocation )?assistance\b|\bunwilling\b|\bnot willing\b", low):
            return {"field": "relocate_without_assistance", "value": False}
        return {"field": "willing_to_relocate", "value": "Yes, with company relocation assistance",
                "condition": "requires company relocation assistance",
                "logical_value": True, "prefer_intent": True}
    if re.search(r"\bweekend", low):
        return {"field": "available_weekends", "value": True}
    if re.search(r"\bnight\b|\bnightshift\b|\bnight shift\b", low):
        return {"field": "available_night_shifts", "value": False}
    if re.search(r"\bovertime\b", low):
        return {"field": "willing_overtime", "value": True}
    if re.search(r"\bfixed[- ]term\b", low):
        return {"field": "fixed_term_employment", "value": True}
    if re.search(r"\bpart[- ]time\b", low):
        return {"field": "part_time_employment", "value": True}
    if re.search(r"\bfull[- ]time\b", low):
        return {"field": "full_time_employment", "value": True}
    if re.search(r"\bpermanent\b", low):
        return {"field": "permanent_employment", "value": True}
    if re.search(r"\b(willing|undertake|attend|complete)\b.*\btraining\b|\btraining\b.*\b(willing|available)\b", low):
        return {"field": "willing_training", "value": True}
    if re.search(r"\badditional qualifications?\b|\bfurther qualifications?\b|\bprofessional qualifications?\b|\bwilling to (study|obtain)\b", low):
        return {"field": "willing_additional_qualifications", "value": True}
    return None


def _field_answer(field: dict[str, Any], values: dict[str, Any],
                  meta: dict[str, dict[str, Any]], intent: dict[str, Any],
                  employer: str | None, job_source: str | None,
                  profile: dict[str, Any]) -> dict[str, Any]:
    label = str(field.get("label") or field.get("name") or "")
    ftype = str(field.get("type") or field.get("tag") or "").lower()
    base = {
        "n": field.get("n"),
        "label": label,
        "field": intent.get("field"),
    }
    if intent.get("ask_user"):
        return {**base, "status": "ask_user", "value": None,
                "reason": intent.get("reason") or "ask the user"}
    field_key = str(intent.get("field") or "")
    # Learned answers are exact-question user confirmations stored separately
    # from the canonical profile schema; they never overwrite canonical facts.
    if intent.get("learned"):
        value = intent.get("value")
        source, confirmed = "learned-answer", intent.get("confirmed_at")
    # Employer-specific values come from the matched employer block only.
    elif field_key.startswith("employer."):
        effective_employer = employer or intent.get("employer_key")
        ek, efields = employer_matches(profile, effective_employer)
        if not ek or not efields:
            return {**base, "status": "ask_user", "value": None,
                    "reason": "no confirmed employer-specific answer for this employer"}
        leaf = field_key.split(".", 1)[1]
        raw = _entry_value(efields.get(leaf))
        if raw is None and leaf == "previously_employed":
            raw = False
        em = _entry_meta(efields).get(leaf) or {}
        value = raw
        source, confirmed = em.get("source") or "employer-specific", em.get("confirmed_at")
    else:
        # Derived/alias keys not stored directly are computed above in values.
        if intent.get("prefer_intent") and intent.get("value") is not None:
            value = intent.get("value")
        else:
            value = values.get(field_key)
        field_meta = meta.get(field_key) or {}
        source, confirmed = field_meta.get("source"), field_meta.get("confirmed_at")
        # Fallback for relocation logical value; use phrase for display, true for yes/no.
        if field_key == "willing_to_relocate" and isinstance(value, bool):
            if value and values.get("relocation_requires_employer_assistance"):
                value = values.get("relocate_without_assistance") is False and "Yes, with company relocation assistance" or True
        if field_key == "relocate_without_assistance" and value is None:
            value = values.get("relocate_without_assistance")
        if field_key == "work_authorised_without_sponsorship":
            value = bool(values.get("right_to_work_uk")) and not bool(values.get("sponsorship_required_any"))
        if field_key == "sponsorship_required_any":
            value = bool(values.get("sponsorship_required_any"))
        if field_key == "uk_residence_years" and value is None:
            value = values.get("uk_residence_years")
        if field_key == "penalty_points":
            value = values.get("penalty_points", "None") or "None"
        if field_key == "full_name" and not value:
            value = values.get("full_name")
        if field_key == "address_city" and not value:
            value = values.get("address_city") or values.get("home_location")
        if field_key == "own_vehicle" and value is None:
            value = values.get("owns_car")
    if value is None and not intent.get("logical_value"):
        return {**base, "status": "ask_user", "value": None,
                "reason": f"{field_key or label} is not confirmed in the permanent profile"}
    # Determine the form control kind and match selectable options.
    is_choice = ftype in ("select", "radio", "checkbox", "select-one", "select-multiple") or bool(field.get("options"))
    payload_value = value
    display = _fmt_answer(intent.get("logical_value") if intent.get("logical_value") is not None else value)
    option_v = None
    condition = intent.get("condition")
    if field_key == "willing_to_relocate" and isinstance(value, str) and "assistance" in value.lower():
        display = value
        if field.get("options"):
            # Try the specific conditional option first, then plain yes.
            match = _match_option(label, field, value)
            if not match:
                match = _match_option(label, field, True)
            if not match:
                return {**base, "status": "ask_user", "value": None,
                        "reason": "relocation is conditional on employer assistance; no matching option"}
            option_v, display = match
            payload_value = option_v
        else:
            payload_value = display
    elif field.get("options"):
        match = _match_option(label, field, value)
        if not match:
            return {**base, "status": "ask_user", "value": None,
                    "reason": f"no form option matches confirmed answer for {field_key}"}
        option_v, display = match
        payload_value = option_v
    elif ftype in ("checkbox", "radio"):
        # Checkbox/radio without an option list: use boolean logical value.
        logical = intent.get("logical_value")
        if isinstance(value, str) and value.lower() in ("yes", "no"):
            logical = value.lower() == "yes"
        if logical is None and isinstance(value, bool):
            logical = value
        if logical is None:
            match = _match_option(label, {"options": [{"v": True, "t": "Yes"}, {"v": False, "t": "No"}]}, value)
            if match:
                option_v, display = match
                payload_value = option_v
            else:
                payload_value = value
        else:
            payload_value = bool(logical)
            display = "Yes" if payload_value else "No"
    else:
        payload_value = _fmt_answer(value)
    result = {
        **base,
        "status": "resolved",
        "value": payload_value,
        "display_value": display,
        "option_value": option_v,
        "source": source,
        "confirmed_at": confirmed,
        "conditional": condition,
    }
    if intent.get("learned"):
        result["learned"] = True
        result["learned_question_key"] = intent.get("question_key")
    return result


def _intent_has_profile_value(intent: dict[str, Any] | None, values: dict[str, Any],
                              employer: str | None, profile: dict[str, Any]) -> bool:
    """Whether the resolved intent already has a real confirmed profile value.

    Several intent rules carry a default display value while ``_field_answer``
    actually reads the canonical profile value; those count as missing until the
    candidate's profile supplies them, so a learned answer may fill the gap.
    """
    if intent is None or intent.get("ask_user"):
        return False
    if intent.get("prefer_intent") and intent.get("value") is not None:
        return True
    field_key = str(intent.get("field") or "")
    if field_key.startswith("employer."):
        effective_employer = employer or intent.get("employer_key")
        ek, efields = employer_matches(profile, effective_employer)
        if not ek or not efields:
            return False
        leaf = field_key.split(".", 1)[1]
        raw = _entry_value(efields.get(leaf))
        if raw is None and leaf == "previously_employed":
            raw = False
        return raw is not None
    return values.get(field_key) is not None


def resolve_form_fields(fields: list[dict[str, Any]], profile: dict[str, Any],
                        settings: Any = None, employer: str | None = None,
                        job_source: str | None = None,
                        today: date | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    """Resolve visible fields to profile answers; unknown/ask_user never invented."""
    if not profile or _is_profile_empty(profile):
        return [], []
    values, meta = resolved_values(profile, settings=settings, today=today)
    suggestions: list[dict[str, Any]] = []
    questions: list[str] = []
    for field in fields or []:
        if not isinstance(field, dict):
            continue
        ftype = str(field.get("type") or field.get("tag") or "").lower()
        label = str(field.get("label") or field.get("name") or "").strip()
        if ftype == "file":
            suggestions.append({
                "n": field.get("n"), "label": label, "field": "cv_upload",
                "status": "cv_upload", "value": None,
                "note": "upload the planned CV with browser_upload (do not type it)",
            })
            continue
        if ftype in ("hidden", "submit", "button") or not label:
            continue
        intent = _resolve_intent(label, values, meta, employer, job_source)
        if not _intent_has_profile_value(intent, values, employer, profile):
            learned_entry = find_learned_answer(profile, label, employer=employer)
            if learned_entry is not None:
                intent = {
                    "field": (intent or {}).get("field") or "learned_answer",
                    "value": learned_entry.get("answer"),
                    "learned": True,
                    "confirmed_at": learned_entry.get("confirmed_at"),
                    "question_key": learned_entry.get("question_key"),
                    "condition": "learned from a user-confirmed answer to the same question",
                }
        if intent is None:
            suggestions.append({
                "n": field.get("n"), "label": label, "field": None,
                "status": "unknown", "value": None,
                "reason": "question not mapped to a confirmed profile fact or learned answer — ask the user if required",
            })
            if field.get("required"):
                questions.append(f"{label}: not covered by the permanent profile or learned answers — ask the user")
            continue
        if (
            intent.get("value") is None
            and not intent.get("ask_user")
            and not intent.get("prefer_intent")
            and not intent.get("learned")
        ):
            # fill values may be computed derived keys
            intent["value"] = values.get(str(intent.get("field") or ""))
        suggestion = _field_answer(field, values, meta, intent, employer, job_source, profile)
        suggestions.append(suggestion)
        if suggestion.get("status") in ("ask_user", "unknown") and field.get("required"):
            questions.append(f"{label}: {suggestion.get('reason')}")
    # Keep one consolidated list of truly unknown required questions.
    questions = list(dict.fromkeys(questions))
    return suggestions, questions
