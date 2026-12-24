"""Submission confirmation validation (v0.3.1).

Separates the portal's result from the local application record:
- submitted only with explicit user permission + unambiguous positive portal
  confirmation + matching employer/role/actual CV;
- ambiguous/timeout/empty confirmation -> pending_verification (never submitted);
- negative portal result -> failed;
- wrong employer/title/requisition/CV or foreign confirmation -> refused;
- idempotency key prevents double records and keeps the original submitted_at.
"""
from __future__ import annotations

import re
from pathlib import PurePath
from typing import Any

from rapidfuzz import fuzz

from . import persistence as db
from .dedup import _companies_match, normalize_company_identity

POSITIVE_RE = re.compile(
    r"(application\s+(?:has been\s+|was\s+|is\s+|successfully\s+)?"
    r"(?:submitted|received|sent|complete[d]?|accepted)|"
    r"your\s+application\s+(?:has\s+been|was|is)\s+(?:submitted|received|sent|complete)|"
    r"thank\s+you\s+for\s+your\s+application|"
    r"successfully\s+(?:submitted|applied)|"
    r"almost\s+done[^.]{0,120}submitted|"
    r"application\s+reference\s*(?:number|:|#)|"
    r"confirmation\s+(?:received|number|id))",
    re.I,
)
NEGATIVE_RE = re.compile(
    r"\b(failed|failure|not\s+(?:submitted|received|sent|complete[d]?)|"
    r"try\s+again|timed?\s*out|timeout|session\s+expired|invalid|"
    r"unsuccessful|declined|rejected|captcha|unknown\s+status|error\s+occurred|"
    r"error\s+submitting)\b",
    re.I,
)


def classify_confirmation(text: str | None, portal_status: str | None = None) -> str:
    """Return 'positive' | 'negative' | 'ambiguous' | 'unknown'."""
    ps = (portal_status or "").strip().lower()
    if ps in ("failed", "error", "rejected", "declined", "invalid"):
        return "negative"
    if ps in ("submitted", "success", "completed", "complete"):
        # portal_status alone is not enough without text unless clearly flagged
        pass
    t = (text or "").strip()
    if not t:
        return "unknown"
    pos = bool(POSITIVE_RE.search(t))
    neg = bool(NEGATIVE_RE.search(t))
    if pos and neg:
        return "ambiguous"
    if pos:
        return "positive"
    if neg:
        return "negative"
    return "unknown"


def _norm_ident(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def _norm_stem(filename: str | None) -> str:
    name = PurePath(filename or "").name.lower()
    return re.sub(r"[^a-z0-9]+", "", PurePath(name).stem)


def filenames_match(stored: str | None, actual: str | None) -> bool:
    """Match portal-displayed CV filename to local CV (truncation/PDF allowed).

    Accepts exact match, DOCX->PDF conversion (same stem), or a truncated
    display name with a meaningful shared prefix (>=16 chars). Rejects
    clearly different documents (e.g. cover letter vs CV, another CV name).
    """
    if not stored or not actual:
        return False
    ns, na = _norm_stem(stored), _norm_stem(actual)
    if not ns or not na:
        return False
    if ns == na:
        return True
    short, long_ = sorted((ns, na), key=len)
    if len(short) >= 16 and long_.startswith(short):
        return True
    # Reed/portal truncation keeps the beginning: compare normalized display
    # prefix (>= 18 chars) and avoid short generic names.
    if len(short) >= 18 and fuzz.ratio(ns[:42], na[:42]) >= 96.0:
        return True
    return False


def titles_match(expected: str | None, confirmed: str | None) -> bool:
    if not expected or not confirmed:
        return False
    ne, nc = re.sub(r"\s+", " ", expected).strip().lower(), re.sub(r"\s+", " ", confirmed).strip().lower()
    if ne == nc or ne in nc or nc in ne:
        return True
    return fuzz.token_set_ratio(ne, nc) >= 88.0 and not (
        bool(re.search(r"\b(graduate|junior|senior|lead|principal)\b", ne))
        and not re.search(r"\b(graduate|junior|senior|lead|principal)\b", nc)
    )


async def resolve_actual_cv(
    conn,
    actual_cv_id: str | None,
    actual_cv_filename: str | None,
    *,
    allow_inactive: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Validate actual submitted CV identity. Returns (cv, error)."""
    async def _meta(doc: dict[str, Any], filename: str) -> dict[str, Any]:
        state = await db.get_cv_sync_state_by_filename(conn, doc["filename"])
        version = (state or {}).get("drive_version") or doc.get("sha256")
        return {
            "id": doc["id"],
            "filename": filename,
            "stored_filename": doc["filename"],
            "sha256": doc.get("sha256"),
            "version": version,
            "drive_file_id": (state or {}).get("drive_file_id"),
            "is_active": int(doc.get("is_active") if doc.get("is_active") is not None else 1) == 1,
        }

    if actual_cv_id:
        doc = await db.get_cv(conn, actual_cv_id)
        if not doc:
            return None, {"code": "unknown_actual_cv_id", "error": f"unknown actual_cv_id {actual_cv_id}"}
        if (doc.get("doc_type") or "cv") != "cv":
            return None, {
                "code": "not_a_cv",
                "error": f"actual document {doc['filename']} is '{doc.get('doc_type')}', not a CV",
            }
        is_active = int(doc.get("is_active") if doc.get("is_active") is not None else 1) == 1
        if not is_active and not allow_inactive:
            return None, {
                "code": "inactive_actual_cv",
                "error": (
                    f"actual CV {doc['filename']} is archived/inactive and cannot be used "
                    "for a new application"
                ),
            }
        if actual_cv_filename and not filenames_match(doc["filename"], actual_cv_filename):
            return None, {
                "code": "actual_cv_mismatch",
                "error": (
                    f"actual_cv_filename {actual_cv_filename!r} does not match "
                    f"CV {doc['filename']!r} (actual_cv_id={doc['id']})"
                ),
                "cv": {"id": doc["id"], "filename": doc["filename"]},
            }
        return await _meta(doc, actual_cv_filename or doc["filename"]), None
    if actual_cv_filename:
        docs = await db.list_cvs(conn, include_non_cv=False, include_inactive=allow_inactive)
        matches = [d for d in docs if filenames_match(d.get("filename"), actual_cv_filename)]
        if len(matches) == 1:
            doc = matches[0]
            return await _meta(doc, actual_cv_filename), None
        if len(matches) > 1:
            return None, {
                "code": "ambiguous_actual_cv",
                "error": f"actual_cv_filename {actual_cv_filename!r} matches multiple CVs; pass actual_cv_id",
            }
        return None, {
            "code": "unknown_actual_cv",
            "error": f"actual_cv_filename {actual_cv_filename!r} does not match any indexed CV",
        }
    return None, {
        "code": "actual_cv_required",
        "error": (
            "pass the verified actual submitted document: actual_cv_id and/or "
            "actual_cv_filename from the confirmation/receipt screen"
        ),
    }


async def validate_submission(
    conn,
    app: dict[str, Any],
    job: dict[str, Any],
    *,
    user_confirmed: bool,
    confirmation_text: str | None,
    confirmation_url: str | None,
    confirmed_employer: str | None,
    confirmed_job_title: str | None,
    confirmed_requisition_id: str | None,
    actual_cv_id: str | None,
    actual_cv_filename: str | None,
    portal_status: str | None,
    allow_inactive: bool = False,
) -> dict[str, Any]:
    """Validate a `submitted` recording attempt; return decision dict."""
    if user_confirmed is not True:
        return {
            "decision": "refused",
            "code": "explicit_permission_required",
            "error": (
                "Explicit user permission for THIS specific vacancy is required before "
                "recording a submission (pass user_confirmed=true only after the user selected "
                "and approved this exact role)."
            ),
        }
    cv, cv_err = await resolve_actual_cv(
        conn, actual_cv_id, actual_cv_filename, allow_inactive=allow_inactive
    )
    if cv_err:
        return {"decision": "refused", **cv_err}

    cls = classify_confirmation(confirmation_text, portal_status)
    if cls == "negative":
        return {
            "decision": "failed",
            "code": "portal_reported_failure",
            "error": "Portal response reports failure/error — do not mark submitted; inspect the portal and retry only via the official flow",
            "confirmation_class": cls,
            "actual_cv": cv,
        }
    if cls != "positive":
        return {
            "decision": "pending_verification",
            "code": "confirmation_not_positive",
            "confirmation_class": cls,
            "error": (
                "Confirmation text is missing, ambiguous or not a clear success message "
                f"(class={cls}) — record as pending_verification and verify on the portal/email; "
                "NEVER resubmit or mark submitted."
            ),
            "actual_cv": cv,
        }

    # Identity checks on the final confirmation screen.
    if not confirmed_employer:
        return {
            "decision": "refused",
            "code": "missing_confirmed_employer",
            "error": "Pass confirmed_employer from the final confirmation/receipt screen",
        }
    if not confirmed_job_title:
        return {
            "decision": "refused",
            "code": "missing_confirmed_job_title",
            "error": "Pass confirmed_job_title from the final confirmation/receipt screen",
        }
    job_company = job.get("company")
    if not (
        _companies_match(job_company, confirmed_employer)
        or normalize_company_identity(job_company) == normalize_company_identity(confirmed_employer)
    ):
        return {
            "decision": "refused",
            "code": "confirmation_employer_mismatch",
            "error": (
                f"Confirmed employer {confirmed_employer!r} does not match the application job "
                f"employer {job_company!r} — refusing to mark submitted (possible foreign/wrong confirmation)."
            ),
        }
    if not titles_match(job.get("title"), confirmed_job_title):
        return {
            "decision": "refused",
            "code": "confirmation_title_mismatch",
            "error": (
                f"Confirmed role {confirmed_job_title!r} does not match the application job "
                f"title {job.get('title')!r} — refusing to mark submitted."
            ),
        }
    stored_req = None
    try:
        import json

        ev = json.loads(app.get("evidence") or "{}")
        stored_req = ev.get("requisition") or ev.get("confirmed_requisition_id")
    except Exception:  # noqa: BLE001
        stored_req = None
    if confirmed_requisition_id and stored_req:
        if _norm_ident(confirmed_requisition_id) != _norm_ident(str(stored_req)):
            return {
                "decision": "refused",
                "code": "confirmation_requisition_mismatch",
                "error": (
                    f"Confirmed requisition {confirmed_requisition_id!r} does not match stored "
                    f"requisition {stored_req!r} for this application."
                ),
            }
    return {
        "decision": "submitted",
        "code": "ok",
        "confirmation_class": cls,
        "actual_cv": cv,
        "confirmation": {
            "text": (confirmation_text or "")[:600],
            "url": confirmation_url,
            "employer": confirmed_employer,
            "job_title": confirmed_job_title,
            "requisition": confirmed_requisition_id,
            "portal_status": portal_status,
        },
    }
