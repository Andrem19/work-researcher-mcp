"""Audit and fix stale current status metadata inside application evidence.

Older records may keep top-level evidence fields such as ``status: BLOCKED``,
``record_status: applying`` or a stale ``blocker`` text after the application
was later submitted/withdrawn. This script:
  * backs up the SQLite database outside the app data flow;
  * finds only records with a real contradiction and sufficient evidence of
    the current top-level status;
  * moves stale values into ``evidence.history`` as a dated event, sets the
    current ``status``/``record_status`` to the top-level status and keeps all
    proofs (submission confirmation, CV checksum, portal URLs, screenshots);
  * is idempotent and runs ``PRAGMA integrity_check`` afterwards.

Dry-run by default; pass --apply to write.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def _backup_db(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(str(src))
    target = sqlite3.connect(str(dst))
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


def _load_ev(raw: str | None) -> dict:
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}


def _stale_fields(ev: dict, top_status: str) -> dict:
    stale: dict = {}
    for key in ("status", "record_status", "blocker"):
        if key not in ev:
            continue
        val = ev[key]
        if key == "blocker":
            if val and top_status not in ("blocked", "applying", "planned"):
                stale[key] = val
        elif str(val or "").strip().lower() != top_status.lower():
            stale[key] = val
    return stale


def _sufficient_evidence(top_status: str, ev: dict, notes: str) -> tuple[bool, str]:
    """Only fix records whose real state is proven by stored evidence."""
    sub = ev.get("submission") if isinstance(ev.get("submission"), dict) else {}
    if top_status in ("submitted", "interview", "offer"):
        positive = str(sub.get("result") or "").lower() in ("submitted", "interview", "offer")
        conf = str(sub.get("confirmation_text") or ev.get("confirmation_text") or "").strip()
        if positive and conf:
            return True, "submission confirmation present"
        return False, "submitted status lacks positive submission confirmation"
    if top_status == "withdrawn":
        txt = " ".join(str(x or "") for x in (
            ev.get("decision"), ev.get("status"), ev.get("blocker"), notes,
        )).lower()
        if (
            "withdraw" in txt or "not to submit" in txt or "not submit" in txt
            or "not to apply" in txt or "no application was submitted" in txt
        ):
            return True, "withdrawal decision/record present"
        return False, "withdrawn status lacks explicit withdrawal evidence"
    if top_status in ("failed", "rejected"):
        txt = " ".join(str(x or "") for x in (sub.get("result"), sub.get("portal_status"), notes)).lower()
        if top_status in txt or "fail" in txt or "reject" in txt:
            return True, "outcome evidence present"
        return False, "failed/rejected status lacks outcome evidence"
    return False, f"status {top_status!r} not auto-fixable"


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="execute (default dry-run)")
    parser.add_argument("--config", default=None)
    args = parser.parse_args()

    from work_researcher import persistence as db
    from work_researcher.config import load_settings

    settings = load_settings(Path(args.config) if args.config else None)
    async with db.connect(settings.db_path):
        pass

    conn = sqlite3.connect(str(settings.db_path))
    conn.row_factory = sqlite3.Row
    apps = [dict(r) for r in conn.execute("SELECT * FROM applications ORDER BY id")]
    conn.close()

    candidates, skipped = [], []
    for app in apps:
        ev = _load_ev(app.get("evidence"))
        top = str(app.get("status") or "")
        stale = _stale_fields(ev, top)
        if not stale:
            continue
        ok, reason = _sufficient_evidence(top, ev, app.get("notes") or "")
        if ok:
            candidates.append({"id": app["id"], "status": top, "stale": stale, "reason": reason,
                               "evidence_before": ev})
        else:
            skipped.append({"id": app["id"], "status": top, "stale": stale, "reason": reason})

    report = {
        "mode": "apply" if args.apply else "dry_run",
        "database": str(settings.db_path),
        "applications_total": len(apps),
        "candidates": [
            {"id": c["id"], "status": c["status"], "stale": c["stale"], "reason": c["reason"]}
            for c in candidates
        ],
        "skipped": skipped,
    }
    if not args.apply:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0

    stamp = datetime.now(tz=UTC).strftime("%Y%m%d-%H%M%S")
    backup = Path(settings.data_dir) / "backups" / f"pre-status-metadata-{stamp}.db"
    _backup_db(Path(settings.db_path), backup)

    fixed = []
    conn = sqlite3.connect(str(settings.db_path))
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            for c in candidates:
                row = conn.execute("SELECT status, evidence, updated_at FROM applications WHERE id=?", (c["id"],)).fetchone()
                if row is None:
                    continue
                before_ev = _load_ev(row["evidence"])
                normalized = db.normalize_status_metadata(before_ev, c["status"], c["status"])
                if normalized == before_ev:
                    continue
                conn.execute("UPDATE applications SET evidence=? WHERE id=?", (
                    json.dumps(normalized, ensure_ascii=False), c["id"],
                ))
                fixed.append({
                    "id": c["id"], "status": c["status"],
                    "evidence_before": before_ev, "evidence_after": normalized,
                    "updated_at_preserved": row["updated_at"],
                })
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        fk = conn.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        conn.close()

    report.update({
        "backup_db": str(backup),
        "fixed": fixed,
        "integrity_check": integrity,
        "foreign_key_violations": len(fk),
        "ok": integrity == "ok" and not fk,
    })
    migrations = Path(settings.data_dir) / "migrations"
    migrations.mkdir(parents=True, exist_ok=True)
    log = migrations / f"status_metadata_fix_{stamp}.json"
    log.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    report["log"] = str(log)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
