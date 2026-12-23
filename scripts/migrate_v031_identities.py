"""Minimal, auditable v0.3.1 migration: verified cross-board application identities.

Only explicit evidence-backed links are recorded. No application is created or
modified, no status is changed, and nothing is inferred from a title alone.

Usage:
  python scripts/migrate_v031_identities.py --db data/work_researcher.db --dry-run
  python scripts/migrate_v031_identities.py --db data/work_researcher.db --apply
  python scripts/migrate_v031_identities.py --db data/work_researcher.db --rollback data/migrations/<log>.json
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from work_researcher.dedup import _url_key, normalize_company_identity  # noqa: E402

# Verified links: application_id -> structured identity confirmed by the stored
# application evidence (confirmation text + vacancy_ref/vacancy_url). The
# confirmation text/screenshot/ref are the proof; no personal data is copied.
VERIFIED_LINKS: list[dict] = [
    {
        "application_id": "app_e9dfb068dfda",
        "job_id": "job_0cea7d60efb4766a",
        "employer_display": "Structural Soils Ltd",
        "role_title_display": "Ground Investigation Engineers",
        "requisition_id": "1242904",
        "external_url_key": _url_key(
            "https://soils.current-vacancies.com/Jobs/Advert/4342861?cid=1877"
        ),
        "evidence_source": "applications.evidence.confirmation_text+vacancy_ref+vacancy_url; submitted 2026-11-10",
        "evidence_text": (
            "Confirmation: 'Your application for the role of Ground Investigation "
            "Engineers has now been submitted for consideration.' vacancy_ref 1242904 "
            "(direct, Structural Soils / RSK Group), advert 4342861 on "
            "soils.current-vacancies.com; prior board row was agency Ernest Gordon."
        ),
        "must_contain": ["Ground Investigation Engineers", "1242904", "Structural Soils"],
    },
    {
        "application_id": "app_82e44b507c01",
        "job_id": "job_481518acacc52491",
        "employer_display": "Tetra Tech (Coffey Geotechnics)",
        "role_title_display": "Graduate Engineering Geologist",
        "requisition_id": "78400001918",
        "external_url_key": _url_key(
            "https://tetratech.referrals.selectminds.com/tetra-tech-europe/jobs/graduate-engineering-geologist-57118"
        ),
        "evidence_source": "applications.evidence.confirmation_text+url+taleo_job_number; submitted 2026-12-23",
        "evidence_text": (
            "Confirmation: 'Thank you! Your application has been received.' Taleo job "
            "78400001918; SelectMinds advert 57118; CV Engineering Geology; submitted 2026-12-23."
        ),
        "must_contain": ["78400001918", "Thank you! Your application has been received"],
    },
    {
        "application_id": "app_bc2248eedab9",
        "job_id": "job_1f842bb287c12cbc",
        "employer_display": "Tetra Tech",
        "role_title_display": "Engineering Geologist",
        "requisition_id": "78400001831",
        "external_url_key": _url_key(
            "https://tetratech.referrals.selectminds.com/jobs/engineering-geologist-57826"
        ),
        "evidence_source": "applications.evidence.url+job_number; submitted 2026-12-06",
        "evidence_text": (
            "Taleo job 78400001831; SelectMinds advert 57826; submitted 2026-12-06."
        ),
        "must_contain": ["78400001831", "engineering-geologist-57826"],
    },
    {
        "application_id": "app_55c856521686",
        "job_id": "job_7fc09f283dc492ad",
        "employer_display": "Stantec",
        "role_title_display": "Environmental Geoscientist | Energy",
        "requisition_id": "9061",
        "external_url_key": _url_key(
            "https://careers-uk-ireland.stantec.com/vacancies/9061/environmental-geoscientist--energy.html"
        ),
        "evidence_source": "applications.evidence.confirmation_text+requisition; submitted 2026-12-23",
        "evidence_text": (
            "Application Complete: Environmental Geoscientist | Energy, Vacancy 9061, "
            "Stantec UK Careers (Eploy); submitted 2026-12-23."
        ),
        "must_contain": ["9061", "Environmental Geoscientist"],
    },
    {
        "application_id": "app_89e32e35b362",
        "job_id": "job_39764913107a4483",
        "employer_display": "Dover Fueling Solutions",
        "role_title_display": "Graduate QA Tester",
        "requisition_id": "57707000",
        "external_url_key": _url_key(
            "https://www.reed.co.uk/jobs/graduate-qa-tester/57707000"
        ),
        "evidence_source": "applications.evidence.confirmation_text+job_url+cv_submitted; submitted 2026-12-23",
        "evidence_text": (
            "Application sent: Graduate QA Tester to Dover Fueling Solutions; Reed "
            "57707000; CV Software Engineering; submitted 2026-12-23."
        ),
        "must_contain": ["57707000", "Graduate QA Tester", "Dover Fueling Solutions"],
    },
]

def _now() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds")


def _ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS application_identities (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            application_id TEXT NOT NULL,
            employer_display TEXT,
            employer_norm TEXT,
            role_title_display TEXT,
            role_title_norm TEXT,
            requisition_id TEXT,
            external_url_key TEXT,
            evidence_source TEXT,
            evidence_text TEXT,
            verified INTEGER DEFAULT 1,
            created_at TEXT NOT NULL,
            UNIQUE(application_id, employer_norm, role_title_norm, requisition_id)
        )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_app_identities_app "
        "ON application_identities(application_id)"
    )


def _norm_title(value: str | None) -> str:
    import re

    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", (value or "").lower())).strip()


def _backup(db_path: Path) -> Path:
    backup_dir = db_path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(tz=UTC).strftime("%Y%m%d-%H%M%S")
    dst = backup_dir / f"pre-v031-identities-{stamp}.db"
    src_con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    dst_con = sqlite3.connect(str(dst))
    with dst_con:
        src_con.backup(dst_con)
    dst_con.close()
    src_con.close()
    return dst


def plan(conn: sqlite3.Connection, apply: bool) -> tuple[list[dict], list[dict]]:
    changes: list[dict] = []
    warnings: list[dict] = []
    _ensure_table(conn)
    for link in VERIFIED_LINKS:
        app = conn.execute(
            "SELECT id, job_id, status, submitted_at, evidence FROM applications WHERE id=?",
            (link["application_id"],),
        ).fetchone()
        if app is None:
            warnings.append({
                "kind": "link_application_missing",
                "application_id": link["application_id"],
                "detail": "not present in this database — link skipped",
            })
            continue
        # Verify the proof still exists in the stored evidence before linking.
        evidence = {}
        try:
            evidence = json.loads(app["evidence"] or "{}")
        except (TypeError, ValueError):
            evidence = {}
        ev_text = json.dumps(evidence, ensure_ascii=False)
        if str(app["status"]) != "submitted":
            warnings.append({
                "kind": "link_not_submitted",
                "application_id": link["application_id"],
                "detail": f"application status is {app['status']!r}; verified link skipped",
            })
            continue
        missing = [t for t in link.get("must_contain", []) if t not in ev_text]
        if missing:
            warnings.append({
                "kind": "link_evidence_mismatch",
                "application_id": link["application_id"],
                "detail": "stored evidence missing expected tokens; link skipped",
                "missing": missing,
            })
            continue
        employer_norm = normalize_company_identity(link["employer_display"])
        title_norm = _norm_title(link["role_title_display"])
        req = (link["requisition_id"] or "").lower() or None
        existing = conn.execute(
            """SELECT id, employer_display, role_title_display, requisition_id,
                      external_url_key, evidence_source, evidence_text
               FROM application_identities
               WHERE application_id=? AND employer_norm=? AND role_title_norm=?
                 AND COALESCE(requisition_id,'')=COALESCE(?, '')""",
            (link["application_id"], employer_norm, title_norm, req),
        ).fetchone()
        if existing:
            continue
        changes.append({
            "kind": "add_application_identity",
            "application_id": link["application_id"],
            "job_id": link["job_id"],
            "before": None,
            "after": {
                "employer_display": link["employer_display"],
                "employer_norm": employer_norm,
                "role_title_display": link["role_title_display"],
                "role_title_norm": title_norm,
                "requisition_id": req,
                "external_url_key": link["external_url_key"],
                "evidence_source": link["evidence_source"],
                "evidence_text": link["evidence_text"],
                "verified": 1,
            },
        })
        if apply:
            conn.execute(
                """INSERT INTO application_identities
                       (application_id, employer_display, employer_norm, role_title_display,
                        role_title_norm, requisition_id, external_url_key, evidence_source,
                        evidence_text, verified, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,1,?)""",
                (
                    link["application_id"], link["employer_display"], employer_norm,
                    link["role_title_display"], title_norm, req,
                    link["external_url_key"], link["evidence_source"],
                    link["evidence_text"], _now(),
                ),
            )
    return changes, warnings


def apply_migration(db_path: Path) -> dict:
    backup = _backup(db_path)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN")
        changes, warnings = plan(conn, apply=True)
        integrity = conn.execute("PRAGMA quick_check").fetchone()[0]
        fk = conn.execute("PRAGMA foreign_key_check").fetchall()
        if integrity != "ok" or fk:
            conn.rollback()
            raise RuntimeError(f"integrity check failed: {integrity}, fk={len(fk)}")
        conn.commit()
        report = {
            "mode": "apply",
            "db": str(db_path),
            "at": _now(),
            "backup": str(backup),
            "change_count": len(changes),
            "changes": changes,
            "warnings": warnings,
            "quick_check": integrity,
            "foreign_key_violations": len(fk),
            "applications_total": conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0],
        }
        mig_dir = db_path.parent / "migrations"
        mig_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(tz=UTC).strftime("%Y%m%d-%H%M%S")
        log_path = mig_dir / f"migrate-v031-identities-{stamp}.json"
        log_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        report["log_path"] = str(log_path)
        return report
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def dry_run(db_path: Path) -> dict:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN")
        changes, warnings = plan(conn, apply=False)
        conn.rollback()
        return {
            "mode": "dry-run",
            "db": str(db_path),
            "at": _now(),
            "change_count": len(changes),
            "changes": changes,
            "warnings": warnings,
            "applications_total": conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0],
        }
    finally:
        conn.close()


def rollback(db_path: Path, log_path: Path) -> dict:
    report = json.loads(log_path.read_text(encoding="utf-8"))
    conn = sqlite3.connect(str(db_path))
    reverted = 0
    try:
        conn.execute("BEGIN")
        _ensure_table(conn)
        for change in reversed(report.get("changes") or []):
            if change.get("kind") != "add_application_identity":
                continue
            after = change.get("after") or {}
            cur = conn.execute(
                """DELETE FROM application_identities
                   WHERE application_id=? AND employer_norm=? AND role_title_norm=?
                     AND COALESCE(requisition_id,'')=COALESCE(?, '')""",
                (
                    change["application_id"], after.get("employer_norm"),
                    after.get("role_title_norm"),
                    after.get("requisition_id"),
                ),
            )
            reverted += cur.rowcount
        integrity = conn.execute("PRAGMA quick_check").fetchone()[0]
        fk = len(conn.execute("PRAGMA foreign_key_check").fetchall())
        conn.commit()
        return {
            "ok": integrity == "ok" and fk == 0,
            "reverted": reverted,
            "quick_check": integrity,
            "foreign_key_violations": fk,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Work Researcher v0.3.1 verified identity migration")
    parser.add_argument("--db", default=str(ROOT / "data" / "work_researcher.db"))
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--dry-run", action="store_true")
    group.add_argument("--apply", action="store_true")
    group.add_argument("--rollback", type=str, default=None)
    args = parser.parse_args()
    db_path = Path(args.db)
    if args.rollback:
        out = rollback(db_path, Path(args.rollback))
    elif args.apply:
        out = apply_migration(db_path)
    else:
        out = dry_run(db_path)
    print(json.dumps(out, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
