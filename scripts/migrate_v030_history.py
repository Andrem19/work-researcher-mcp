"""Repeatable, transactional, reversible local DB migration for Work Researcher v0.3.0.

Usage:
  python scripts/migrate_v030_history.py --db data/work_researcher.db --dry-run
  python scripts/migrate_v030_history.py --db data/work_researcher.db --apply
  python scripts/migrate_v030_history.py --db data/work_researcher.db --rollback data/migrations/<log>.json

No real applications are modified externally or re-submitted. Every change is
logged locally with before/after values inside data/migrations/ (gitignored).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Ensure local package import works when invoked directly
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from work_researcher.cvmanager import classify_document  # noqa: E402
from work_researcher.dedup import _url_key  # noqa: E402


def _now() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds")


def _ensure_schema(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    conn.execute(
        """CREATE TABLE IF NOT EXISTS job_source_urls (
            content_hash TEXT NOT NULL,
            source TEXT NOT NULL,
            source_url_key TEXT NOT NULL,
            source_url TEXT,
            source_job_id TEXT,
            discovered_via TEXT,
            first_seen TEXT NOT NULL,
            last_seen TEXT NOT NULL,
            PRIMARY KEY (content_hash, source, source_url_key)
        )"""
    )
    cols = [
        ("cvs", "doc_type", "TEXT DEFAULT 'cv'"),
        ("cvs", "purpose", "TEXT"),
        ("cvs", "doc_type_manual", "INTEGER DEFAULT 0"),
        ("applications", "actual_cv_id", "TEXT"),
        ("applications", "actual_cv_filename", "TEXT"),
        ("search_results", "is_new", "INTEGER DEFAULT 0"),
        ("search_results", "novelty", "TEXT"),
    ]
    existing: dict[str, set[str]] = {}
    for table, col, decl in cols:
        if table not in existing:
            existing[table] = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if col not in existing[table]:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
            existing[table].add(col)
            actions.append({"kind": "schema_add_column", "table": table, "column": col})
    return actions


def plan_and_optionally_apply(db_path: Path, apply: bool) -> dict[str, Any]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    changes: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    try:
        conn.execute("BEGIN")
        if apply:
            changes.extend(_ensure_schema(conn))

        # 1. Classify documents in `cvs` table (non-destructive, never deletes files)
        cvs_cols = {r[1] for r in conn.execute("PRAGMA table_info(cvs)").fetchall()}
        has_doc_type = "doc_type" in cvs_cols
        for r in conn.execute("SELECT id, filename, full_text, " + ("doc_type, purpose, doc_type_manual" if has_doc_type else "NULL AS doc_type, NULL AS purpose, 0 AS doc_type_manual") + " FROM cvs").fetchall():
            if r["doc_type_manual"]:
                continue
            dt, purpose = classify_document(r["filename"] or "", r["full_text"] or "")
            if r["doc_type"] != dt or r["purpose"] != purpose:
                changes.append({
                    "kind": "cv_classify",
                    "table": "cvs",
                    "id": r["id"],
                    "filename": r["filename"],
                    "before": {"doc_type": r["doc_type"], "purpose": r["purpose"]},
                    "after": {"doc_type": dt, "purpose": purpose},
                })
                if apply:
                    conn.execute(
                        "UPDATE cvs SET doc_type=?, purpose=?, tags=CASE WHEN ?='cv' THEN tags ELSE '[]' END WHERE id=?",
                        (dt, purpose, dt, r["id"]),
                    )

        # Lookup helper for Software Engineering CV
        sw_cv = conn.execute(
            "SELECT id, filename FROM cvs WHERE lower(filename) LIKE '%software_engineering%' ORDER BY filename LIMIT 1"
        ).fetchone()
        eg_cv = conn.execute(
            "SELECT id, filename FROM cvs WHERE lower(filename) LIKE '%engineering_geology%' ORDER BY filename LIMIT 1"
        ).fetchone()

        # 2. Dover Fueling Solutions (app_89e32e35b362): proven Software Engineering CV
        dover = conn.execute("SELECT id, job_id, cv_id, evidence, notes FROM applications WHERE id='app_89e32e35b362'").fetchone()
        if dover and sw_cv:
            ev = json.loads(dover["evidence"] or "{}")
            submitted_fn = str(ev.get("cv_submitted") or "")
            if dover["cv_id"] != sw_cv["id"] and "Software_Engineering" in submitted_fn:
                new_ev = {
                    **ev,
                    "migration_v030": {
                        "previous_cv_id": dover["cv_id"],
                        "corrected_cv_id": sw_cv["id"],
                        "reason": "Evidence & submission modal confirm Software Engineering CV was sent (Reed 57707000)",
                        "at": _now(),
                    },
                }
                changes.append({
                    "kind": "app_fix_cv",
                    "table": "applications",
                    "id": dover["id"],
                    "before": {"cv_id": dover["cv_id"], "evidence": dover["evidence"]},
                    "after": {"cv_id": sw_cv["id"], "actual_cv_id": sw_cv["id"], "actual_cv_filename": sw_cv["filename"], "evidence": json.dumps(new_ev, ensure_ascii=False)},
                })
                if apply:
                    conn.execute(
                        "UPDATE applications SET cv_id=?, actual_cv_id=?, actual_cv_filename=?, evidence=? WHERE id=?",
                        (sw_cv["id"], sw_cv["id"], sw_cv["filename"], json.dumps(new_ev, ensure_ascii=False), dover["id"]),
                    )

        # 3. Verify Tetra Tech Graduate Engineering Geologist (app_82e44b507c01)
        tt_app = conn.execute("SELECT id, job_id, cv_id FROM applications WHERE id='app_82e44b507c01'").fetchone()
        if tt_app:
            if tt_app["job_id"] != "job_481518acacc52491" or (eg_cv and tt_app["cv_id"] != eg_cv["id"]):
                warnings.append({
                    "kind": "verify_tetra_tech",
                    "id": "app_82e44b507c01",
                    "detail": dict(tt_app),
                })

        # 4. Groundtech (job_0cbe65408ff8718f): detach wrong IGE Consulting URL b47eeb76b671876c
        gt = conn.execute("SELECT id, content_hash, url FROM jobs WHERE id='job_0cbe65408ff8718f'").fetchone()
        if gt:
            bad_src = conn.execute(
                "SELECT content_hash, source, source_url, first_seen, last_seen FROM job_sources WHERE content_hash=? AND source_url LIKE '%b47eeb76b671876c%'",
                (gt["content_hash"],),
            ).fetchone()
            if bad_src:
                changes.append({
                    "kind": "detach_contaminated_source",
                    "table": "job_sources",
                    "job_id": gt["id"],
                    "before": dict(bad_src),
                    "after": {"source_url": gt["url"]},
                })
                if apply:
                    conn.execute(
                        "UPDATE job_sources SET source_url=? WHERE content_hash=? AND source=?",
                        (gt["url"], gt["content_hash"], bad_src["source"]),
                    )

        # 5. Tetra Tech Engineering Geologist (job_1f842bb287c12cbc): detach SelectMinds 57118 (belongs to graduate job_481518acacc52491)
        tt_old = conn.execute("SELECT id, content_hash FROM jobs WHERE id='job_1f842bb287c12cbc'").fetchone()
        tt_grad = conn.execute("SELECT id, content_hash, url FROM jobs WHERE id='job_481518acacc52491'").fetchone()
        if tt_old and tt_grad:
            bad_tt = conn.execute(
                "SELECT content_hash, source, source_url, first_seen, last_seen FROM job_sources WHERE content_hash=? AND source_url LIKE '%graduate-engineering-geologist-57118%'",
                (tt_old["content_hash"],),
            ).fetchone()
            if bad_tt:
                changes.append({
                    "kind": "detach_cross_req_source",
                    "table": "job_sources",
                    "job_id": tt_old["id"],
                    "target_job_id": tt_grad["id"],
                    "before": dict(bad_tt),
                    "after": "deleted from job_1f842bb287c12cbc (belongs to job_481518acacc52491)",
                })
                if apply:
                    conn.execute(
                        "DELETE FROM job_sources WHERE content_hash=? AND source=? AND source_url=?",
                        (bad_tt["content_hash"], bad_tt["source"], bad_tt["source_url"]),
                    )

        # 6. Backfill job_source_urls from existing job_sources (idempotent)
        if apply:
            for sr in conn.execute("SELECT content_hash, source, source_url, first_seen, last_seen FROM job_sources").fetchall():
                uk = _url_key(sr["source_url"]) or f"legacy::{sr['source']}"
                conn.execute(
                    """INSERT OR IGNORE INTO job_source_urls
                           (content_hash, source, source_url_key, source_url, source_job_id, discovered_via, first_seen, last_seen)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (sr["content_hash"], sr["source"], uk, sr["source_url"], None, "legacy_migration", sr["first_seen"], sr["last_seen"]),
                )

        # 7. Flag any remaining applications whose cv_id points to a non-CV (WITHOUT guessing)
        for app in conn.execute(
            """SELECT a.id, a.job_id, a.cv_id, a.evidence, a.status, c.filename, c.full_text, j.company, j.title
               FROM applications a
               LEFT JOIN cvs c ON c.id = a.cv_id
               LEFT JOIN jobs j ON j.id = a.job_id
               WHERE c.filename IS NOT NULL"""
        ).fetchall():
            if app["id"] == "app_89e32e35b362" and apply:
                continue
            dt, _ = classify_document(app["filename"] or "", app["full_text"] or "")
            if dt != "cv":
                ev = json.loads(app["evidence"] or "{}")
                if not ev.get("needs_cv_review"):
                    new_ev = {
                        **ev,
                        "needs_cv_review": True,
                        "cv_review_reason": f"Recorded cv_id points to '{app['filename']}' (classified as {dt}); actual submitted CV unverified",
                    }
                    changes.append({
                        "kind": "flag_needs_cv_review",
                        "table": "applications",
                        "id": app["id"],
                        "company": app["company"],
                        "title": app["title"],
                        "filename": app["filename"],
                        "before": {"evidence": app["evidence"]},
                        "after": {"evidence": json.dumps(new_ev, ensure_ascii=False)},
                    })
                    if apply:
                        conn.execute(
                            "UPDATE applications SET evidence=? WHERE id=?",
                            (json.dumps(new_ev, ensure_ascii=False), app["id"]),
                        )

        # 8. Integrity & orphan checks
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        orphan_apps = conn.execute(
            "SELECT COUNT(*) FROM applications a LEFT JOIN jobs j ON j.id=a.job_id WHERE j.id IS NULL"
        ).fetchone()[0]
        total_apps = conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0]

        if apply:
            conn.commit()
        else:
            conn.rollback()

        return {
            "mode": "apply" if apply else "dry-run",
            "db": str(db_path),
            "at": _now(),
            "change_count": len(changes),
            "changes": changes,
            "warnings": warnings,
            "integrity": integrity,
            "total_applications": total_apps,
            "orphan_applications": orphan_apps,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def rollback(db_path: Path, log_path: Path) -> dict[str, Any]:
    report = json.loads(log_path.read_text(encoding="utf-8"))
    conn = sqlite3.connect(str(db_path))
    reverted = 0
    try:
        conn.execute("BEGIN")
        for ch in reversed(report.get("changes") or []):
            kind = ch.get("kind")
            if kind == "app_fix_cv":
                conn.execute(
                    "UPDATE applications SET cv_id=?, actual_cv_id=NULL, actual_cv_filename=NULL, evidence=? WHERE id=?",
                    (ch["before"]["cv_id"], ch["before"]["evidence"], ch["id"]),
                )
                reverted += 1
            elif kind == "flag_needs_cv_review":
                conn.execute(
                    "UPDATE applications SET evidence=? WHERE id=?",
                    (ch["before"]["evidence"], ch["id"]),
                )
                reverted += 1
            elif kind == "detach_contaminated_source":
                b = ch["before"]
                conn.execute(
                    "UPDATE job_sources SET source_url=? WHERE content_hash=? AND source=?",
                    (b["source_url"], b["content_hash"], b["source"]),
                )
                reverted += 1
            elif kind == "detach_cross_req_source":
                b = ch["before"]
                conn.execute(
                    "INSERT OR REPLACE INTO job_sources (content_hash, source, source_url, first_seen, last_seen) VALUES (?,?,?,?,?)",
                    (b["content_hash"], b["source"], b["source_url"], b["first_seen"], b["last_seen"]),
                )
                reverted += 1
            elif kind == "cv_classify":
                b = ch["before"]
                conn.execute(
                    "UPDATE cvs SET doc_type=?, purpose=? WHERE id=?",
                    (b["doc_type"], b["purpose"], ch["id"]),
                )
                reverted += 1
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        conn.commit()
        return {"ok": True, "reverted": reverted, "integrity": integrity}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Work Researcher v0.3.0 local DB migration")
    parser.add_argument("--db", default=str(ROOT / "data" / "work_researcher.db"))
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--dry-run", action="store_true")
    group.add_argument("--apply", action="store_true")
    group.add_argument("--rollback", type=str, default=None)
    args = parser.parse_args()

    db_path = Path(args.db)
    if args.rollback:
        res = rollback(db_path, Path(args.rollback))
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return

    report = plan_and_optionally_apply(db_path, apply=args.apply)
    if args.apply:
        mig_dir = db_path.parent / "migrations"
        mig_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(tz=UTC).strftime("%Y%m%d-%H%M%S")
        log_path = mig_dir / f"migrate-v030-{stamp}.json"
        log_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        report["log_path"] = str(log_path)
    print(json.dumps({k: v for k, v in report.items() if k != "changes"}, indent=2, ensure_ascii=False))
    print(f"Total changes: {report['change_count']}")
    for ch in report["changes"]:
        print(f"  - {ch['kind']}: {ch.get('id') or ch.get('job_id')} {ch.get('filename') or ch.get('company') or ''}")


if __name__ == "__main__":
    main()
