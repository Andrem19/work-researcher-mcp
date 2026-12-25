"""v0.3.1 submission permission, confirmation, CV identity, idempotency and mock E2E (card 07)."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from mock_ats import start_mock_ats  # noqa: E402

from work_researcher import dedup, persistence as db  # noqa: E402
from work_researcher import submission as submission_mod  # noqa: E402
from work_researcher.config import load_settings  # noqa: E402
from work_researcher.domain import JobCard  # noqa: E402
from work_researcher.server import create_server  # noqa: E402

CV_NAME = "Candidate_CV_Engineering_Geology.docx"
CV_BYTES = b"PK\x03\x04 synthetic CV fixture for submission integrity tests " * 25
WRONG_CV_NAME = "Candidate_CV_Software_Engineering.docx"
LETTER_NAME = "Cover_Letter_Mock.docx"


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[general]\ndata_dir = "data"\ncv_dir = "cvs"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\nstill_in_education = false\n'
        '[browser]\nheadless = true\nchannel = "msedge"\ndefault_timeout_ms = 8000\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir = tmp_path / "data"
    s.cv_dir = tmp_path / "cvs"
    s.db_path = s.data_dir / "test.db"
    return s


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, tuple):
        raw = raw[0]
    return json.loads(raw) if isinstance(raw, str) else raw


async def _seed_case(tmp_path: Path, *, url: str | None = "https://example.test/jobs/1",
                     title: str = "Graduate Engineering Geologist",
                     company: str = "Mock Employer Ltd"):
    s = _settings(tmp_path)
    (tmp_path / "cvs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "cvs" / CV_NAME).write_bytes(CV_BYTES)
    (tmp_path / "cvs" / WRONG_CV_NAME).write_bytes(CV_BYTES + b"software")
    (tmp_path / "cvs" / LETTER_NAME).write_bytes(CV_BYTES + b"letter")
    async with db.connect(s.db_path) as conn:
        card = JobCard(
            source="reed", source_job_id="57712345",
            url=url or "https://example.test/jobs/1", apply_url=url or "https://example.test/jobs/1",
            title=title, company=company, location_text="Blackpool",
            description="Entry level graduate engineering geologist role with ground investigation.",
            extra={"vacancy_closed": False, "closed_checked_at": "2026-12-23T22:00:00+00:00"},
        )
        decs, rmap, _ = dedup.resolution_map_detailed([card], [])
        hm = await db.upsert_jobs(conn, [card], rmap, decisions=decs)
        job_id = hm[decs[0]["card_hash"]][0]
        await db.upsert_cv(conn, {
            "id": "cv_geo", "filename": CV_NAME, "path": str(tmp_path / "cvs" / CV_NAME),
            "full_text": "BSc Geology. Ground investigation. Full UK driving licence. Candidate CV.",
            "tags": "['engineering_geology']", "doc_type": "cv", "purpose": "engineering_geology",
        })
        await db.upsert_cv(conn, {
            "id": "cv_sw", "filename": WRONG_CV_NAME,
            "path": str(tmp_path / "cvs" / WRONG_CV_NAME),
            "full_text": "BSc Computer Science. Python SQL.", "tags": "['software_engineering']",
            "doc_type": "cv", "purpose": "software_engineering",
        })
        await db.upsert_cv(conn, {
            "id": "cv_letter", "filename": LETTER_NAME,
            "path": str(tmp_path / "cvs" / LETTER_NAME),
            "full_text": "Dear Hiring Team, I am writing to apply.",
            "tags": "[]", "doc_type": "cover_letter", "purpose": "cover_letter",
        })
        await conn.commit()
    mcp, _ = create_server(s)
    return s, mcp, job_id


def _valid_submit_args(app_id: str, **over):
    base = {
        "application_id": app_id, "status": "submitted", "user_confirmed": True,
        "confirmation_text": "Application complete — Thank you for your application. Your application has been received.",
        "confirmed_employer": "Mock Employer Ltd",
        "confirmed_job_title": "Graduate Engineering Geologist",
        "confirmed_requisition_id": "REQ-9061",
        "actual_cv_id": "cv_geo",
        "actual_cv_filename": CV_NAME,
        "idempotency_key": "submit-key-1",
        "evidence": {"confirmation_url": "https://example.test/confirm/9061"},
    }
    base.update(over)
    return base


async def test_permission_required_and_cv_change_in_draft(tmp_path: Path) -> None:
    s, mcp, job_id = await _seed_case(tmp_path)
    # Without explicit permission: no application row is created.
    denied = _payload(await mcp.call_tool("start_application", {"job_id": job_id, "cv_id": "cv_geo"}))
    assert denied["ok"] is False and denied["needs_user_permission"] is True
    assert denied["job"]["id"] == job_id and denied["history_preflight"]["confirmed"] == []
    async with db.connect(s.db_path) as conn:
        cur = await conn.execute("SELECT COUNT(*) FROM applications")
        assert (await cur.fetchone())[0] == 0

    started = _payload(await mcp.call_tool("start_application", {
        "job_id": job_id, "cv_id": "cv_geo", "user_confirmed": True,
    }))
    assert started["ok"] is True and started["already_exists"] is False
    app_id = started["plan"]["application_id"]
    plan = started["plan"]
    assert plan["planned_cv"]["id"] == "cv_geo" and plan["cv"]["id"] == "cv_geo"
    assert plan["history_check"]["confirmed"] == []
    # Missing profile facts are asked, never invented.
    qtext = " ".join(plan["questions_for_user"]).lower()
    assert "right-to-work" in qtext and "salary expectation" in qtext and "notice period" in qtext
    assert "equal-opportunities" in qtext
    assert "right_to_work_docs" not in plan["applicant"]
    assert "salary_expectation" not in plan["applicant"]
    assert "notice_period" not in plan["applicant"]

    # Correcting CV in the existing draft uses the same application row.
    changed = _payload(await mcp.call_tool("start_application", {
        "job_id": job_id, "cv_id": "cv_sw", "user_confirmed": True,
    }))
    assert changed["ok"] is True and changed["already_exists"] is True and changed["cv_updated"] is True
    assert changed["application_id"] == app_id
    assert changed["cv"]["id"] == "cv_sw"
    async with db.connect(s.db_path) as conn:
        cur = await conn.execute("SELECT COUNT(*) FROM applications")
        assert (await cur.fetchone())[0] == 1
        cur = await conn.execute("SELECT cv_id, actual_cv_id, status FROM applications WHERE id=?", (app_id,))
        row = await cur.fetchone()
        assert row["cv_id"] == "cv_sw" and row["actual_cv_id"] is None and row["status"] == "planned"

    # Reject cover letter as CV during draft correction.
    bad = _payload(await mcp.call_tool("start_application", {
        "job_id": job_id, "cv_id": "cv_letter", "user_confirmed": True,
    }))
    assert bad["ok"] is False and "not a CV" in bad["error"]


async def test_confirmation_validation_mismatch_and_cv_identity(tmp_path: Path) -> None:
    s, mcp, job_id = await _seed_case(tmp_path)
    started = _payload(await mcp.call_tool("start_application", {
        "job_id": job_id, "cv_id": "cv_geo", "user_confirmed": True,
    }))
    app_id = started["plan"]["application_id"]

    async def status_now():
        async with db.connect(s.db_path) as conn:
            cur = await conn.execute(
                "SELECT status, submitted_at, actual_cv_id, actual_cv_filename FROM applications WHERE id=?",
                (app_id,),
            )
            return dict(await cur.fetchone())

    # Missing explicit permission refused even with positive confirmation.
    r = _payload(await mcp.call_tool("record_application", _valid_submit_args(app_id, user_confirmed=False)))
    assert r["ok"] is False and r["code"] == "explicit_permission_required"
    assert (await status_now())["status"] == "planned"

    # Wrong employer refused.
    r = _payload(await mcp.call_tool("record_application", _valid_submit_args(app_id, confirmed_employer="Other Corp Ltd")))
    assert r["ok"] is False and r["code"] == "confirmation_employer_mismatch"
    assert (await status_now())["status"] == "planned"

    # Wrong title refused.
    r = _payload(await mcp.call_tool("record_application", _valid_submit_args(app_id, confirmed_job_title="Senior Principal Geologist")))
    assert r["ok"] is False and r["code"] == "confirmation_title_mismatch"
    assert (await status_now())["status"] == "planned"

    # Non-CV document rejected.
    r = _payload(await mcp.call_tool("record_application", _valid_submit_args(app_id, actual_cv_id="cv_letter", actual_cv_filename=LETTER_NAME)))
    assert r["ok"] is False and r["code"] == "not_a_cv"

    # CV id and filename disagree -> refused.
    r = _payload(await mcp.call_tool("record_application", _valid_submit_args(app_id, actual_cv_id="cv_geo", actual_cv_filename=WRONG_CV_NAME)))
    assert r["ok"] is False and r["code"] in ("actual_cv_mismatch", "unknown_actual_cv")
    assert (await status_now())["status"] == "planned"

    # Missing actual CV -> refused (planned cv_id is NOT silently treated as actual).
    r = _payload(await mcp.call_tool("record_application", _valid_submit_args(app_id, actual_cv_id=None, actual_cv_filename=None)))
    assert r["ok"] is False and r["code"] == "actual_cv_required"

    # Truncated/PDF-like actual filename resolves to the real CV.
    async with db.connect(s.db_path) as conn:
        cv_meta, err = await submission_mod.resolve_actual_cv(
            conn, None, "Candidate_CV_Engineering_Geol.pdf"
        )
    assert err is None and cv_meta["id"] == "cv_geo"

    # Valid positive confirmation succeeds with exact actual CV.
    ok = _payload(await mcp.call_tool("record_application", _valid_submit_args(app_id)))
    assert ok["ok"] is True and ok["status"] == "submitted"
    st = await status_now()
    assert st["status"] == "submitted" and st["submitted_at"]
    assert st["actual_cv_id"] == "cv_geo" and st["actual_cv_filename"] == CV_NAME
    async with db.connect(s.db_path) as conn:
        cur = await conn.execute("SELECT evidence FROM applications WHERE id=?", (app_id,))
        ev = json.loads((await cur.fetchone())["evidence"])
    assert ev["submission"]["user_confirmed"] is True
    assert ev["submission"]["actual_cv_id"] == "cv_geo"
    assert ev["submission"]["confirmed_employer"] == "Mock Employer Ltd"
    assert ev["submission"]["idempotency_key"] == "submit-key-1"


async def test_unknown_confirmation_pending_verification_and_recovery(tmp_path: Path) -> None:
    s, mcp, job_id = await _seed_case(tmp_path)
    started = _payload(await mcp.call_tool("start_application", {
        "job_id": job_id, "cv_id": "cv_geo", "user_confirmed": True,
    }))
    app_id = started["plan"]["application_id"]
    pending_args = _valid_submit_args(
        app_id, confirmation_text="We are processing your request. Please wait...",
        idempotency_key="pending-key-1",
    )
    r = _payload(await mcp.call_tool("record_application", pending_args))
    assert r["ok"] is False and r["status"] == "pending_verification"
    assert r["needs_verification"] is True and r["code"] == "confirmation_not_positive"
    async with db.connect(s.db_path) as conn:
        cur = await conn.execute("SELECT status, submitted_at FROM applications WHERE id=?", (app_id,))
        row = await cur.fetchone()
        assert row["status"] == "pending_verification" and row["submitted_at"] is None
        cur = await conn.execute("SELECT COUNT(*) FROM applications")
        assert (await cur.fetchone())[0] == 1

    # check_applied warns and start_application does not create a duplicate.
    chk = _payload(await mcp.call_tool("check_applied", {"job_ids": [job_id]}))
    assert chk["results"][0]["prior_application"] is True
    assert "do NOT resubmit" in chk["results"][0]["verdict"]
    again = _payload(await mcp.call_tool("start_application", {
        "job_id": job_id, "cv_id": "cv_geo", "user_confirmed": True,
    }))
    assert again["already_exists"] is True
    assert "do not submit again" in " ".join(again.get("cautions", [])).lower()

    # Negative/explicit failure does not become submitted either.
    # (tested on a fresh app via another job to keep the pending recovery intact)

    # Later: positive confirmation for the SAME application recovers pending -> submitted.
    recovered = _payload(await mcp.call_tool("record_application", _valid_submit_args(
        app_id, idempotency_key="pending-key-1",
        confirmation_text="Application has been submitted successfully. Thank you for your application.",
    )))
    assert recovered["ok"] is True and recovered["status"] == "submitted"
    async with db.connect(s.db_path) as conn:
        cur = await conn.execute("SELECT status, submitted_at FROM applications WHERE id=?", (app_id,))
        row = await cur.fetchone()
        assert row["status"] == "submitted" and row["submitted_at"]
        cur = await conn.execute("SELECT COUNT(*) FROM applications")
        assert (await cur.fetchone())[0] == 1
    submitted_at = recovered["application"]["submitted_at"]

    # Repeated positive call is idempotent; submitted_at and row count unchanged.
    replay = _payload(await mcp.call_tool("record_application", _valid_submit_args(
        app_id, idempotency_key="pending-key-1",
        confirmation_text="Application has been submitted successfully. Thank you for your application.",
    )))
    assert replay["ok"] is True and replay["idempotent_replay"] is True
    assert replay["application"]["submitted_at"] == submitted_at
    async with db.connect(s.db_path) as conn:
        cur = await conn.execute("SELECT COUNT(*) FROM applications")
        assert (await cur.fetchone())[0] == 1


async def test_foreign_confirmation_duplicate_and_supplemental_evidence(tmp_path: Path) -> None:
    s, mcp, job_id = await _seed_case(tmp_path)
    started = _payload(await mcp.call_tool("start_application", {
        "job_id": job_id, "cv_id": "cv_geo", "user_confirmed": True,
    }))
    app_id = started["plan"]["application_id"]
    ok = _payload(await mcp.call_tool("record_application", _valid_submit_args(app_id)))
    assert ok["ok"] is True
    submitted_at = ok["application"]["submitted_at"]
    async with db.connect(s.db_path) as conn:
        cur = await conn.execute("SELECT evidence FROM applications WHERE id=?", (app_id,))
        evidence_before = (await cur.fetchone())["evidence"]

    # Foreign/different confirmation on an already submitted application is refused.
    r = _payload(await mcp.call_tool("record_application", _valid_submit_args(
        app_id, confirmed_employer="Foreign Employer Ltd",
    )))
    assert r["ok"] is False and r["code"] == "duplicate_or_foreign_confirmation"
    r2 = _payload(await mcp.call_tool("record_application", _valid_submit_args(
        app_id, confirmation_text="Application received for another role. Thank you for your application.",
    )))
    assert r2["ok"] is False and r2["code"] == "duplicate_or_foreign_confirmation"
    async with db.connect(s.db_path) as conn:
        cur = await conn.execute("SELECT evidence, submitted_at, status FROM applications WHERE id=?", (app_id,))
        row = await cur.fetchone()
        assert row["evidence"] == evidence_before and row["submitted_at"] == submitted_at
        assert row["status"] == "submitted"

    # Same confirmation with supplemental evidence merges into same row, no duplicate.
    r3 = _payload(await mcp.call_tool("record_application", _valid_submit_args(
        app_id, evidence={"email_confirmation_id": "MOCK-EMAIL-42"},
    )))
    assert r3["ok"] is True and r3["already_recorded"] is True and r3["supplemental_update"] is True
    assert r3["application"]["submitted_at"] == submitted_at
    async with db.connect(s.db_path) as conn:
        cur = await conn.execute("SELECT evidence FROM applications WHERE id=?", (app_id,))
        ev = json.loads((await cur.fetchone())["evidence"])
        assert ev.get("confirmation_text") and ev["submission"]["idempotency_key"] == "submit-key-1"

    # A second local application row for the same job cannot be marked submitted.
    async with db.connect(s.db_path) as conn:
        second_id = await db.create_application(conn, job_id, "cv_geo", "duplicate draft")
        await conn.commit()
    dup = _payload(await mcp.call_tool("record_application", _valid_submit_args(second_id)))
    assert dup["ok"] is False and dup["code"] == "duplicate_application_detected"
    async with db.connect(s.db_path) as conn:
        cur = await conn.execute("SELECT COUNT(*) FROM applications WHERE job_id=? AND status='submitted'", (job_id,))
        assert (await cur.fetchone())[0] == 1


def test_confirmation_classifier_cases() -> None:
    assert submission_mod.classify_confirmation(
        "Application complete — Thank you for your application."
    ) == "positive"
    assert submission_mod.classify_confirmation("Session expired, please try again") == "negative"
    assert submission_mod.classify_confirmation("Processing... result unknown") == "unknown"
    assert submission_mod.classify_confirmation("") == "unknown"
    assert submission_mod.classify_confirmation(
        "Application has been received; an error occurred in the email notification"
    ) == "ambiguous"
    assert submission_mod.classify_confirmation("", portal_status="failed") == "negative"


async def test_mock_ats_end_to_end_submission_via_browser_tools(tmp_path: Path) -> None:
    srv = start_mock_ats()
    metrics = {"browser_calls": 0, "bash_calls": 0, "manual_interventions": 0}
    t0 = time.monotonic()
    mcp = None
    try:
        s, mcp, job_id = await _seed_case(
            tmp_path, url=srv.base_url + "/simple",
            title="Graduate Engineering Geologist", company="Mock Employer Ltd",
        )
        def call_count():
            metrics["browser_calls"] += 1
        started = _payload(await mcp.call_tool("start_application", {
            "job_id": job_id, "cv_id": "cv_geo", "user_confirmed": True,
        }))
        assert started["ok"] is True
        app_id = started["plan"]["application_id"]
        cv_path = str(tmp_path / "cvs" / CV_NAME)

        snap = _payload(await mcp.call_tool("browser_open", {
            "url": srv.base_url + "/simple", "include_snapshot": True,
        }))
        call_count()
        def el(snapshot, tag, name=None, etype=None):
            for e in snapshot.get("elements") or []:
                if e.get("tag") != tag:
                    continue
                if name and e.get("name") != name:
                    continue
                if etype and (e.get("type") or "") != etype:
                    continue
                return e
            raise AssertionError(snapshot.get("elements"))
        name_ref = el(snap, "input", name="Full name")["n"]
        email_ref = el(snap, "input", name="Email")["n"]
        file_ref = el(snap, "input", etype="file")["n"]
        for name, args in (
            ("browser_set", {"n": name_ref, "value": "Mock Applicant"}),
            ("browser_set", {"n": email_ref, "value": "mock@example.test"}),
            ("browser_upload", {"n": file_ref, "file_path": cv_path, "include_snapshot": True}),
        ):
            res = _payload(await mcp.call_tool(name, args))
            call_count()
            if name == "browser_upload":
                assert res["upload"]["confirmed"] is True
                uploaded = res
        submit_ref = el(uploaded, "button", name="Submit application")["n"]
        res = _payload(await mcp.call_tool("browser_click", {"n": submit_ref}))
        call_count()
        done = _payload(await mcp.call_tool("browser_wait", {"text": "Application complete"}))
        call_count()
        confirmation_text = done.get("text") or ""
        assert "Application complete" in confirmation_text
        elapsed_form = time.monotonic() - t0
        recorded = _payload(await mcp.call_tool("record_application", {
            "application_id": app_id, "status": "submitted", "user_confirmed": True,
            "confirmation_text": confirmation_text,
            "confirmed_employer": "Mock Employer Ltd",
            "confirmed_job_title": "Graduate Engineering Geologist",
            "confirmed_requisition_id": "MOCK-REQ-1",
            "actual_cv_id": "cv_geo", "actual_cv_filename": CV_NAME,
            "idempotency_key": "mock-e2e-1",
            "evidence": {"confirmation_url": (done.get("url") or ""),
                         "browser_upload_method": uploaded["upload"]["method"]},
        }))
        assert recorded["ok"] is True and recorded["status"] == "submitted"
        elapsed_confirm = time.monotonic() - t0
        subs = srv.state["submissions"]
        assert len(subs) == 1
        assert subs[0]["fields"]["full_name"] == "Mock Applicant"
        assert subs[0]["files"]["cv_file"]["filename"] == CV_NAME
        assert subs[0]["files"]["cv_file"]["size"] == len(CV_BYTES)
        assert subs[0]["files"]["cv_file"]["sha256"] == uploaded["upload"]["sha256"]
        # statuses persisted: one submitted row, correct actual CV
        async with db.connect(s.db_path) as conn:
            cur = await conn.execute(
                "SELECT status, actual_cv_id, actual_cv_filename, submitted_at FROM applications WHERE id=?",
                (app_id,),
            )
            row = dict(await cur.fetchone())
        assert row["status"] == "submitted" and row["actual_cv_id"] == "cv_geo"
        assert row["actual_cv_filename"] == CV_NAME and row["submitted_at"]
        # repeat billing: second check_applied sees it; start refuses; repeat record idempotent.
        chk = _payload(await mcp.call_tool("check_applied", {"job_ids": [job_id]}))
        assert chk["results"][0]["prior_application"] is True
        again = _payload(await mcp.call_tool("start_application", {"job_id": job_id, "user_confirmed": True}))
        assert again["already_exists"] is True
        metrics.update({
            "seconds_form_ready": round(elapsed_form, 2),
            "seconds_confirmation_and_record": round(elapsed_confirm, 2),
            "bash_calls": 0,
            "actual_cv_filename": row["actual_cv_filename"],
            "status": row["status"],
            "upload_method": uploaded["upload"]["method"],
            "mock_confirmation_sha256_matched": True,
            "note": "Mock ATS submission (not a real Stantec/employer submission)",
        })
        out = os.environ.get("CARD07_METRICS_PATH")
        if out:
            Path(out).write_text(json.dumps(metrics, indent=2, ensure_ascii=False), encoding="utf-8")
    finally:
        try:
            await mcp.call_tool("browser_close", {})
        except Exception:
            pass
        srv.close()


async def test_cli_selftest_passes_with_permission_guard(tmp_path: Path) -> None:
    import subprocess
    import sys

    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[general]\ndata_dir = "{(tmp_path / "data").as_posix()}"\n'
        f'cv_dir = "{(tmp_path / "cvs").as_posix()}"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n',
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["WORK_RESEARCHER_CONFIG"] = str(cfg)
    env["WORK_RESEARCHER_PROFILE"] = ""
    proc = subprocess.run(
        [
            sys.executable, "-c",
            "import sys; from work_researcher.cli import main; "
            "sys.argv = ['work-researcher', 'selftest']; raise SystemExit(main())",
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SELFTEST OK" in proc.stdout
