"""Task 4: consistent application status metadata + idempotent migration."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

from work_researcher import dedup, persistence as db
from work_researcher.config import load_settings
from work_researcher.domain import JobCard

ROOT = Path(__file__).resolve().parents[1]


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    data_dir = tmp_path / "data"
    cv_dir = tmp_path / "cvs"
    cfg.write_text(
        f'[general]\ndata_dir = "{(data_dir).as_posix()}"\ncv_dir = "{(cv_dir).as_posix()}"\n'
        '[applicant]\nfull_name = "Test Candidate"\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir = data_dir
    s.cv_dir = cv_dir
    s.db_path = s.data_dir / "work_researcher.db"
    return s, cfg


async def _seed_job(conn, key: str, title: str, company: str) -> str:
    card = JobCard(source="reed", url=f"https://www.reed.co.uk/jobs/{key}/5770000{key[-1]}",
                   title=title, company=company, location_text="Blackpool",
                   description=f"{title} role at {company}.")
    decs, rmap, _ = dedup.resolution_map_detailed([card], [])
    hm = await db.upsert_jobs(conn, [card], rmap, decisions=decs)
    return hm[decs[0]["card_hash"]][0]


def test_normalize_status_metadata_moves_stale_fields_to_history_idempotent() -> None:
    evidence = {
        "blocker": "Halliburton SuccessFactors sign-in required; no password. No application was submitted.",
        "status": "BLOCKED",
        "record_status": "applying",
        "portal_status": "Your application has been sent. Thank you!",
        "screenshot": "shot.png",
        "submission": {
            "result": "submitted", "user_confirmed": True,
            "confirmation_text": "Your application has been sent. Thank you!",
            "actual_cv_id": "cv_data",
            "actual_cv_sha256": "7870b63b" * 8,
            "actual_cv_version": "Thu, 24 Dec 2026 10:40:10 GMT",
        },
        "confirmation_text": "Your application has been sent. Thank you!",
    }
    out = db.normalize_status_metadata(evidence, "submitted", "applying")
    assert out["status"] == "submitted" and out["record_status"] == "submitted"
    assert "blocker" not in out
    assert out["submission"] == evidence["submission"]
    assert out["portal_status"] == evidence["portal_status"]
    assert out["screenshot"] == "shot.png"
    assert len(out["history"]) == 1
    event = out["history"][0]
    assert event["event"] == "status_metadata_normalized"
    assert event["previous"]["status"] == "BLOCKED"
    assert event["previous"]["record_status"] == "applying"
    assert "No application was submitted" in event["previous"]["blocker"]
    # Idempotent: repeating the same normalization adds no second event.
    again = db.normalize_status_metadata(out, "submitted", "submitted")
    assert again == out
    assert len(again["history"]) == 1


async def test_update_application_from_blocked_applying_to_submitted(tmp_path: Path) -> None:
    s, _cfg = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        job_id = await _seed_job(conn, "k1", "Associate Software Engineer", "Halliburton (Landmark)")
        app_id = await db.create_application(conn, job_id, "cv_data", "draft")
        await db.update_application(conn, app_id, status="applying", evidence={
            "status": "BLOCKED", "record_status": "applying",
            "blocker": "Sign-in blocked; no application submitted.", "portal_status": "Sign-in required",
        })
        await conn.commit()
        submitted = await db.update_application(
            conn, app_id, status="submitted", evidence={
                "portal_status": "Your application has been sent. Thank you!",
                "confirmation_text": "Your application has been sent. Thank you!",
                "submission": {"result": "submitted", "confirmation_text": "Your application has been sent. Thank you!"},
            }, actual_cv_id="cv_data", actual_cv_filename="CV.docx",
            actual_cv_sha256="abc123", actual_cv_version="v1",
        )
        await conn.commit()
        assert submitted["status"] == "submitted" and submitted["submitted_at"]
        ev = json.loads(submitted["evidence"])
        assert ev["status"] == "submitted" and ev["record_status"] == "submitted"
        assert "blocker" not in ev
        assert ev["submission"]["result"] == "submitted"
        assert ev["history"]
        assert any("Sign-in blocked" in str((h.get("previous") or {}).get("blocker") or "")
                   for h in ev["history"])
        assert any((h.get("previous") or {}).get("status") == "BLOCKED" for h in ev["history"])
        events_before = [h for h in ev.get("history", []) if h.get("event") == "status_metadata_normalized"]
        # Repeating the same confirmation update adds no duplicate history.
        replay = await db.update_application(
            conn, app_id, status="submitted",
            evidence={"confirmation_text": "Your application has been sent. Thank you!"},
        )
        await conn.commit()
        ev2 = json.loads(replay["evidence"])
        events = [h for h in ev2.get("history", []) if h.get("event") == "status_metadata_normalized"]
        assert events == events_before


async def test_migration_script_fixes_only_proven_records_and_is_idempotent(tmp_path: Path) -> None:
    s, cfg = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        job_h = await _seed_job(conn, "k1", "Associate Software Engineer", "Halliburton (Landmark)")
        job_s = await _seed_job(conn, "k2", "Field Engineer Trainee", "SLB")
        job_u = await _seed_job(conn, "k3", "Unproven Role", "Unknown Ltd")
        app_h = await db.create_application(conn, job_h, "cv_data", "submitted")
        app_s = await db.create_application(conn, job_s, "cv_data", "withdrawn")
        app_u = await db.create_application(conn, job_u, "cv_data", "submitted")
        await conn.execute(
            "UPDATE applications SET status='submitted', submitted_at=?, evidence=? WHERE id=?",
            ("2026-12-24T22:53:42+00:00", json.dumps({
                "status": "BLOCKED", "record_status": "applying",
                "blocker": "Sign-in blocked. No application was submitted.",
                "submission": {"result": "submitted",
                               "confirmation_text": "Your application has been sent. Thank you!"},
            }), app_h),
        )
        await conn.execute(
            "UPDATE applications SET status='withdrawn', evidence=? WHERE id=?",
            (json.dumps({
                "status": "NOT SUBMITTED — WITHDRAWN BY OWNER DECISION",
                "record_status": "applying",
                "blocker": "Degree requirement not met. No application was submitted.",
                "decision": "Owner instructed not to apply.",
            }), app_s),
        )
        await conn.execute(
            "UPDATE applications SET status='submitted', submitted_at=?, evidence=? WHERE id=?",
            ("2026-12-24T22:00:00+00:00", json.dumps({
                "status": "BLOCKED", "record_status": "applying", "blocker": "blocked",
            }), app_u),
        )
        await conn.commit()

    script = ROOT / "scripts" / "fix_application_status_metadata.py"
    proc = subprocess.run(
        [sys.executable, str(script), "--config", str(cfg), "--apply"],
        capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    out = json.loads(proc.stdout)
    assert out["ok"] is True and out["integrity_check"] == "ok"
    fixed_ids = {x["id"] for x in out["fixed"]}
    assert fixed_ids == {app_h, app_s}
    assert any(x["id"] == app_u for x in out["skipped"])
    backup = Path(out["backup_db"])
    assert backup.exists() and backup.stat().st_size > 0

    conn = sqlite3.connect(str(s.db_path)); conn.row_factory = sqlite3.Row
    h = dict(conn.execute("SELECT * FROM applications WHERE id=?", (app_h,)).fetchone())
    s_row = dict(conn.execute("SELECT * FROM applications WHERE id=?", (app_s,)).fetchone())
    u = dict(conn.execute("SELECT * FROM applications WHERE id=?", (app_u,)).fetchone())
    conn.close()
    ev_h = json.loads(h["evidence"])
    assert h["status"] == "submitted" and h["updated_at"] and h["submitted_at"] == "2026-12-24T22:53:42+00:00"
    assert ev_h["status"] == "submitted" and ev_h["record_status"] == "submitted"
    assert "blocker" not in ev_h
    assert any((h.get("previous") or {}).get("status") == "BLOCKED" for h in ev_h["history"])
    assert ev_h["submission"]["result"] == "submitted"
    ev_s = json.loads(s_row["evidence"])
    assert s_row["status"] == "withdrawn" and s_row["submitted_at"] is None
    assert ev_s["status"] == "withdrawn" and ev_s["record_status"] == "withdrawn"
    assert any("No application was submitted" in str((h.get("previous") or {}).get("blocker") or "")
               for h in ev_s["history"])
    # Unproven contradictory record is left untouched for manual review.
    assert u["status"] == "submitted" and json.loads(u["evidence"]).get("status") == "BLOCKED"

    # Second run is a no-op: fixed records are already normalized; only the
    # unproven record remains skipped.
    proc2 = subprocess.run(
        [sys.executable, str(script), "--config", str(cfg), "--apply"],
        capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    assert proc2.returncode == 0, proc2.stderr or proc2.stdout
    out2 = json.loads(proc2.stdout)
    assert out2["fixed"] == []
    assert len(out2["skipped"]) == 1
    conn = sqlite3.connect(str(s.db_path)); conn.row_factory = sqlite3.Row
    ev_h2 = json.loads(conn.execute("SELECT evidence FROM applications WHERE id=?", (app_h,)).fetchone()["evidence"])
    conn.close()
    assert len([x for x in ev_h2.get("history", []) if x.get("event") == "status_metadata_normalized"]) == 1


def test_migration_helper_rules_do_not_guess() -> None:
    spec = importlib.util.spec_from_file_location(
        "status_migration", ROOT / "scripts" / "fix_application_status_metadata.py"
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    assert mod._stale_fields({"status": "BLOCKED", "record_status": "applying"}, "submitted") == {
        "status": "BLOCKED", "record_status": "applying",
    }
    assert mod._stale_fields({"status": "submitted", "record_status": "submitted"}, "submitted") == {}
    ok, _ = mod._sufficient_evidence("submitted", {"status": "BLOCKED"}, "some notes")
    assert ok is False
    ok, _ = mod._sufficient_evidence("submitted", {
        "submission": {"result": "submitted", "confirmation_text": "Application submitted."},
    }, "")
    assert ok is True
    ok, _ = mod._sufficient_evidence("withdrawn", {"decision": "Owner instructed not to apply"}, "")
    assert ok is True
