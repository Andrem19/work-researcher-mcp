"""Stage 2 card 02 local migration: separate mis-merged vacancies, restore
verified fields, preserve all applications/evidence.

Usage:
  python scripts/migrate_stage2_card02.py --db data/work_researcher.db --dry-run
  python scripts/migrate_stage2_card02.py --db data/work_researcher.db --apply --backup-dir data/backups
  python scripts/migrate_stage2_card02.py --db data/work_researcher.db --rollback <backup.db>

The migration is deterministic and idempotent: a second dry-run reports zero
changes. `--apply` first creates a consistent SQLite backup, then runs every
change in ONE IMMEDIATE transaction and verifies quick_check / foreign keys /
application invariants before commit; any error rolls the transaction back.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sqlite3
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from work_researcher import geo, requirements, seller, training  # noqa: E402
from work_researcher.config import Settings, load_settings  # noqa: E402
from work_researcher.dedup import _url_key, extract_external_identity  # noqa: E402
from work_researcher.domain import JobCard  # noqa: E402
from work_researcher.textutils import job_hash, parse_dt, parse_salary  # noqa: E402

# ---------------------------------------------------------------- constants ----
HARDGATE_HASH = "b5bcbfec43dbf4aa"
HARDGATE_JOB_ID = "job_b5bcbfec43dbf4aa"
IGE_GRAD_JK = "b47eeb76b671876c"
IGE_GRAD_TITLE = "Graduate Geo-Environmental Engineer"
IGE_GRAD_COMPANY = "IGE Consulting"
IGE_GRAD_LOCATION = "Manchester M2"
IGE_GRAD_SALARY_RAW = "£26,000 - £30,000 a year"
IGE_GRAD_HASH = job_hash(IGE_GRAD_TITLE, IGE_GRAD_COMPANY, IGE_GRAD_LOCATION, 26000.0)
IGE_GRAD_DESC = (
    "GRADUATE TO 2 YEAR EXPERIENCE. Opportunity for a confident individual looking "
    "to kick-start their career in the geo-environmental industry. Duties: "
    "co-ordination, supervision and management of ground investigations including "
    "Phase 1 desk studies, Phase 2 intrusive investigations, monitoring and "
    "remediation works; recording fieldwork data; preparing client reports "
    "including environmental risk assessments, remedial recommendations, "
    "foundation recommendations and coal mining risk assessments. Minimum "
    "qualifications: First degree in Geology or related subject; full clean "
    "driving licence; based within an easily commutable distance to Manchester "
    "City Centre office. Permanent, full-time, £26,000-£30,000 per year. Benefits "
    "include work from home, casual dress, company events, cycle to work."
)
HARDGATE_ORIG_DESC_EXCERPT = (
    "Graduate Geo-Environmental Engineer Liverpool £28-36k DOE Our award-winning "
    "multi-disciplinary engineering consultancy client is seeking to expand their "
    "Geo team by recruiting a Graduate Geo-Environmental Engineer. With decades of "
    "experienc"
)

AECOM_SENIOR_HASH = "3b57586078e515d3"
AECOM_JOB_ID = "job_3b57586078e515d3"
AECOM_JK = "8e48dceb662e7652"
AECOM_EG_TITLE = "Engineering Geologist"
AECOM_EG_COMPANY = "AECOM"
AECOM_EG_LOCATION = "Manchester, Greater Manchester"
AECOM_EG_HASH = job_hash(AECOM_EG_TITLE, AECOM_EG_COMPANY, AECOM_EG_LOCATION, None)
AECOM_EG_DESC = (
    "We are seeking a Engineering Geologist to join AECOM Ground Engineering team "
    "in Manchester. Plan and supervise ground investigations (scoping, method "
    "statements, logistics, permits); undertake soil/rock logging to BS 5930 and "
    "EC7; manage sampling, in-situ testing and groundwater monitoring; prepare "
    "factual and interpretive reports. Qualifications: Degree in Geology/Engineering "
    "Geology/Earth Sciences (MSc preferred or equivalent experience); progress "
    "toward CGeol/CEng; working knowledge of UK investigation standards (BS 5930, "
    "EC7, CDM); experience preparing desk studies, supervising site works and "
    "authoring factual/interpretive reports; data skills (AGS, OpenGround/gINT/"
    "HoleBASE); full UK driving licence and willingness to travel for site work. "
    "Hybrid working model."
)
AECOM_SENIOR_ORIG_DESC_EXCERPT = (
    "Company Description Work with Us. Change the World. At AECOM, we're delivering "
    "a better world. Whether improving your commute, keeping the lights on, "
    "providing access to clean water, or transforming skylines, our work helps "
    "people and commu"
)

TETRA_OLD_HASH = "1f842bb287c12cbc"
TETRA_OLD_JOB_ID = "job_1f842bb287c12cbc"
TETRA_NEW_HASH = "3946b1b3df746856"
TETRA_NEW_JOB_ID = "job_3946b1b3df746856"
TETRA_ADZUNA_ID = "5990058914"

GROUNDSOLVE_HASH = "ced36f5dc1a1c581"
GROUNDSOLVE_JOB_ID = "job_ced36f5dc1a1c581"
GROUNDSOLVE_LOCATION = "Queensferry, Flintshire CH5 2TB"
GROUNDSOLVE_SALARY_RAW = "£34,000 - £39,000 a year"
GROUNDSOLVE_APP_ID = "app_6c6912a635bb"

IGE3Y_HASH = "4430ddf25419418a"
IGE3Y_JOB_ID = "job_4430ddf25419418a"
IGE3Y_LOCATION = "Manchester M2"
IGE3Y_SALARY_RAW = "£33,000 - £40,000 a year"

_SALARY_PLACEHOLDERS = ("not disclosed", "competitive", "unspecified", "negotiable", "unknown")
_POLLUTED_KEYS = (
    "external_identity", "canonical_url_key", "observed_at", "received_at",
    "reported_observed_at", "observed_at_future_ignored", "discovered_via",
    "provenance", "work_mode", "work_mode_source", "distance_miles",
    "distance_type", "office_days_per_week", "expenses_paid", "location_status",
    "location_reason", "posted_by", "posted_by_reason", "posted_by_confidence",
    "training_offer", "training_reason", "requirements_status",
    "requirements_unmet",
)
_LISTED_TARGETS = (
    HARDGATE_HASH, IGE_GRAD_HASH, AECOM_SENIOR_HASH, AECOM_EG_HASH,
    TETRA_OLD_HASH, TETRA_NEW_HASH, GROUNDSOLVE_HASH, IGE3Y_HASH,
)


def _now() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds")


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return bool(row)


def _job(conn: sqlite3.Connection, *, job_id: str | None = None,
         content_hash: str | None = None) -> dict[str, Any] | None:
    if job_id:
        row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    else:
        row = conn.execute("SELECT * FROM jobs WHERE content_hash=?", (content_hash,)).fetchone()
    return dict(row) if row else None


def _parse_extra(row: dict[str, Any] | None) -> dict[str, Any]:
    if not row:
        return {}
    try:
        data = json.loads(row.get("extra") or "{}")
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def _apps_signature(conn: sqlite3.Connection) -> dict[str, Any]:
    prev_factory = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        apps = [dict(r) for r in conn.execute("SELECT * FROM applications ORDER BY id").fetchall()]
        idents = []
        if _table_exists(conn, "application_identities"):
            idents = [dict(r) for r in conn.execute(
                "SELECT * FROM application_identities ORDER BY id"
            ).fetchall()]
    finally:
        conn.row_factory = prev_factory
    payload = json.dumps({"applications": apps, "identities": idents},
                         ensure_ascii=False, sort_keys=True, default=str)
    return {
        "applications": len(apps),
        "identities": len(idents),
        "submitted": sum(1 for a in apps if a.get("status") == "submitted"),
        "sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
    }


def _integrity(conn: sqlite3.Connection) -> dict[str, Any]:
    quick = conn.execute("PRAGMA quick_check").fetchone()[0]
    fk = len(conn.execute("PRAGMA foreign_key_check").fetchall())
    counts = {}
    for tbl in ("jobs", "applications", "searches", "cvs", "observations",
                "job_sources", "job_source_urls"):
        if _table_exists(conn, tbl):
            counts[tbl] = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
    return {"quick_check": quick, "foreign_key_violations": fk, "counts": counts}


def _cached_latlon(conn: sqlite3.Connection, place: str | None) -> tuple[float, float] | None:
    if not place:
        return None
    p = re.sub(r"\s+", " ", str(place)).strip().lower()
    if not p:
        return None
    rows = conn.execute(
        "SELECT place, lat, lon FROM locations WHERE lat IS NOT NULL AND lon IS NOT NULL"
    ).fetchall()
    candidates = [tuple(r) for r in rows]
    exact = [c for c in candidates if str(c[0]).lower() == p]
    if exact:
        return float(exact[0][1]), float(exact[0][2])
    cleaned = re.sub(r"\s*\([^)]*\)", "", p).strip()
    exact_clean = [c for c in candidates if str(c[0]).lower() == cleaned]
    if exact_clean:
        return float(exact_clean[0][1]), float(exact_clean[0][2])
    m = re.search(r"\b([a-z]{1,2}\d[a-z\d]?\s*\d[a-z]{2})\b", p, re.I)
    if m:
        pc = re.sub(r"\s+", " ", m.group(1)).strip().lower()
        hit = [c for c in candidates if pc in str(c[0]).lower()]
        if hit:
            hit.sort(key=lambda c: len(str(c[0])))
            return float(hit[0][1]), float(hit[0][2])
    first = re.split(r"[,\s]+", cleaned)[0]
    if len(first) >= 4:
        hit = [c for c in candidates if str(c[0]).lower().startswith(first)]
        if hit:
            hit.sort(key=lambda c: len(str(c[0])))
            return float(hit[0][1]), float(hit[0][2])
    return None


def _home_context(conn: sqlite3.Connection, settings: Settings) -> dict[str, Any]:
    home_loc = settings.applicant.get("home_location") or "Blackpool"
    pc = settings.applicant.get("home_postcode") or ""
    home_geo = _cached_latlon(conn, pc) or _cached_latlon(conn, home_loc)
    return {
        "home_lat": home_geo[0] if home_geo else None,
        "home_lon": home_geo[1] if home_geo else None,
        "home_location": home_loc,
        "max_commute_miles": int(settings.applicant.get("max_commute_miles", 40)),
        "daily_commute_miles": int(settings.daily_commute_miles),
        "occasional_commute_miles": int(settings.occasional_commute_miles),
        "willing_to_relocate": bool(settings.applicant.get("willing_to_relocate")),
        "relocate_areas": list(settings.applicant.get("relocate_areas") or []),
        "location_policy": "auto",
        "field_min_salary": settings.applicant.get("field_min_salary"),
        "field_requires_expenses": bool(settings.applicant.get("field_requires_expenses", False)),
    }


def _pinned_cv_text(conn: sqlite3.Connection, job_id: str | None) -> str | None:
    if not job_id:
        return None
    try:
        rows = conn.execute(
            """SELECT s.params, s.stats FROM search_results sr
               JOIN searches s ON s.id = sr.search_id
               WHERE sr.job_id=? ORDER BY s.created_at DESC LIMIT 5""",
            (job_id,),
        ).fetchall()
    except sqlite3.Error:
        return None
    for row in rows:
        try:
            sp = json.loads(row[0] or "{}")
            st = json.loads(row[1] or "{}")
        except (TypeError, ValueError):
            continue
        pin = st.get("cv_pinning") if isinstance(st, dict) else {}
        cid = (pin or {}).get("cv_id") or (sp or {}).get("cv_id")
        if not cid:
            continue
        cv = conn.execute("SELECT full_text FROM cvs WHERE id=?", (cid,)).fetchone()
        if cv and cv[0]:
            return str(cv[0])
    return None


def _salary_source_for(raw: str | None) -> str | None:
    if not raw:
        return None
    low = raw.strip().lower()
    if any(low == p or low.startswith(p + " ") for p in _SALARY_PLACEHOLDERS):
        return None
    if not re.search(r"\d", raw):
        return None
    if "estimate" in low or "predicted" in low:
        return "aggregator_estimate"
    return "advertised"


def _recompute_extra(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    title: str | None,
    company: str | None,
    location_text: str | None,
    salary_raw: str | None,
    salary_min: float | None,
    salary_max: float | None,
    description: str | None,
    url: str | None,
    base_extra: dict[str, Any],
    explicit_work_mode: str | None = None,
    cv_text: str | None = None,
    keep_requirements: bool = False,
    old_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    extra = dict(base_extra)
    if explicit_work_mode in ("remote", "hybrid", "on_site", "field"):
        wm = explicit_work_mode
        extra["work_mode_source"] = "observed_payload"
    else:
        wm = geo.classify_work_mode(title, description)
        if wm:
            extra["work_mode_source"] = "classified"
        else:
            extra.pop("work_mode_source", None)
    lat, lon = extra.get("latitude"), extra.get("longitude")
    if lat is None or lon is None:
        cached = _cached_latlon(conn, location_text)
        if cached:
            lat, lon = cached
    office_days = geo.extract_office_days(description)
    expenses = geo.has_paid_expenses(description)
    ev = geo.evaluate_location(
        work_mode=wm,
        job_lat=lat,
        job_lon=lon,
        job_location=location_text,
        salary_min=salary_min,
        salary_max=salary_max,
        salary_source=extra.get("salary_source"),
        office_days_per_week=office_days,
        expenses_paid=expenses,
        **_home_context(conn, settings),
    )
    extra.update({
        "work_mode": ev.get("work_mode"),
        "distance_miles": ev.get("distance_miles"),
        "distance_type": ev.get("distance_type"),
        "office_days_per_week": ev.get("office_days_per_week"),
        "expenses_paid": ev.get("expenses_paid"),
        "location_status": ev.get("location_status"),
        "location_reason": ev.get("reason"),
    })
    if ev.get("work_mode") is None:
        extra.pop("work_mode", None)
    if not extra.get("work_mode_source"):
        extra.pop("work_mode_source", None)
    pb, pb_reason, pb_conf = seller.classify_detailed(company, description, None, url)
    extra["posted_by"] = pb
    extra["posted_by_reason"] = pb_reason
    extra["posted_by_confidence"] = pb_conf
    is_training, t_reason = training.classify(
        JobCard(source="migration", title=title, company=company, description=description, url=url)
    )
    if is_training:
        extra["training_offer"] = True
        extra["training_reason"] = t_reason
    else:
        extra.pop("training_offer", None)
        extra.pop("training_reason", None)
    src = _salary_source_for(salary_raw)
    if src and not extra.get("salary_source"):
        extra["salary_source"] = src
    if cv_text is not None:
        reqs = requirements.extract_requirements(description)
        match = requirements.match_requirements(reqs, cv_text)
        extra["requirements_status"] = match["status"]
        extra["requirements_unmet"] = [r["value"] for r in match.get("unmet") or []]
    elif not keep_requirements and old_extra is not None:
        extra["requirements_status"] = old_extra.get("requirements_status") or "unknown"
        extra["requirements_unmet"] = list(old_extra.get("requirements_unmet") or [])
    elif not keep_requirements:
        extra["requirements_status"] = "unknown"
        extra["requirements_unmet"] = []
    elif old_extra is not None:
        extra["requirements_status"] = old_extra.get("requirements_status") or "unknown"
        extra["requirements_unmet"] = list(old_extra.get("requirements_unmet") or [])
    return extra


def _base_provider_extra(old_extra: dict[str, Any], *, keep_observed: bool | None = None) -> dict[str, Any]:
    keep = ("category", "salary_source", "salary_is_predicted", "latitude", "longitude")
    base = {k: old_extra[k] for k in keep if k in old_extra}
    if keep_observed is not None:
        if keep_observed:
            base["observed"] = True
        else:
            base.pop("observed", None)
    elif "observed" in old_extra:
        base["observed"] = old_extra["observed"]
    return base


def _fix_future_observed(extra: dict[str, Any], receipt_iso: str) -> bool:
    raw = extra.get("observed_at")
    if not raw:
        return False
    try:
        od = parse_dt(str(raw))
        rd = parse_dt(receipt_iso)
    except Exception:  # noqa: BLE001
        return False
    if od is None or rd is None:
        return False
    if od.tzinfo is None:
        od = od.replace(tzinfo=UTC)
    if rd.tzinfo is None:
        rd = rd.replace(tzinfo=UTC)
    if od > rd:
        extra["observed_at"] = receipt_iso
        extra["received_at"] = receipt_iso
        extra["observed_at_future_ignored"] = True
        return True
    return False


def _insert_job(conn: sqlite3.Connection, row: dict[str, Any]) -> None:
    cols = (
        "id", "content_hash", "first_seen", "last_seen", "source", "source_job_id",
        "url", "apply_url", "title", "company", "location_text", "salary_raw",
        "salary_min", "salary_max", "salary_period", "contract_type",
        "work_from_home", "description", "posted_at", "fetched_at", "latitude",
        "longitude", "extra",
    )
    values = []
    for c in cols:
        v = row.get(c)
        if c == "extra" and isinstance(v, dict):
            v = json.dumps(v, ensure_ascii=False, default=str)
        if c == "work_from_home" and v is not None:
            v = 1 if v else 0
        values.append(v)
    conn.execute(
        f"INSERT INTO jobs ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
        values,
    )


def _update_job(conn: sqlite3.Connection, jid: str, **fields: Any) -> None:
    if not fields:
        return
    sets, args = [], []
    for k, v in fields.items():
        if k == "extra" and isinstance(v, dict):
            v = json.dumps(v, ensure_ascii=False, default=str)
        sets.append(f"{k}=?")
        args.append(v)
    args.append(jid)
    conn.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE id=?", args)


def _insert_source(conn: sqlite3.Connection, *, content_hash: str, source: str,
                   url: str, source_job_id: str | None, discovered_via: str,
                   first_seen: str, last_seen: str) -> None:
    uk = _url_key(url) or f"no_url::{source_job_id or content_hash}"
    conn.execute(
        """INSERT OR REPLACE INTO job_sources
               (content_hash, source, source_url, first_seen, last_seen)
           VALUES (?,?,?,?,?)""",
        (content_hash, source, url, first_seen, last_seen),
    )
    conn.execute(
        """INSERT OR REPLACE INTO job_source_urls
               (content_hash, source, source_url_key, source_url, source_job_id,
                discovered_via, first_seen, last_seen)
           VALUES (?,?,?,?,?,?,?,?)""",
        (content_hash, source, uk, url, source_job_id, discovered_via, first_seen, last_seen),
    )


def _mutate(conn: sqlite3.Connection, settings: Settings) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    changes: list[dict[str, Any]] = []
    ambiguous: list[dict[str, Any]] = []
    now = _now()

    # ------------------------------------------------------------ Hardgate/IGE
    hardgate = _job(conn, content_hash=HARDGATE_HASH)
    if hardgate:
        h_extra = _parse_extra(hardgate)
        bad_jsu = conn.execute(
            """SELECT * FROM job_source_urls WHERE content_hash=?
               AND (source_url LIKE ? OR source_url_key LIKE ? OR source_job_id=?)""",
            (HARDGATE_HASH, f"%{IGE_GRAD_JK}%", f"%{IGE_GRAD_JK}%", IGE_GRAD_JK),
        ).fetchall()
        bad_js = conn.execute(
            "SELECT * FROM job_sources WHERE content_hash=? AND source_url LIKE ?",
            (HARDGATE_HASH, f"%{IGE_GRAD_JK}%"),
        ).fetchall()
        ext = h_extra.get("external_identity") if isinstance(h_extra.get("external_identity"), dict) else {}
        extra_polluted = (
            ext.get("external_id") == IGE_GRAD_JK
            or "IGE Consulting" in str(h_extra.get("posted_by_reason") or "")
            or "canonical_url_key" in h_extra and IGE_GRAD_JK in str(h_extra.get("canonical_url_key"))
            or h_extra.get("work_mode_source") == "observed_payload"
        )
        if bad_jsu or bad_js or extra_polluted:
            before_h = {
                "id": hardgate["id"], "description": hardgate["description"],
                "extra": h_extra, "sources": [dict(r) for r in bad_jsu],
            }
            source_dates = [dict(r) for r in bad_jsu] or [dict(r) for r in bad_js]
            first_seen = min((r.get("first_seen") for r in source_dates if r.get("first_seen")),
                             default=hardgate["last_seen"])
            last_seen = max((r.get("last_seen") for r in source_dates if r.get("last_seen")),
                            default=hardgate["last_seen"])
            discovered_via = (
                source_dates[0].get("discovered_via") if source_dates else None
            ) or "browser_observation"
            ige_url = f"https://uk.indeed.com/viewjob?jk={IGE_GRAD_JK}"
            foreign_desc = bool(
                (hardgate.get("description") or "").startswith(
                    "GRADUATE TO 2 YEAR EXPERIENCE. Opportunity for a confident individual"
                )
            )
            ige_desc = hardgate["description"] if foreign_desc else IGE_GRAD_DESC
            ige_smin, ige_smax, ige_sper = parse_salary(IGE_GRAD_SALARY_RAW)
            ige = _job(conn, content_hash=IGE_GRAD_HASH)
            if ige is None:
                cv_ige = _pinned_cv_text(conn, hardgate["id"])
                ext_id = extract_external_identity(source="indeed", source_job_id=IGE_GRAD_JK,
                                                    url=ige_url, title=IGE_GRAD_TITLE)
                ige_extra = {
                    "observed": True,
                    "discovered_via": discovered_via,
                    "observed_at": first_seen,
                    "received_at": first_seen,
                    "provenance": "browser_or_manual_observation",
                    "external_identity": ext_id,
                    "canonical_url_key": _url_key(ige_url),
                    "employment": "permanent",
                }
                if first_seen < "2026-12-24T00:30:00+00:00":
                    ige_extra["observed_at_future_ignored"] = True
                ige_extra["recovered_from"] = {
                    "operation": "separate_ige_from_hardgate",
                    "source_job_hash": HARDGATE_HASH,
                    "evidence": f"Indeed card jk={IGE_GRAD_JK} / IGE Consulting payload",
                    "at": now,
                }
                ige_extra = _recompute_extra(
                    conn, settings,
                    title=IGE_GRAD_TITLE, company=IGE_GRAD_COMPANY,
                    location_text=IGE_GRAD_LOCATION, salary_raw=IGE_GRAD_SALARY_RAW,
                    salary_min=ige_smin, salary_max=ige_smax,
                    description=ige_desc, url=ige_url, base_extra=ige_extra,
                    cv_text=cv_ige,
                )
                ige_row = {
                    "id": f"job_{IGE_GRAD_HASH}", "content_hash": IGE_GRAD_HASH,
                    "first_seen": first_seen, "last_seen": last_seen,
                    "source": "indeed", "source_job_id": IGE_GRAD_JK,
                    "url": ige_url, "apply_url": ige_url,
                    "title": IGE_GRAD_TITLE, "company": IGE_GRAD_COMPANY,
                    "location_text": IGE_GRAD_LOCATION,
                    "salary_raw": IGE_GRAD_SALARY_RAW,
                    "salary_min": ige_smin, "salary_max": ige_smax,
                    "salary_period": ige_sper, "contract_type": None,
                    "work_from_home": None, "description": ige_desc,
                    "posted_at": None, "fetched_at": first_seen,
                    "latitude": None, "longitude": None, "extra": ige_extra,
                }
                _insert_job(conn, ige_row)
                _insert_source(
                    conn, content_hash=IGE_GRAD_HASH, source="indeed",
                    url=ige_url, source_job_id=IGE_GRAD_JK,
                    discovered_via=discovered_via,
                    first_seen=first_seen, last_seen=last_seen,
                )
                changes.append({
                    "op": "recover_job_row",
                    "target": ige_row["id"],
                    "reason": "Separate IGE Consulting Graduate Geo-Environmental Engineer from mis-merged Hardgate row",
                    "after": {
                        "id": ige_row["id"], "title": IGE_GRAD_TITLE,
                        "company": IGE_GRAD_COMPANY, "location_text": IGE_GRAD_LOCATION,
                        "salary_raw": IGE_GRAD_SALARY_RAW, "url": ige_url,
                    },
                })
            # detach polluted links from Hardgate
            if bad_jsu or bad_js:
                conn.execute(
                    "DELETE FROM job_source_urls WHERE content_hash=? AND (source_url LIKE ? OR source_url_key LIKE ? OR source_job_id=?)",
                    (HARDGATE_HASH, f"%{IGE_GRAD_JK}%", f"%{IGE_GRAD_JK}%", IGE_GRAD_JK),
                )
                conn.execute(
                    "DELETE FROM job_sources WHERE content_hash=? AND source_url LIKE ?",
                    (HARDGATE_HASH, f"%{IGE_GRAD_JK}%"),
                )
                changes.append({
                    "op": "detach_polluted_source",
                    "target": HARDGATE_HASH,
                    "reason": "Indeed link jk=b47eeb76b671876c belongs to IGE Consulting, not Hardgate Consulting",
                    "before": [dict(r) for r in bad_jsu],
                })
            # restore Hardgate own description when it was overwritten by IGE text
            hardgate_desc = HARDGATE_ORIG_DESC_EXCERPT if foreign_desc else hardgate["description"]
            hardgate_extra_base = _base_provider_extra(h_extra, keep_observed=False)
            cv_h = _pinned_cv_text(conn, HARDGATE_JOB_ID)
            hardgate_extra = _recompute_extra(
                conn, settings,
                title=hardgate["title"], company=hardgate["company"],
                location_text=hardgate["location_text"], salary_raw=hardgate["salary_raw"],
                salary_min=hardgate["salary_min"], salary_max=hardgate["salary_max"],
                description=hardgate_desc, url=hardgate["url"],
                base_extra=hardgate_extra_base, cv_text=cv_h if cv_h is not None else "",
                old_extra=h_extra,
            )
            if foreign_desc:
                hardgate_extra["description_recovered_excerpt"] = True
                hardgate_extra["description_recovered_from"] = "pre_pollution_search_brief_excerpt"
            hardgate_extra["repaired_stage2_card02"] = {
                "operation": "remove_ige_pollution", "at": now,
            }
            fields: dict[str, Any] = {}
            if hardgate_desc != hardgate["description"]:
                fields["description"] = hardgate_desc
            if hardgate_extra != h_extra:
                fields["extra"] = hardgate_extra
            if fields:
                _update_job(conn, HARDGATE_JOB_ID, **fields)
                changes.append({
                    "op": "restore_own_fields",
                    "target": HARDGATE_JOB_ID,
                    "reason": "Recompute Hardgate derived fields from its own Adzuna data after removing IGE card pollution",
                    "before": {"description": hardgate["description"], "extra": h_extra},
                    "after": {"description": hardgate_desc, "extra": hardgate_extra},
                })

    # ------------------------------------------------------- AECOM Senior/EG
    aecom_senior = _job(conn, content_hash=AECOM_SENIOR_HASH)
    if aecom_senior:
        s_extra = _parse_extra(aecom_senior)
        bad_jsu = conn.execute(
            """SELECT * FROM job_source_urls WHERE content_hash=?
               AND (source_url LIKE ? OR source_url_key LIKE ? OR source_job_id=?)""",
            (AECOM_SENIOR_HASH, f"%{AECOM_JK}%", f"%{AECOM_JK}%", AECOM_JK),
        ).fetchall()
        bad_js = conn.execute(
            "SELECT * FROM job_sources WHERE content_hash=? AND source_url LIKE ?",
            (AECOM_SENIOR_HASH, f"%{AECOM_JK}%"),
        ).fetchall()
        ext = s_extra.get("external_identity") if isinstance(s_extra.get("external_identity"), dict) else {}
        extra_polluted = (
            ext.get("external_id") == AECOM_JK
            or AECOM_JK in str(s_extra.get("canonical_url_key") or "")
            or s_extra.get("work_mode_source") == "observed_payload"
        )
        foreign_desc = bool(
            (aecom_senior.get("description") or "").startswith(
                "We are seeking a Engineering Geologist to join AECOM Ground Engineering team in Manchester."
            )
        )
        if bad_jsu or bad_js or extra_polluted or foreign_desc:
            source_dates = [dict(r) for r in bad_jsu] or [dict(r) for r in bad_js]
            first_seen = max((r.get("last_seen") for r in source_dates if r.get("last_seen")),
                             default=aecom_senior["last_seen"])
            last_seen = first_seen
            eg_url = f"https://uk.indeed.com/viewjob?jk={AECOM_JK}"
            eg_desc = aecom_senior["description"] if foreign_desc else AECOM_EG_DESC
            eg = _job(conn, content_hash=AECOM_EG_HASH)
            if eg is None:
                cv_eg = _pinned_cv_text(conn, AECOM_JOB_ID)
                ext_id = extract_external_identity(source="indeed", source_job_id=AECOM_JK,
                                                    url=eg_url, title=AECOM_EG_TITLE)
                eg_extra = {
                    "observed": True,
                    "discovered_via": "browser_observation",
                    "observed_at": first_seen,
                    "received_at": first_seen,
                    "observed_at_future_ignored": True,
                    "provenance": "browser_or_manual_observation",
                    "external_identity": ext_id,
                    "canonical_url_key": _url_key(eg_url),
                }
                eg_extra["recovered_from"] = {
                    "operation": "separate_aecom_engineering_geologist_from_senior",
                    "source_job_hash": AECOM_SENIOR_HASH,
                    "evidence": f"Indeed card jk={AECOM_JK} / Engineering Geologist payload (hybrid)",
                    "at": now,
                }
                eg_extra = _recompute_extra(
                    conn, settings,
                    title=AECOM_EG_TITLE, company=AECOM_EG_COMPANY,
                    location_text=AECOM_EG_LOCATION, salary_raw="Not disclosed",
                    salary_min=None, salary_max=None,
                    description=eg_desc, url=eg_url, base_extra=eg_extra,
                    explicit_work_mode="hybrid", cv_text=cv_eg,
                )
                eg_row = {
                    "id": f"job_{AECOM_EG_HASH}", "content_hash": AECOM_EG_HASH,
                    "first_seen": first_seen, "last_seen": last_seen,
                    "source": "indeed", "source_job_id": AECOM_JK,
                    "url": eg_url, "apply_url": eg_url,
                    "title": AECOM_EG_TITLE, "company": AECOM_EG_COMPANY,
                    "location_text": AECOM_EG_LOCATION, "salary_raw": "Not disclosed",
                    "salary_min": None, "salary_max": None, "salary_period": None,
                    "contract_type": None, "work_from_home": None,
                    "description": eg_desc, "posted_at": None,
                    "fetched_at": first_seen, "latitude": None, "longitude": None,
                    "extra": eg_extra,
                }
                _insert_job(conn, eg_row)
                _insert_source(
                    conn, content_hash=AECOM_EG_HASH, source="indeed",
                    url=eg_url, source_job_id=AECOM_JK,
                    discovered_via="browser_observation",
                    first_seen=first_seen, last_seen=last_seen,
                )
                changes.append({
                    "op": "recover_job_row",
                    "target": eg_row["id"],
                    "reason": "Separate AECOM Engineering Geologist (Indeed jk=8e48dceb662e7652) from AECOM Senior Engineering Geologist Adzuna row",
                    "after": {
                        "id": eg_row["id"], "title": AECOM_EG_TITLE,
                        "company": AECOM_EG_COMPANY, "location_text": AECOM_EG_LOCATION,
                        "work_mode": eg_extra.get("work_mode"), "url": eg_url,
                    },
                })
            if bad_jsu or bad_js:
                conn.execute(
                    "DELETE FROM job_source_urls WHERE content_hash=? AND (source_url LIKE ? OR source_url_key LIKE ? OR source_job_id=?)",
                    (AECOM_SENIOR_HASH, f"%{AECOM_JK}%", f"%{AECOM_JK}%", AECOM_JK),
                )
                conn.execute(
                    "DELETE FROM job_sources WHERE content_hash=? AND source_url LIKE ?",
                    (AECOM_SENIOR_HASH, f"%{AECOM_JK}%"),
                )
                changes.append({
                    "op": "detach_polluted_source",
                    "target": AECOM_SENIOR_HASH,
                    "reason": "Indeed link jk=8e48dceb662e7652 belongs to Engineering Geologist, not Senior Engineering Geologist",
                    "before": [dict(r) for r in bad_jsu],
                })
            senior_desc = AECOM_SENIOR_ORIG_DESC_EXCERPT if foreign_desc else aecom_senior["description"]
            senior_base = _base_provider_extra(s_extra, keep_observed=True)
            cv_s = _pinned_cv_text(conn, AECOM_JOB_ID)
            senior_extra = _recompute_extra(
                conn, settings,
                title=aecom_senior["title"], company=aecom_senior["company"],
                location_text=aecom_senior["location_text"], salary_raw=aecom_senior["salary_raw"],
                salary_min=aecom_senior["salary_min"], salary_max=aecom_senior["salary_max"],
                description=senior_desc, url=aecom_senior["url"],
                base_extra=senior_base, cv_text=cv_s if cv_s is not None else "",
                old_extra=s_extra,
            )
            if foreign_desc:
                senior_extra["description_recovered_excerpt"] = True
                senior_extra["description_recovered_from"] = "pre_pollution_search_brief_excerpt"
            senior_extra["repaired_stage2_card02"] = {
                "operation": "remove_engineering_geologist_pollution", "at": now,
            }
            fields = {}
            if senior_desc != aecom_senior["description"]:
                fields["description"] = senior_desc
            if senior_extra != s_extra:
                fields["extra"] = senior_extra
            if fields:
                _update_job(conn, AECOM_JOB_ID, **fields)
                changes.append({
                    "op": "restore_own_fields",
                    "target": AECOM_JOB_ID,
                    "reason": "Restore Senior Engineering Geologist description/derived fields; do not inherit Engineering Geologist level",
                    "before": {"description": aecom_senior["description"], "extra": s_extra},
                    "after": {"description": senior_desc, "extra": senior_extra},
                })
            # unverified legacy links remain explicitly flagged for the owner
            for src_row in conn.execute(
                "SELECT * FROM job_sources WHERE content_hash=? AND source_url IS NOT NULL",
                (AECOM_SENIOR_HASH,),
            ).fetchall():
                sr = dict(src_row)
                if sr.get("source") == "linkedin" or (
                    sr.get("source") == "adzuna"
                    and "5980292944" in str(sr.get("source_url"))
                ):
                    ambiguous.append({
                        "kind": "unverified_legacy_source_link",
                        "job_id": AECOM_JOB_ID,
                        "source": sr.get("source"),
                        "url": sr.get("source_url"),
                        "action": "not auto-changed; verify whether it belongs to Senior Engineering Geologist or another AECOM vacancy",
                    })

    # -------------------------------------------------------- Tetra Tech merge
    t_old = _job(conn, content_hash=TETRA_OLD_HASH)
    t_new = _job(conn, content_hash=TETRA_NEW_HASH)
    if t_old and t_new:
        old_extra = _parse_extra(t_old)
        new_extra = _parse_extra(t_new)
        old_apps = conn.execute(
            "SELECT COUNT(*) FROM applications WHERE job_id=?", (t_old["id"],)
        ).fetchone()[0]
        new_apps = conn.execute(
            "SELECT COUNT(*) FROM applications WHERE job_id=?", (t_new["id"],)
        ).fetchone()[0]
        same_core = (
            str(t_old.get("title") or "").strip().lower() == str(t_new.get("title") or "").strip().lower()
            and str(t_old.get("company") or "").strip().lower() == str(t_new.get("company") or "").strip().lower()
            and str(t_old.get("location_text") or "").strip().lower() == str(t_new.get("location_text") or "").strip().lower()
            and str(t_new.get("source_job_id") or "").strip() == TETRA_ADZUNA_ID
        )
        old_linked = bool(conn.execute(
            """SELECT 1 FROM job_source_urls WHERE content_hash=?
               AND source='adzuna' AND (source_url LIKE ? OR source_job_id=?)""",
            (TETRA_OLD_HASH, f"%/{TETRA_ADZUNA_ID}%", TETRA_ADZUNA_ID),
        ).fetchone()) or bool(conn.execute(
            """SELECT 1 FROM job_sources WHERE content_hash=?
               AND source='adzuna' AND source_url LIKE ?""",
            (TETRA_OLD_HASH, f"%/{TETRA_ADZUNA_ID}%"),
        ).fetchone())
        if not (same_core and old_linked):
            ambiguous.append({
                "kind": "tetra_duplicate_not_proven",
                "jobs": [TETRA_OLD_JOB_ID, TETRA_NEW_JOB_ID],
                "action": "not auto-merged; proof of same advert/company/title/location missing",
            })
        elif new_apps:
            ambiguous.append({
                "kind": "duplicate_rows_with_separate_applications",
                "jobs": [TETRA_OLD_JOB_ID, TETRA_NEW_JOB_ID],
                "applications_on_new": new_apps,
                "action": "not auto-merged; different applications at the same employer must stay separate",
            })
        else:
            before = {
                "old": {k: t_old.get(k) for k in ("id", "content_hash", "url", "source_job_id", "salary_raw", "posted_at", "first_seen", "last_seen", "description")},
                "new": {k: t_new.get(k) for k in ("id", "content_hash", "url", "source_job_id", "salary_raw", "posted_at", "first_seen", "last_seen", "description")},
                "old_extra": old_extra, "new_extra": new_extra,
                "old_application_count": old_apps,
            }
            # Move search results from duplicate row to canonical old row.
            moved_sr = 0
            for sr in conn.execute(
                "SELECT search_id, score, rank, is_new, novelty FROM search_results WHERE job_id=?",
                (t_new["id"],),
            ).fetchall():
                existing = conn.execute(
                    "SELECT score, rank FROM search_results WHERE search_id=? AND job_id=?",
                    (sr["search_id"], t_old["id"]),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        """UPDATE search_results SET job_id=?, score=?, rank=?, is_new=0, novelty=?
                           WHERE search_id=? AND job_id=?""",
                        (t_old["id"], sr["score"], sr["rank"], sr["novelty"] or "seen_before",
                         sr["search_id"], t_new["id"]),
                    )
                else:
                    if (sr["score"] or 0) > (existing["score"] or 0):
                        conn.execute(
                            "UPDATE search_results SET score=?, rank=? WHERE search_id=? AND job_id=?",
                            (sr["score"], sr["rank"], sr["search_id"], t_old["id"]),
                        )
                    conn.execute(
                        "DELETE FROM search_results WHERE search_id=? AND job_id=?",
                        (sr["search_id"], t_new["id"]),
                    )
                moved_sr += 1
            # Preserve both URLs: canonical primary URL + Adzuna advert.
            if t_old.get("url"):
                _insert_source(
                    conn, content_hash=TETRA_OLD_HASH, source=t_old["source"],
                    url=t_old["url"], source_job_id=t_old.get("source_job_id"),
                    discovered_via="legacy_primary_url",
                    first_seen=t_old["first_seen"], last_seen=t_old["last_seen"],
                )
            _insert_source(
                conn, content_hash=TETRA_OLD_HASH, source="adzuna",
                url=t_new["url"], source_job_id=TETRA_ADZUNA_ID,
                discovered_via="http_provider",
                first_seen=t_old["first_seen"], last_seen=t_new["last_seen"],
            )
            conn.execute("DELETE FROM job_source_urls WHERE content_hash=?", (TETRA_NEW_HASH,))
            conn.execute("DELETE FROM job_sources WHERE content_hash=?", (TETRA_NEW_HASH,))
            merged_extra = dict(old_extra)
            for k in ("vacancy_closed", "closed_checked_at"):
                if k in new_extra and k not in merged_extra:
                    merged_extra[k] = new_extra[k]
            merged_list = list(merged_extra.get("duplicate_rows_merged") or [])
            merged_list.append({
                "job_id": t_new["id"], "content_hash": TETRA_NEW_HASH,
                "url": t_new.get("url"), "source_job_id": TETRA_ADZUNA_ID,
                "merged_at": now,
                "reason": "same Adzuna advert 5990058914 + identical title/company/location and advertised salary; prior application preserved on canonical row",
            })
            merged_extra["duplicate_rows_merged"] = merged_list
            conn.execute("DELETE FROM jobs WHERE id=?", (t_new["id"],))
            _update_job(
                conn, TETRA_OLD_JOB_ID,
                last_seen=max(t_old["last_seen"], t_new["last_seen"]),
                extra=merged_extra,
            )
            changes.append({
                "op": "merge_duplicate_job",
                "target": TETRA_OLD_JOB_ID,
                "duplicate": TETRA_NEW_JOB_ID,
                "reason": "Proven duplicate of Adzuna 5990058914; canonical row with prior application kept",
                "search_results_moved": moved_sr,
                "before": before,
                "after": {
                    "last_seen": max(t_old["last_seen"], t_new["last_seen"]),
                    "extra_added": {"duplicate_rows_merged": merged_list[-1]},
                },
            })

    # ------------------------------------------------------- Groundsolve fields
    gs = _job(conn, content_hash=GROUNDSOLVE_HASH)
    if gs:
        gs_extra = _parse_extra(gs)
        gs_smin, gs_smax, gs_sper = parse_salary(GROUNDSOLVE_SALARY_RAW)
        desired = {
            "location_text": GROUNDSOLVE_LOCATION,
            "salary_raw": GROUNDSOLVE_SALARY_RAW,
            "salary_min": gs_smin,
            "salary_max": gs_smax,
            "salary_period": gs_sper,
        }
        new_gs_extra = dict(gs_extra)
        _fix_future_observed(new_gs_extra, gs["last_seen"])
        new_gs_extra["work_mode"] = "field"
        new_gs_extra["work_mode_source"] = "observed_payload"
        new_gs_extra["salary_source"] = "advertised"
        cv_gs = _pinned_cv_text(conn, GROUNDSOLVE_JOB_ID)
        new_gs_extra = _recompute_extra(
            conn, settings,
            title=gs["title"], company=gs["company"],
            location_text=GROUNDSOLVE_LOCATION, salary_raw=GROUNDSOLVE_SALARY_RAW,
            salary_min=gs_smin, salary_max=gs_smax,
            description=gs["description"], url=gs["url"],
            base_extra=new_gs_extra, explicit_work_mode="field",
            cv_text=cv_gs, old_extra=gs_extra,
        )
        # preserve observed provenance keys that _recompute_extra keeps via base
        if any(gs.get(k) != v for k, v in desired.items()) or new_gs_extra != gs_extra:
            fields = {k: v for k, v in desired.items() if gs.get(k) != v}
            if new_gs_extra != gs_extra:
                fields["extra"] = new_gs_extra
            _update_job(conn, GROUNDSOLVE_JOB_ID, **fields)
            changes.append({
                "op": "restore_observed_fields",
                "target": GROUNDSOLVE_JOB_ID,
                "reason": "Apply browser payload location/salary/work_mode that the old ObservationIn silently dropped",
                "before": {
                    **{k: gs.get(k) for k in desired},
                    "extra": {k: gs_extra.get(k) for k in ("work_mode", "salary_source", "observed_at")},
                    "application": GROUNDSOLVE_APP_ID,
                },
                "after": {
                    **desired,
                    "extra": {k: new_gs_extra.get(k) for k in ("work_mode", "work_mode_source", "salary_source", "observed_at", "location_status", "distance_miles")},
                },
            })

    # --------------------------------------------------------- IGE 3 Years+ fields
    i3 = _job(conn, content_hash=IGE3Y_HASH)
    if i3:
        i3_extra = _parse_extra(i3)
        i3_smin, i3_smax, i3_sper = parse_salary(IGE3Y_SALARY_RAW)
        desired3 = {
            "location_text": IGE3Y_LOCATION,
            "salary_raw": IGE3Y_SALARY_RAW,
            "salary_min": i3_smin,
            "salary_max": i3_smax,
            "salary_period": i3_sper,
        }
        new_i3_extra = dict(i3_extra)
        _fix_future_observed(new_i3_extra, i3["last_seen"])
        new_i3_extra["salary_source"] = "advertised"
        cv_i3 = _pinned_cv_text(conn, IGE3Y_JOB_ID)
        new_i3_extra = _recompute_extra(
            conn, settings,
            title=i3["title"], company=i3["company"],
            location_text=IGE3Y_LOCATION, salary_raw=IGE3Y_SALARY_RAW,
            salary_min=i3_smin, salary_max=i3_smax,
            description=i3["description"], url=i3["url"],
            base_extra=new_i3_extra, cv_text=cv_i3, old_extra=i3_extra,
        )
        if any(i3.get(k) != v for k, v in desired3.items()) or new_i3_extra != i3_extra:
            fields = {k: v for k, v in desired3.items() if i3.get(k) != v}
            if new_i3_extra != i3_extra:
                fields["extra"] = new_i3_extra
            _update_job(conn, IGE3Y_JOB_ID, **fields)
            changes.append({
                "op": "restore_observed_fields",
                "target": IGE3Y_JOB_ID,
                "reason": "Apply browser payload location/salary that the old ObservationIn silently dropped",
                "before": {**{k: i3.get(k) for k in desired3}, "extra": {k: i3_extra.get(k) for k in ("observed_at", "work_mode", "salary_source")}},
                "after": {**desired3, "extra": {k: new_i3_extra.get(k) for k in ("observed_at", "work_mode", "salary_source", "location_status", "distance_miles")}},
            })

    # ------------------------------------- remaining future observed_at cleanup
    future_rows = []
    for row in conn.execute(
        "SELECT id, last_seen, extra FROM jobs WHERE extra LIKE '%observed_at%'"
    ).fetchall():
        extra = _parse_extra({"extra": row["extra"]})
        if _fix_future_observed(extra, row["last_seen"]):
            _update_job(conn, row["id"], extra=extra)
            future_rows.append({
                "job_id": row["id"],
                "observed_at": row["last_seen"],
                "reason": "client observed_at was in the future relative to server receipt (last_seen); replaced by server receipt time",
            })
    if future_rows:
        changes.append({
            "op": "normalize_future_observed_at",
            "count": len(future_rows),
            "rows": future_rows,
        })

    return changes, ambiguous


def _run_in_transaction(db_path: Path, settings: Settings, *,
                        commit: bool) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        before_apps = _apps_signature(conn)
        integrity_before = _integrity(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            changes, ambiguous = _mutate(conn, settings)
            after_apps = _apps_signature(conn)
            if after_apps != before_apps:
                raise RuntimeError("application history invariant violated: applications/identities changed")
            integrity = _integrity(conn)
            if integrity["quick_check"] != "ok" or integrity["foreign_key_violations"]:
                raise RuntimeError(f"integrity check failed: {integrity}")
            if commit:
                conn.execute("COMMIT")
            else:
                conn.execute("ROLLBACK")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return changes, ambiguous, {
            "integrity_before": integrity_before,
            "integrity_after": integrity,
            "applications_before": before_apps,
            "applications_after": after_apps,
        }
    finally:
        conn.close()


def dry_run(db_path: Path, settings: Settings | None = None) -> dict[str, Any]:
    """Run the whole migration on an isolated SQLite copy and roll it back."""
    settings = settings or load_settings()
    db_path = Path(db_path)
    with tempfile.TemporaryDirectory(prefix="wr-card02-dry-") as tmp:
        copy_path = Path(tmp) / "work_researcher_copy.db"
        src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        dst = sqlite3.connect(str(copy_path))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        changes, ambiguous, inv = _run_in_transaction(copy_path, settings, commit=False)
        # Verify rollback left the copy byte-for-byte logically unchanged.
        chk = sqlite3.connect(str(copy_path))
        try:
            unchanged = _apps_signature(chk)
        finally:
            chk.close()
        return {
            "mode": "dry-run",
            "db": str(db_path),
            "at": _now(),
            "change_count": len(changes),
            "changes": changes,
            "ambiguous": ambiguous,
            "applications_unchanged": unchanged == inv["applications_before"],
            **inv,
        }


def _backup_db(db_path: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(tz=UTC).strftime("%Y%m%d-%H%M%S")
    backup_path = backup_dir / f"pre-stage2-card02-{stamp}.db"
    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    dst = sqlite3.connect(str(backup_path))
    try:
        src.backup(dst)
        quick = dst.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        dst.close()
        src.close()
    if quick != "ok":
        raise RuntimeError(f"backup integrity check failed: {quick}")
    return backup_path


def apply(db_path: Path, backup_dir: Path | None = None,
          settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or load_settings()
    db_path = Path(db_path)
    plan = dry_run(db_path, settings)
    if plan["change_count"] == 0:
        return {
            "mode": "apply", "db": str(db_path), "at": _now(),
            "change_count": 0, "changes": [], "ambiguous": plan["ambiguous"],
            "note": "nothing to apply (already consistent)",
            **{k: plan[k] for k in ("applications_before", "applications_after", "integrity_after")},
        }
    backup_dir = backup_dir or (db_path.parent / "backups")
    _pre = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        before_sig = _apps_signature(_pre)
    finally:
        _pre.close()
    backup_path = _backup_db(db_path, backup_dir)
    changes, ambiguous, inv = _run_in_transaction(db_path, settings, commit=True)
    report = {
        "mode": "apply",
        "db": str(db_path),
        "at": _now(),
        "change_count": len(changes),
        "changes": changes,
        "ambiguous": ambiguous,
        "backup_path": str(backup_path),
        "backup_sha256": hashlib.sha256(backup_path.read_bytes()).hexdigest(),
        **inv,
    }
    report["applications_unchanged"] = (
        report["applications_before"] == before_sig == report["applications_after"]
    )
    mig_dir = db_path.parent / "migrations"
    mig_dir.mkdir(parents=True, exist_ok=True)
    log_path = mig_dir / f"stage2-card02-{datetime.now(tz=UTC).strftime('%Y%m%d-%H%M%S')}.json"
    log_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    report["log_path"] = str(log_path)
    return report


def restore_backup(db_path: Path, backup_path: Path) -> dict[str, Any]:
    """Atomically restore the live DB from a consistent backup copy."""
    src = sqlite3.connect(f"file:{Path(backup_path)}?mode=ro", uri=True)
    dst = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        dst.execute("PRAGMA foreign_keys=ON")
        src.backup(dst)
        quick = dst.execute("PRAGMA quick_check").fetchone()[0]
        fk = len(dst.execute("PRAGMA foreign_key_check").fetchall())
        sig_dst = _apps_signature(dst)
        sig_src = _apps_signature(src)
    finally:
        dst.close()
        src.close()
    return {
        "ok": quick == "ok" and fk == 0 and sig_dst == sig_src,
        "restored_from": str(backup_path),
        "db": str(db_path),
        "quick_check": quick,
        "foreign_key_violations": fk,
        "applications_match_backup": sig_dst == sig_src,
        "applications": sig_dst,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Stage 2 card 02 identity/field migration")
    ap.add_argument("--db", default=str(ROOT / "data" / "work_researcher.db"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--rollback", default=None)
    ap.add_argument("--backup-dir", default=None)
    args = ap.parse_args()
    db_path = Path(args.db)
    if args.rollback:
        print(json.dumps(restore_backup(db_path, Path(args.rollback)), ensure_ascii=False, indent=2))
        return
    if args.apply:
        out = apply(db_path, Path(args.backup_dir) if args.backup_dir else None)
    else:
        out = dry_run(db_path)
    # Print a concise summary plus full change list; local text only.
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
