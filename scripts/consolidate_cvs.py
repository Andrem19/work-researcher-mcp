"""One-time CV collection consolidation (v0.5.0).

Keeps exactly the two canonical CVs configured in [cv_sync]:
  * backs up CV_collection + SQLite DB outside the collection;
  * snapshots application history and checksum provenance;
  * clears CV_collection;
  * downloads the two CVs from public Google Drive via cv_sync;
  * reindexes SQLite (old CV rows are archived if referenced by history);
  * verifies application history is byte-for-byte unchanged.

Default mode is a dry run; pass --apply to mutate local files/database.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import shutil
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _backup_db(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(str(src))
    target = sqlite3.connect(str(dst))
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


def _snapshot_db(db_path: Path) -> dict:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        apps = [dict(r) for r in conn.execute(
            "SELECT id, job_id, cv_id, actual_cv_id, actual_cv_filename, status, "
            "created_at, updated_at, submitted_at, notes, cover_letter, evidence, "
            "actual_cv_sha256, actual_cv_version FROM applications ORDER BY id"
        )]
        cvs = [dict(r) for r in conn.execute(
            "SELECT id, filename, path, sha256, size, mtime, doc_type, purpose, "
            "doc_type_manual, indexed_at, COALESCE(is_active,1) AS is_active, archived_at "
            "FROM cvs ORDER BY id"
        )]
        versions = [dict(r) for r in conn.execute("SELECT * FROM cv_versions ORDER BY id")]
    finally:
        conn.close()
    return {"applications": apps, "cvs": cvs, "cv_versions": versions}


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="execute (default: dry run)")
    parser.add_argument("--config", default=None, help="alternative config.toml path")
    args = parser.parse_args()

    from work_researcher import persistence as db
    from work_researcher.config import ensure_dirs, load_settings
    from work_researcher.cv_sync import (
        configured_documents,
        sync_cvs_from_drive,
        validate_docx_bytes,
    )

    settings = load_settings(Path(args.config) if args.config else None)
    ensure_dirs(settings)
    # Apply idempotent schema migrations before taking the history snapshot.
    async with db.connect(settings.db_path):
        pass
    docs = configured_documents(settings)
    if not settings.cv_sync.get("enabled") or len(docs) != 2:
        print(json.dumps({
            "ok": False,
            "error": "cv_sync must be enabled with exactly two configured documents",
            "configured": docs,
        }, indent=2))
        return 2

    cv_dir = Path(settings.cv_dir)
    existing_files = sorted(p for p in cv_dir.iterdir() if p.is_file())
    timestamp = datetime.now(tz=UTC).strftime("%Y%m%d-%H%M%S")
    backup_dir = Path(settings.data_dir) / "backups" / f"cv_consolidation_{timestamp}"

    print(json.dumps({
        "mode": "apply" if args.apply else "dry_run",
        "cv_dir": str(cv_dir),
        "backup_dir": str(backup_dir),
        "files_to_backup_and_remove": [
            {"filename": p.name, "size": p.stat().st_size, "sha256": _sha256_file(p)}
            for p in existing_files
        ],
        "documents_to_sync": docs,
    }, indent=2, ensure_ascii=False))
    if not args.apply:
        return 0

    # 1) Backup everything outside CV_collection before any mutation.
    backup_cv = backup_dir / "CV_collection"
    backup_cv.mkdir(parents=True, exist_ok=True)
    manifest_files = []
    for p in existing_files:
        dst = backup_cv / p.name
        shutil.copy2(p, dst)
        src_sha, dst_sha = _sha256_file(p), _sha256_file(dst)
        if src_sha != dst_sha:
            raise RuntimeError(f"backup verification failed for {p.name}")
        manifest_files.append({
            "filename": p.name, "size": p.stat().st_size, "sha256": src_sha,
        })
    backup_db = backup_dir / "work_researcher.db"
    _backup_db(Path(settings.db_path), backup_db)
    before = _snapshot_db(Path(settings.db_path))
    (backup_dir / "manifest.json").write_text(json.dumps({
        "created_at": datetime.now(tz=UTC).isoformat(),
        "cv_collection": str(cv_dir),
        "database": str(settings.db_path),
        "files": manifest_files,
        "applications": len(before["applications"]),
        "cvs": len(before["cvs"]),
    }, indent=2, ensure_ascii=False), encoding="utf-8")

    # Preserve every current CV checksum in cv_versions before content updates.
    async with db.connect(settings.db_path) as conn:
        for cv in before["cvs"]:
            if cv.get("sha256"):
                await db.record_cv_version(conn, {
                    "cv_id": cv["id"], "filename": cv["filename"],
                    "sha256": cv["sha256"], "size": cv.get("size"),
                    "doc_type": cv.get("doc_type"), "purpose": cv.get("purpose"),
                    "source": "pre_consolidation",
                })
        await conn.commit()

    # 2) Clear the working collection (backup verified above).
    for child in list(cv_dir.iterdir()):
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()

    # 3) Download the two canonical CVs and reindex SQLite.
    sync_result = await sync_cvs_from_drive(settings, trigger="consolidation")

    # 4) Verify the collection and history.
    final_files = sorted(p.name for p in cv_dir.iterdir() if p.is_file())
    expected_names = sorted(d["filename"] for d in docs)
    if final_files != expected_names:
        raise RuntimeError(f"cv_dir must contain exactly {expected_names}, got {final_files}")
    file_checks = {}
    for d in docs:
        p = cv_dir / d["filename"]
        b = p.read_bytes()
        ok, err = validate_docx_bytes(b)
        file_checks[d["filename"]] = {
            "valid_docx": ok, "error": err, "size": len(b),
            "sha256": hashlib.sha256(b).hexdigest(),
        }

    after = _snapshot_db(Path(settings.db_path))
    history_unchanged = before["applications"] == after["applications"]
    if not history_unchanged:
        raise RuntimeError("application history changed during consolidation — restore from backup")

    before_cvs_by_id = {c["id"]: c for c in before["cvs"]}
    after_cvs_by_id = {c["id"]: c for c in after["cvs"]}
    referenced_ids = sorted({
        v for a in before["applications"]
        for v in (a.get("cv_id"), a.get("actual_cv_id")) if v
    })
    old_checksums_preserved = {}
    archived_refs = []
    for cid in referenced_ids:
        if cid not in after_cvs_by_id:
            if cid in before_cvs_by_id:
                old_checksums_preserved[cid] = False
            continue
        old_row = before_cvs_by_id.get(cid)
        new_row = after_cvs_by_id[cid]
        if old_row is None:
            continue
        if old_row["filename"] in expected_names:
            # Active canonical CV was refreshed; its previous checksum must be
            # present in cv_versions and marked retired.
            versions = [v for v in after["cv_versions"] if v["cv_id"] == cid]
            old_sha_kept = any(
                v["sha256"] == old_row["sha256"] and v.get("retired_at") for v in versions
            )
            old_checksums_preserved[cid] = old_sha_kept
        else:
            same_identity = (
                new_row["filename"] == old_row["filename"]
                and new_row["sha256"] == old_row["sha256"]
                and new_row["is_active"] == 0
            )
            old_checksums_preserved[cid] = same_identity
            archived_refs.append({
                "cv_id": cid, "filename": new_row["filename"],
                "sha256": new_row["sha256"], "active": new_row["is_active"],
            })

    active_cvs = [c for c in after["cvs"] if c["is_active"] == 1]
    report = {
        "ok": bool(
            history_unchanged
            and final_files == expected_names
            and all(c["valid_docx"] for c in file_checks.values())
            and len(active_cvs) == 2
            and all(old_checksums_preserved.values())
        ),
        "backup_dir": str(backup_dir),
        "backup_db": str(backup_db),
        "cv_dir_files": final_files,
        "file_checks": file_checks,
        "sync": {
            "documents": [
                {
                    "track": d.get("track"), "filename": d.get("filename"),
                    "status": d.get("status"), "checksum_match": d.get("checksum_match"),
                    "local_sha256": d.get("local_sha256"),
                    "cloud_sha256": d.get("cloud_sha256"),
                    "drive_version": d.get("drive_version"),
                    "submission_ready": d.get("submission_ready"),
                }
                for d in sync_result.get("documents", [])
            ],
            "warnings": sync_result.get("warnings", []),
            "reindexed": sync_result.get("reindexed"),
            "index": sync_result.get("index"),
        },
        "applications_before": len(before["applications"]),
        "applications_after": len(after["applications"]),
        "history_unchanged": history_unchanged,
        "active_cvs": [
            {"id": c["id"], "filename": c["filename"], "purpose": c["purpose"],
             "sha256": c["sha256"], "indexed_at": c["indexed_at"]}
            for c in active_cvs
        ],
        "archived_history_cvs": archived_refs,
        "old_checksums_preserved": old_checksums_preserved,
        "cv_versions_count": len(after["cv_versions"]),
        "cv_versions": after["cv_versions"],
    }
    (backup_dir / "report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
