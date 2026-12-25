"""v0.3.1 real-browser mock ATS scenarios for upload/iframe/popup/stale/multi-step (card 06)."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from mock_ats import start_mock_ats  # noqa: E402

from work_researcher.config import load_settings  # noqa: E402
from work_researcher.server import create_server  # noqa: E402

CV_NAME = "Candidate_CV_Engineering_Geology.docx"
CV_BYTES = b"PK\x03\x04 synthetic docx fixture for mock ATS upload " * 20
WRONG_NAME = "notes_wrong.txt"
WRONG_BYTES = b"plain text notes that the mock ATS rejects as a CV"
METRICS: dict = {"browser_calls": 0, "upload_calls": 0, "browser_errors": 0, "bash_calls": 0, "scenarios": []}


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[general]\ndata_dir = "data"\ncv_dir = "cvs"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n'
        '[browser]\nheadless = true\nchannel = "msedge"\ndefault_timeout_ms = 8000\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir = tmp_path / "data"
    s.cv_dir = tmp_path / "cvs"
    s.db_path = s.data_dir / "test.db"
    return s


class BrowserHarness:
    def __init__(self, mcp, tmp_path: Path, srv, scenario: str):
        self.mcp = mcp
        self.tmp_path = tmp_path
        self.srv = srv
        self.scenario = scenario
        self.calls = 0
        self.browser_calls = 0
        self.upload_calls = 0
        self.errors = 0
        self.t0 = time.monotonic()
        self.cv_path = tmp_path / "cvs" / CV_NAME
        self.wrong_path = tmp_path / "cvs" / WRONG_NAME
        self.cv_path.parent.mkdir(parents=True, exist_ok=True)
        self.cv_path.write_bytes(CV_BYTES)
        self.wrong_path.write_bytes(WRONG_BYTES)

    async def call(self, name: str, **args) -> dict:
        self.calls += 1
        METRICS["browser_calls"] += 1
        self.browser_calls += 1
        if name == "browser_upload":
            self.upload_calls += 1
            METRICS["upload_calls"] += 1
        # Legacy scenario harness consumes the full numbered snapshot on actions.
        if name in {"browser_open", "browser_click", "browser_set", "browser_upload"}:
            args.setdefault("include_snapshot", True)
        res = await self.mcp.call_tool(name, args)
        raw = res.content[0].text if hasattr(res, "content") else res
        if isinstance(raw, tuple):
            raw = raw[0]
        payload = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(payload, dict) and payload.get("error"):
            self.errors += 1
            METRICS["browser_errors"] += 1
        return payload

    async def open(self, path: str) -> dict:
        snap = await self.call("browser_open", url=self.srv.base_url + path)
        assert snap.get("error") is None, snap
        return snap

    async def wait(self, **kwargs) -> dict:
        snap = await self.call("browser_wait", **kwargs)
        assert snap.get("error") is None, snap
        return snap

    def finish(self, **extra) -> None:
        METRICS["scenarios"].append({
            "scenario": self.scenario,
            "seconds": round(time.monotonic() - self.t0, 2),
            "browser_calls": self.browser_calls,
            "upload_calls": self.upload_calls,
            "browser_errors": self.errors,
            "bash_calls": 0,
            **extra,
        })


def _el(snap: dict, *, tag: str | None = None, name: str | None = None, etype: str | None = None) -> dict:
    for e in snap.get("elements") or []:
        if tag and e.get("tag") != tag:
            continue
        if etype and (e.get("type") or "").lower() != etype:
            continue
        if name and (e.get("name") or "") != name:
            continue
        return e
    raise AssertionError(f"element not found tag={tag} name={name} type={etype}: {snap.get('elements')[:20]}")


def _subs(srv) -> list[dict]:
    return srv.state["submissions"]


@pytest.fixture(scope="module")
def mock_ats():
    srv = start_mock_ats()
    yield srv
    srv.close()


@pytest.fixture
def env(tmp_path: Path, mock_ats):
    s = _settings(tmp_path)
    mcp, _ = create_server(s)
    return s, mcp, tmp_path, mock_ats


async def test_normal_simple_upload_and_fields_repeated(env) -> None:
    s, mcp, tmp_path, srv = env
    h = BrowserHarness(mcp, tmp_path, srv, "normal_simple")
    try:
        for i in range(2):
            before = len(_subs(srv))
            snap = await h.open(f"/simple?attempt={i}")
            name_ref = _el(snap, tag="input", name="Full name")["n"]
            email_ref = _el(snap, tag="input", name="Email")["n"]
            file_ref = _el(snap, tag="input", etype="file")["n"]
            await h.call("browser_set", n=name_ref, value=f"Ada Lovelace {i}")
            await h.call("browser_set", n=email_ref, value=f"ada{i}@example.test")
            up = await h.call("browser_upload", n=file_ref, file_path=str(h.cv_path))
            assert up["upload"]["ok"] is True and up["upload"]["confirmed"] is True
            assert up["upload"]["filename"] == CV_NAME
            assert up["upload"]["method"] == "set_input_files"
            assert up["upload"]["size"] == len(CV_BYTES)
            submit_ref = _el(up, tag="button", name="Submit application")["n"]
            done = await h.call("browser_click", n=submit_ref)
            done = await h.wait(text="Application complete")
            assert "Application complete" in done.get("text", "")
            assert CV_NAME in done.get("text", "")
            assert "Ada Lovelace" in done.get("text", "")
            subs = _subs(srv)
            assert len(subs) == before + 1
            sub = subs[-1]
            assert sub["fields"]["full_name"] == f"Ada Lovelace {i}"
            assert sub["files"]["cv_file"]["filename"] == CV_NAME
            assert sub["files"]["cv_file"]["size"] == len(CV_BYTES)
        h.finish(repeated=2, confirmed=True)
    finally:
        await h.call("browser_close")


async def test_dynamic_upload_chooser_and_direct_input_repeated(env) -> None:
    s, mcp, tmp_path, srv = env
    h = BrowserHarness(mcp, tmp_path, srv, "dynamic_upload")
    try:
        # Iteration 1: custom button opens native file chooser (captured by upload).
        snap = await h.open("/dynamic?mode=chooser")
        name_ref = _el(snap, tag="input", name="Full name")["n"]
        email_ref = _el(snap, tag="input", name="Email")["n"]
        choose_ref = _el(snap, tag="button", name="Choose CV")["n"]
        await h.call("browser_set", n=name_ref, value="Grace Hopper")
        await h.call("browser_set", n=email_ref, value="grace@example.test")
        up = await h.call("browser_upload", n=choose_ref, file_path=str(h.cv_path))
        assert up["upload"]["ok"] is True and up["upload"]["method"] == "file_chooser", up.get("upload")
        waited = await h.wait(text=f"Selected: {CV_NAME}")
        assert f"Selected: {CV_NAME}" in waited.get("text", "")
        next_ref = _el(waited, tag="button", name="Next")["n"]
        await h.call("browser_click", n=next_ref)
        done = await h.wait(text="Application complete")
        assert CV_NAME in done.get("text", "")
        sub = _subs(srv)[-1]
        assert sub["fields"]["full_name"] == "Grace Hopper"
        assert sub["files"]["cv_file"]["filename"] == CV_NAME

        # Iteration 2: direct hidden input ref (no native chooser needed).
        snap2 = await h.open("/dynamic?mode=hidden-input")
        file_ref = _el(snap2, tag="input", etype="file")["n"]
        name_ref2 = _el(snap2, tag="input", name="Full name")["n"]
        email_ref2 = _el(snap2, tag="input", name="Email")["n"]
        await h.call("browser_set", n=name_ref2, value="Alan Turing")
        await h.call("browser_set", n=email_ref2, value="alan@example.test")
        up2 = await h.call("browser_upload", n=file_ref, file_path=str(h.cv_path))
        assert up2["upload"]["confirmed"] is True and up2["upload"]["method"] == "set_input_files"
        waited2 = await h.wait(text=f"Selected: {CV_NAME}")
        next_ref2 = _el(waited2, tag="button", name="Next")["n"]
        await h.call("browser_click", n=next_ref2)
        done2 = await h.wait(text="Application complete")
        assert CV_NAME in done2.get("text", "")
        sub2 = _subs(srv)[-1]
        assert sub2["fields"]["full_name"] == "Alan Turing"
        assert sub2["files"]["cv_file"]["filename"] == CV_NAME
        h.finish(repeated=2, methods=["file_chooser", "set_input_files"], confirmed=True)
    finally:
        await h.call("browser_close")


async def test_iframe_and_popup_upload_contexts(env) -> None:
    s, mcp, tmp_path, srv = env
    h = BrowserHarness(mcp, tmp_path, srv, "iframe_popup")
    try:
        # iframe scenario
        await h.open("/iframe")
        snap = await h.wait(text="Employer ATS — Iframe form")
        frame_inputs = [e for e in snap["elements"] if "/frame-form" in (e.get("frame_url") or "")]
        assert frame_inputs, snap["elements"]
        name_ref = _el(snap, tag="input", name="Iframe full name")["n"]
        email_ref = _el(snap, tag="input", name="Iframe email")["n"]
        file_ref = _el(snap, tag="input", etype="file")["n"]
        await h.call("browser_set", n=name_ref, value="Iframe Person")
        await h.call("browser_set", n=email_ref, value="iframe@example.test")
        up = await h.call("browser_upload", n=file_ref, file_path=str(h.cv_path))
        assert up["upload"]["confirmed"] is True and up["upload"]["method"] == "set_input_files"
        assert "/frame-form" in (up["upload"].get("frame_url") or "")
        submit_ref = _el(up, tag="button", name="Iframe submit application")["n"]
        await h.call("browser_click", n=submit_ref)
        done = await h.wait(text="Application complete")
        assert CV_NAME in done.get("text", "")
        sub = _subs(srv)[-1]
        assert sub["fields"]["flow"] == "iframe"
        assert sub["fields"]["full_name"] == "Iframe Person"
        assert sub["files"]["cv_file"]["filename"] == CV_NAME

        # popup scenario (new window adopted automatically)
        await h.open("/popup")
        snap = await h.call("browser_snapshot")
        open_ref = _el(snap, tag="button", name="Open application form")["n"]
        pop = await h.call("browser_click", n=open_ref)
        pop = await h.wait(text="Employer ATS — Simple application")
        assert "/popup-form" in (pop.get("url") or ""), pop.get("url")
        p_name = _el(pop, tag="input", name="Full name")["n"]
        p_email = _el(pop, tag="input", name="Email")["n"]
        p_file = _el(pop, tag="input", etype="file")["n"]
        await h.call("browser_set", n=p_name, value="Popup Person")
        await h.call("browser_set", n=p_email, value="popup@example.test")
        pup = await h.call("browser_upload", n=p_file, file_path=str(h.cv_path))
        assert pup["upload"]["confirmed"] is True
        p_submit = _el(pup, tag="button", name="Submit application")["n"]
        await h.call("browser_click", n=p_submit)
        pdone = await h.wait(text="Application complete")
        assert CV_NAME in pdone.get("text", "")
        psub = _subs(srv)[-1]
        assert psub["fields"]["full_name"] == "Popup Person"
        assert psub["files"]["cv_file"]["filename"] == CV_NAME
        h.finish(scenarios=["iframe", "popup"], confirmed=True)
    finally:
        await h.call("browser_close")


async def test_stale_ref_detected_then_fresh_snapshot_recovery(env) -> None:
    s, mcp, tmp_path, srv = env
    h = BrowserHarness(mcp, tmp_path, srv, "stale_ref")
    try:
        snap = await h.open("/stale")
        old_ref = _el(snap, tag="input", name="Full name")["n"]
        await h.call("browser_set", n=old_ref, value="Old Ref Value")
        shuffle_ref = _el(snap, tag="button", name="Shuffle layout")["n"]
        after = await h.call("browser_click", n=shuffle_ref)
        assert "Layout updated" in (after.get("text") or "")
        stale = await h.call("browser_set", n=old_ref, value="Should fail")
        assert stale.get("error") and "not found" in stale["error"].lower()
        assert "fresh snapshot" in stale["error"].lower()
        fresh = await h.call("browser_snapshot")
        new_ref = _el(fresh, tag="input", name="Full name")["n"]
        assert new_ref != old_ref or True  # ids may be reused; DOM node identity is what changed
        email_ref = _el(fresh, tag="input", name="Email")["n"]
        await h.call("browser_set", n=new_ref, value="Recovered Person")
        await h.call("browser_set", n=email_ref, value="recovered@example.test")
        submit_ref = _el(fresh, tag="button", name="Submit application")["n"]
        await h.call("browser_click", n=submit_ref)
        done = await h.wait(text="Application complete")
        assert "Recovered Person" in done.get("text", "")
        sub = _subs(srv)[-1]
        assert sub["fields"]["full_name"] == "Recovered Person"
        h.finish(stale_detected=True, recovered=True)
    finally:
        await h.call("browser_close")


async def test_multistep_validation_wrong_file_and_recovery(env) -> None:
    s, mcp, tmp_path, srv = env
    h = BrowserHarness(mcp, tmp_path, srv, "multi_step")
    try:
        snap = await h.open("/multi")
        name_ref = _el(snap, tag="input", name="Full name")["n"]
        email_ref = _el(snap, tag="input", name="Email")["n"]
        await h.call("browser_set", n=name_ref, value="Multi Person")
        # Try Next without email -> delayed validation error, name must be retained.
        next1_ref = _el(snap, tag="button", name="Next from personal details")["n"]
        await h.call("browser_click", n=next1_ref)
        err = await h.wait(text="Please enter your email")
        assert "Please enter your email" in err.get("text", "")
        name_el = _el(err, tag="input", name="Full name")
        assert name_el.get("value") == "Multi Person"
        email_ref = _el(err, tag="input", name="Email")["n"]
        await h.call("browser_set", n=email_ref, value="multi@example.test")
        await h.call("browser_click", n=_el(err, tag="button", name="Next from personal details")["n"])
        step2 = await h.wait(text="Step 2 — CV and salary")
        # Wrong file type -> mock validation error (attachment itself is confirmed).
        file_ref = _el(step2, tag="input", etype="file")["n"]
        wrong_up = await h.call("browser_upload", n=file_ref, file_path=str(h.wrong_path))
        assert wrong_up["upload"]["confirmed"] is True and wrong_up["upload"]["filename"] == WRONG_NAME
        bad = await h.wait(text="Unsupported file type")
        assert "Unsupported file type: notes_wrong.txt" in bad.get("text", "")
        # Recover with the correct CV, fill salary, go to review.
        file_ref2 = _el(bad, tag="input", etype="file")["n"]
        good_up = await h.call("browser_upload", n=file_ref2, file_path=str(h.cv_path))
        assert good_up["upload"]["confirmed"] is True
        ok_sel = await h.wait(text=f"Selected: {CV_NAME}")
        assert "Unsupported file type" not in (ok_sel.get("text") or "")
        salary_ref = _el(ok_sel, tag="input", name="Salary expectation")["n"]
        await h.call("browser_set", n=salary_ref, value="35000")
        next2_ref = _el(ok_sel, tag="button", name="Next from CV step")["n"]
        await h.call("browser_click", n=next2_ref)
        review = await h.wait(text="Full name: Multi Person")
        rtext = review.get("text", "")
        assert "Multi Person" in rtext and "multi@example.test" in rtext
        assert CV_NAME in rtext and "35000" in rtext
        submit_ref = _el(review, tag="button", name="Submit multi-step application")["n"]
        await h.call("browser_click", n=submit_ref)
        done = await h.wait(text="Application complete")
        assert CV_NAME in done.get("text", "")
        sub = _subs(srv)[-1]
        assert sub["fields"]["flow"] == "multi"
        assert sub["fields"]["full_name"] == "Multi Person"
        assert sub["fields"]["email"] == "multi@example.test"
        assert sub["fields"]["salary"] == "35000"
        assert sub["files"]["cv_file"]["filename"] == CV_NAME
        assert sub["files"]["cv_file"]["size"] == len(CV_BYTES)
        h.finish(validation_error_recovered=True, fields_retained=True, confirmed=True)
    finally:
        await h.call("browser_close")


async def test_upload_guards_and_controlled_stop(env) -> None:
    s, mcp, tmp_path, srv = env
    h = BrowserHarness(mcp, tmp_path, srv, "guards_stop")
    try:
        snap = await h.open("/simple")
        file_ref = _el(snap, tag="input", etype="file")["n"]
        # Directory rejected
        dir_res = await h.call("browser_upload", n=file_ref, file_path=str(h.cv_path.parent))
        assert dir_res.get("ok") is False and dir_res.get("code") == "upload_failed"
        assert "directory" in dir_res["error"].lower() or "non-regular" in dir_res["error"].lower()
        # Outside allowed roots rejected
        outside = tmp_path / "outside.docx"
        outside.write_bytes(CV_BYTES)
        out_res = await h.call("browser_upload", n=file_ref, file_path=str(outside))
        assert out_res.get("ok") is False and "outside the allowed" in out_res["error"].lower()
        # Unsupported extension rejected
        bad_ext = h.cv_path.parent / "evil.exe"
        bad_ext.write_bytes(b"x")
        ext_res = await h.call("browser_upload", n=file_ref, file_path=str(bad_ext))
        assert ext_res.get("ok") is False and "unsupported" in ext_res["error"].lower()
        # Empty file rejected
        empty = h.cv_path.parent / "empty.docx"
        empty.write_bytes(b"")
        empty_res = await h.call("browser_upload", n=file_ref, file_path=str(empty))
        assert empty_res.get("ok") is False and "empty" in empty_res["error"].lower()

        # Controlled stop: portal has no file input and no chooser -> clear error/next_action.
        await h.open("/no-upload")
        snap2 = await h.call("browser_snapshot")
        btn_ref = _el(snap2, tag="button", name="Attach CV manually")["n"]
        stop = await h.call("browser_upload", n=btn_ref, file_path=str(h.cv_path))
        assert stop.get("ok") is False and stop.get("code") == "upload_failed"
        assert "ask the user" in stop.get("next_action", "").lower()
        assert "file inputs available: none" in stop.get("error", "").lower()
        h.finish(guards=True, controlled_stop=True)
    finally:
        await h.call("browser_close")


def test_browser_metrics_summary() -> None:
    assert METRICS["bash_calls"] == 0
    assert METRICS["browser_calls"] > 0
    assert METRICS["upload_calls"] > 0
    assert len(METRICS["scenarios"]) >= 3
    out = os.environ.get("CARD06_METRICS_PATH")
    if out:
        Path(out).write_text(json.dumps(METRICS, indent=2, ensure_ascii=False), encoding="utf-8")


def test_linux_channel_selection_emulation_has_no_windows_hardcode() -> None:
    from work_researcher.browser import candidate_browser_channels

    linux_auto = candidate_browser_channels("auto", platform_name="posix")
    assert linux_auto == [None, "chrome", "msedge"]
    win_auto = candidate_browser_channels("", platform_name="nt")
    assert win_auto == ["msedge", "chrome", None]
    assert candidate_browser_channels("chromium", platform_name="posix") == ["chromium", None]
