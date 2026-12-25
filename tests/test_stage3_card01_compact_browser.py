"""Stage 3 card 01: compact default browser action responses + opt-in snapshots.

Covers byte caps on representative mock ATS pages, include_snapshot/browser_snapshot
full output, validation errors, ambiguous/confirmed submission evidence, upload
confirmation/failure evidence, and persistent evidence retrieval under the cap.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from mock_ats import start_mock_ats  # noqa: E402

from work_researcher.browser import (  # noqa: E402
    COMPACT_ACTION_MAX_BYTES,
    BrowserSession,
    _fit_compact_payload,
)
from work_researcher.config import load_settings  # noqa: E402
from work_researcher.server import create_server  # noqa: E402

CV_NAME = "Candidate_CV_Engineering_Geology.docx"
CV_BYTES = b"PK\x03\x04 synthetic docx fixture for stage 3 compact actions " * 20
MAX_3KB = 3072


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[general]\ndata_dir = "{(tmp_path / "data").as_posix()}"\n'
        f'cv_dir = "{(tmp_path / "cvs").as_posix()}"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n'
        '[browser]\nheadless = true\nchannel = "msedge"\ndefault_timeout_ms = 8000\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir.mkdir(parents=True, exist_ok=True)
    s.cv_dir.mkdir(parents=True, exist_ok=True)
    (s.cv_dir / CV_NAME).write_bytes(CV_BYTES)
    return s


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    return json.loads(raw) if isinstance(raw, str) else raw


async def _call(mcp, name: str, args: dict) -> tuple[dict, int]:
    res = await mcp.call_tool(name, args)
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    if not isinstance(raw, str):
        raw = json.dumps(raw, ensure_ascii=False, default=str)
    return json.loads(raw), len(raw.encode("utf-8"))


def _json_bytes(payload: dict) -> int:
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _el(snapshot: dict, *, tag=None, name=None, etype=None):
    for e in snapshot.get("elements") or []:
        if tag and e.get("tag") != tag:
            continue
        if name is not None and e.get("name") != name:
            continue
        if etype and (e.get("type") or "").lower() != etype:
            continue
        return e
    raise AssertionError(f"element not found: {tag} {name} {etype}: {snapshot.get('elements')[:15]}")


@pytest.fixture
async def env(tmp_path: Path):
    srv = start_mock_ats()
    s = _settings(tmp_path)
    mcp, _ = create_server(s)
    yield s, mcp, tmp_path, srv
    try:
        await _call(mcp, "browser_close", {})
    finally:
        srv.close()


def _assert_compact(payload: dict, raw_bytes: int) -> None:
    assert raw_bytes <= MAX_3KB, (raw_bytes, payload)
    assert _json_bytes(payload) <= MAX_3KB, (_json_bytes(payload), payload)
    assert payload.get("snapshot_omitted") is True
    assert "elements" not in payload
    assert "browser_snapshot" in (payload.get("include_snapshot_hint") or "")
    assert "include_snapshot" in (payload.get("include_snapshot_hint") or "")


async def test_compact_defaults_snapshot_opt_in_and_browser_snapshot(env) -> None:
    _s, mcp, _tmp, srv = env

    compact, raw = await _call(mcp, "browser_open", {"url": srv.base_url + "/large"})
    _assert_compact(compact, raw)
    assert compact["action"] == "open" and compact["ok"] is True
    assert compact["url"].endswith("/large") and compact["title"] == "Large form"
    assert compact["http_status"] == 200 and compact["navigation"]["ok"] is True
    assert compact["summary"]["inputs"] >= 80
    assert compact["summary"]["validation_error_count"] == 0

    full, full_raw = await _call(mcp, "browser_open", {
        "url": srv.base_url + "/large", "include_snapshot": True,
    })
    assert full_raw > raw, (full_raw, raw)
    assert full_raw > 3000
    assert full.get("elements") and full.get("text")
    assert full.get("elements_total", 0) > len(full.get("elements") or [])
    assert full.get("compacted") is True and "details_hint" in full

    snap, snap_raw = await _call(mcp, "browser_snapshot", {"text_chars": 1200})
    assert snap.get("error") is None
    assert snap.get("elements") and snap.get("text")
    assert snap.get("url").endswith("/large")
    assert snap_raw <= 40_000

    # navigation/HTTP failures stay explicit in compact mode
    missing, missing_raw = await _call(mcp, "browser_open", {"url": srv.base_url + "/missing"})
    _assert_compact(missing, missing_raw)
    assert missing["http_status"] == 404
    assert missing["navigation"]["ok"] is False
    assert missing["navigation"]["status"] == "http_error"
    assert missing["title"] == "Not found"

    # set: compact default vs include_snapshot=True
    opened, _ = await _call(mcp, "browser_open", {
        "url": srv.base_url + "/simple", "include_snapshot": True,
    })
    name_ref = _el(opened, tag="input", name="Full name")["n"]
    email_ref = _el(opened, tag="input", name="Email")["n"]
    set_compact, set_raw = await _call(mcp, "browser_set", {
        "n": name_ref, "value": "Compact Candidate",
    })
    _assert_compact(set_compact, set_raw)
    assert set_compact["action"] == "set"
    assert set_compact["field"]["ref"] == name_ref
    assert set_compact["field"]["value"] == "Compact Candidate"
    assert set_compact["summary"]["inputs"] >= 3

    set_full, _ = await _call(mcp, "browser_set", {
        "n": email_ref, "value": "compact@example.test", "include_snapshot": True,
    })
    assert set_full.get("elements") and "text" in set_full
    assert _el(set_full, tag="input", name="Email")["value"] == "compact@example.test"

    # click: compact default vs include_snapshot=True (non-submit action)
    stale, _ = await _call(mcp, "browser_open", {
        "url": srv.base_url + "/stale", "include_snapshot": True,
    })
    shuffle_ref = _el(stale, tag="button", name="Shuffle layout")["n"]
    click_compact, click_raw = await _call(mcp, "browser_click", {"n": shuffle_ref})
    _assert_compact(click_compact, click_raw)
    assert click_compact["action"] == "click"
    assert click_compact["target"]["text"] == "Shuffle layout"
    assert click_compact["state_changed"] is True
    assert "submission" not in click_compact  # never infer submission from an ordinary click

    stale2, _ = await _call(mcp, "browser_open", {
        "url": srv.base_url + "/stale", "include_snapshot": True,
    })
    shuffle_ref2 = _el(stale2, tag="button", name="Shuffle layout")["n"]
    click_full, _ = await _call(mcp, "browser_click", {
        "n": shuffle_ref2, "include_snapshot": True,
    })
    assert click_full.get("elements") and "Layout updated" in (click_full.get("text") or "")


async def test_compact_validation_ambiguous_and_confirmed_submission(env) -> None:
    _s, mcp, _tmp, srv = env

    # Validation errors are actionable and never reported as confirmed.
    val_open, _ = await _call(mcp, "browser_open", {
        "url": srv.base_url + "/validation-submit", "include_snapshot": True,
    })
    submit_ref = _el(val_open, tag="button", name="Submit application")["n"]
    val_click, val_raw = await _call(mcp, "browser_click", {"n": submit_ref})
    _assert_compact(val_click, val_raw)
    assert val_click["submission"]["status"] == "blocked_validation"
    assert val_click["submission"]["confirmed"] is False
    assert any("Please enter your email" in e for e in val_click["summary"]["validation_errors"])
    assert len(srv.state["submissions"]) == 0

    # A page change without explicit confirmation text is ambiguous, not success.
    amb_open, _ = await _call(mcp, "browser_open", {
        "url": srv.base_url + "/ambiguous-submit", "include_snapshot": True,
    })
    amb_submit = _el(amb_open, tag="button", name="Submit application")["n"]
    amb_click, amb_raw = await _call(mcp, "browser_click", {"n": amb_submit})
    _assert_compact(amb_click, amb_raw)
    assert amb_click["submission"]["status"] == "ambiguous"
    assert amb_click["submission"]["confirmed"] is False
    assert "do not record as submitted" in amb_click["submission"]["reason"]
    assert amb_click["url"].endswith("/submit-ambiguous")
    amb_sub = srv.state["submissions"][-1]
    assert amb_sub["fields"]["flow"] == "ambiguous"

    # Confirmed submission keeps confirmation text, reference and URL evidence.
    ok_open, _ = await _call(mcp, "browser_open", {
        "url": srv.base_url + "/simple", "include_snapshot": True,
    })
    ok_submit = _el(ok_open, tag="button", name="Submit application")["n"]
    ok_click, ok_raw = await _call(mcp, "browser_click", {"n": ok_submit})
    _assert_compact(ok_click, ok_raw)
    sub = ok_click["submission"]
    assert sub["status"] == "confirmed" and sub["confirmed"] is True
    assert "Application complete" in sub["confirmation_text"]
    assert "application has been received" in sub["confirmation_text"]
    assert sub["reference"] == "APP-2026-0042"
    assert sub["url"].endswith("/submit")
    assert "submission" in ok_click and len(srv.state["submissions"]) >= 2


def test_compact_cap_persists_and_retrieves_critical_evidence(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    huge_confirmation = "Application complete. " + ("Confirmation details. " * 500)
    payload = {
        "ok": True,
        "action": "click",
        "url": "https://example.test/apply/" + ("x" * 1500),
        "title": "Application complete",
        "summary": {"inputs": 0, "buttons": 0, "links": 0, "file_inputs": 0,
                    "validation_errors": [], "validation_error_count": 0,
                    "frames": 1, "inaccessible_frames": 0, "text_chars": 100},
        "submission": {
            "status": "confirmed",
            "confirmed": True,
            "confirmation_text": huge_confirmation,
            "reference": "APP-REF-998877",
            "url": "https://example.test/confirmation",
            "evidence_kind": "confirmation_text",
        },
        "upload": {
            "ok": True, "confirmed": True, "status": "confirmed",
            "filename": CV_NAME, "document_filename": "Candidate_CV_Engineering_Geology.pdf",
            "evidence": "converted_preview", "processing_state": "done",
            "message": "File attached and verified. " * 100,
            "preview_text": "Preview text. " * 100,
            "input_files": [{"name": CV_NAME, "size": len(CV_BYTES)}],
            "sha256": "a" * 64,
        },
        "snapshot_omitted": True,
        "include_snapshot_hint": "call browser_snapshot() or pass include_snapshot=true",
    }
    evidence = {"action": "click", "snapshot": {"elements": [{"n": 1}], "text": "full"},
                "summary": payload["summary"]}
    fitted = _fit_compact_payload(
        payload, settings=s, action="click", full_evidence=evidence,
        max_bytes=COMPACT_ACTION_MAX_BYTES,
    )
    assert _json_bytes(fitted) <= COMPACT_ACTION_MAX_BYTES
    assert fitted["trimmed"] is True
    assert fitted["submission"]["status"] == "confirmed"
    assert fitted["submission"]["reference"] == "APP-REF-998877"
    assert fitted["submission"]["confirmation_text"]
    assert fitted["upload"]["confirmed"] is True
    assert fitted["upload"]["filename"] == CV_NAME
    assert fitted["upload"]["evidence"] == "converted_preview"
    ref = fitted["evidence_ref"]["ref"]
    import asyncio

    session = BrowserSession(SimpleNamespace(data_dir=s.data_dir))
    data = asyncio.run(session.get_evidence(ref))
    assert data["evidence_ref"] == ref
    assert data["evidence"]["snapshot"]["text"] == "full"
    assert data["evidence"]["action"] == "click"


async def test_compact_upload_success_failure_and_snapshot_opt_in(env) -> None:
    _s, mcp, tmp_path, srv = env
    cv_path = str(tmp_path / "cvs" / CV_NAME)

    opened, _ = await _call(mcp, "browser_open", {
        "url": srv.base_url + "/simple", "include_snapshot": True,
    })
    file_ref = _el(opened, tag="input", etype="file")["n"]
    up, up_raw = await _call(mcp, "browser_upload", {"n": file_ref, "file_path": cv_path})
    _assert_compact(up, up_raw)
    u = up["upload"]
    assert u["confirmed"] is True and u["status"] == "confirmed"
    assert u["filename"] == CV_NAME and u["method"] == "set_input_files"
    assert u["size"] == len(CV_BYTES) and len(u["sha256"]) == 64
    assert up["summary"]["inputs"] >= 1

    rej_open, _ = await _call(mcp, "browser_open", {
        "url": srv.base_url + "/smart-apply?mode=reject", "include_snapshot": True,
    })
    rej_ref = _el(rej_open, tag="input", etype="file")["n"]
    rej, rej_raw = await _call(mcp, "browser_upload", {"n": rej_ref, "file_path": cv_path})
    _assert_compact(rej, rej_raw)
    ru = rej["upload"]
    assert ru["confirmed"] is False and ru["status"] == "rejected"
    assert ru["evidence"] == "explicit_error" and "unsupported" in ru["error"].lower()

    full_open, _ = await _call(mcp, "browser_open", {
        "url": srv.base_url + "/simple", "include_snapshot": True,
    })
    full_ref = _el(full_open, tag="input", etype="file")["n"]
    up_full, _ = await _call(mcp, "browser_upload", {
        "n": full_ref, "file_path": cv_path, "include_snapshot": True,
    })
    assert up_full.get("elements") and "text" in up_full
    assert up_full["upload"]["confirmed"] is True
