"""v0.5.10: paced network-error retry and Indeed computer-use challenge handoff."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from work_researcher import persistence as db
import work_researcher.browser as browser_mod
from work_researcher.browser import BrowserError, BrowserSession, is_transient_navigation_error
from work_researcher.config import load_settings
from work_researcher.server import create_server


def _settings(tmp_path: Path):
    data = tmp_path / "data"
    cv = tmp_path / "cvs"
    data.mkdir(parents=True, exist_ok=True)
    cv.mkdir(parents=True, exist_ok=True)
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[general]\ndata_dir = "{data.as_posix()}"\ncv_dir = "{cv.as_posix()}"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n'
        '[browser]\nheadless = true\nchannel = "msedge"\ndefault_timeout_ms = 8000\n'
        '[browser.pacing]\nforce_headed = false\n'
        'click_delay_min_s = 0\nclick_delay_max_s = 0\n'
        'navigation_delay_min_s = 0\nnavigation_delay_max_s = 0\n'
        'burst_cooldown_min_s = 0\nburst_cooldown_max_s = 0\n'
        'max_network_retries = 1\ncomputer_use_sources = ["indeed"]\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.db_path = data / "v0510.db"
    return s


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    return json.loads(raw) if isinstance(raw, str) else raw


class _Resp:
    def __init__(self, status: int = 200):
        self.status = status


class _FakePage:
    def __init__(self, *, errors: list[BaseException | None] | None = None,
                 status: int = 200, title: str = "Jobs page", text: str = "normal jobs page"):
        self.errors = list(errors or [])
        self.status = status
        self.title = title
        self.text = text
        self.url = "about:blank"
        self.calls: list[str] = []
        self._closed = False

    def is_closed(self) -> bool:
        return self._closed

    async def goto(self, url: str, wait_until=None):
        self.calls.append(url)
        self.url = url
        idx = len(self.calls) - 1
        if idx < len(self.errors) and self.errors[idx] is not None:
            raise self.errors[idx]
        return _Resp(self.status)

    async def wait_for_timeout(self, ms: int) -> None:
        await asyncio.sleep(0)


def _wire_fake_session(sess: BrowserSession, page: _FakePage) -> None:
    async def fake_ensure(headless=None):
        sess._page = page
        sess._headless = bool(headless)
        return page

    async def fake_snap(text_chars=0, **kwargs):
        return {
            "url": page.url, "title": page.title, "text": page.text,
            "elements": [], "frame_count": 1,
        }

    async def fake_quick():
        return "state"

    async def fake_settle(*a, **k):
        return None

    sess.ensure = fake_ensure  # type: ignore[method-assign]
    sess._snap = fake_snap  # type: ignore[method-assign]
    sess._quick_state = fake_quick  # type: ignore[method-assign]
    sess._settle = fake_settle  # type: ignore[method-assign]


def test_transient_navigation_error_classifier() -> None:
    assert is_transient_navigation_error(
        RuntimeError("Page.goto: net::ERR_HTTP2_PROTOCOL_ERROR at https://www.totaljobs.com/jobs/x")
    ) is True
    assert is_transient_navigation_error(TimeoutError("Page.goto: Timeout 30000ms exceeded.")) is True
    assert is_transient_navigation_error(RuntimeError("net::ERR_CONNECTION_RESET")) is True
    assert is_transient_navigation_error(
        RuntimeError("Page.goto: net::ERR_CERT_AUTHORITY_INVALID at https://www.totaljobs.com")
    ) is False
    assert is_transient_navigation_error(RuntimeError("challenge_required: cloudflare 403")) is False
    assert is_transient_navigation_error(RuntimeError("Access Denied 403")) is False
    assert is_transient_navigation_error(None) is False


async def test_paced_open_retries_transient_network_error_once(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    sess = BrowserSession(s)
    page = _FakePage(errors=[RuntimeError(
        "Page.goto: net::ERR_HTTP2_PROTOCOL_ERROR at https://www.totaljobs.com/jobs/data-analyst/in-blackpool?radius=25"
    )])
    _wire_fake_session(sess, page)
    out = await sess.open(
        "https://www.totaljobs.com/jobs/data-analyst/in-blackpool?radius=25",
        include_snapshot=True,
    )
    assert len(page.calls) == 2
    assert page.calls[0] == page.calls[1]
    assert out.get("http_status") == 200 and out.get("status") != "challenge_required"
    assert out["pacing"]["paced"] is True
    assert out["pacing"]["network_retries"] == 1
    assert out["pacing"]["source"] == "totaljobs"
    events = [e for e in sess._pacing.events if e.get("event") == "navigation_retry"]
    assert events and events[0]["attempt"] == 1 and "ERR_HTTP2_PROTOCOL_ERROR" in events[0]["error"]


async def test_paced_open_exhausts_transient_retry_with_error_message(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    sess = BrowserSession(s)
    err = RuntimeError("Page.goto: net::ERR_HTTP2_PROTOCOL_ERROR at https://www.totaljobs.com/jobs/x")
    page = _FakePage(errors=[err, err])
    _wire_fake_session(sess, page)
    with pytest.raises(BrowserError) as exc:
        await sess.open("https://www.totaljobs.com/jobs/data-analyst-in-blackpool")
    assert len(page.calls) == 2
    msg = str(exc.value)
    assert "Transient navigation failure on paced source after 2 attempt(s)" in msg
    assert "ERR_HTTP2_PROTOCOL_ERROR" in msg
    assert "status='error'" in msg


async def test_paced_open_does_not_retry_non_network_navigation_error(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    sess = BrowserSession(s)
    err = RuntimeError("Page.goto: net::ERR_CERT_AUTHORITY_INVALID at https://www.totaljobs.com/jobs/x")
    page = _FakePage(errors=[err, err])
    _wire_fake_session(sess, page)
    with pytest.raises(BrowserError) as exc:
        await sess.open("https://www.totaljobs.com/jobs/data-analyst-in-blackpool")
    assert len(page.calls) == 1
    assert "automatic retry is disabled" in str(exc.value)


async def test_indeed_challenge_has_computer_use_handoff_no_retry(tmp_path: Path, monkeypatch) -> None:
    s = _settings(tmp_path)
    # Keep this unit test hermetic: do not launch a real native Edge window.
    monkeypatch.setattr(browser_mod, "find_native_edge_executable", lambda settings=None: None)
    sess = BrowserSession(s)
    page = _FakePage(
        errors=[None, None], status=403, title="Just a moment...",
        text="Verify you are human. Checking your browser.",
    )
    _wire_fake_session(sess, page)
    out = await sess.open(
        "https://uk.indeed.com/jobs?q=data+analyst&l=Blackpool", include_snapshot=True,
    )
    assert len(page.calls) == 1  # a challenge/403 is never retried
    assert out["status"] == "challenge_required" and out["code"] == "challenge_required"
    assert out["auto_retry"] is False and out["user_action_required"] is True
    assert out["computer_use_required"] is True
    handoff = out["computer_use"]
    assert handoff["required"] is True
    assert handoff["skill"] == "computer-use:computer-use"
    assert handoff["tool"] == "mcp__node_repl__js"
    assert handoff["main_agent_only"] is True
    assert "visible Edge window" in handoff["target"]
    assert any("browser_snapshot" in step or "browser_wait" in step for step in handoff["steps"])
    assert "computer-use:computer-use" in out["next_action"]
    assert "Never auto-retry" in out["next_action"] or "Never auto-retry" in handoff["steps"][-1]
    # After computer-use resolves the page, a read-only snapshot clears the block only on a real page.
    page.status = 200
    page.title = "Jobs in Blackpool | Indeed"
    page.text = "Graduate data analyst jobs in Blackpool " * 5
    snap = await sess.snapshot(text_chars=400)
    assert snap.get("computer_use_required") is not True
    assert sess._pacing.active_challenge(page.url) is None


def test_computer_use_handoff_only_for_configured_sources(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    sess = BrowserSession(s)
    assert sess._computer_use_handoff("indeed") is not None
    assert sess._computer_use_handoff("glassdoor") is None
    assert sess._computer_use_handoff("totaljobs") is None
    payload = sess._attach_challenge_handoff(
        {"status": "challenge_required", "auto_retry": False}, "indeed",
    )
    assert payload["computer_use_required"] is True
    plain = sess._attach_challenge_handoff({"status": "challenge_required"}, "totaljobs")
    assert "computer_use_required" not in plain


async def test_fetch_description_propagates_indeed_computer_use_handoff(
    tmp_path: Path, monkeypatch,
) -> None:
    s = _settings(tmp_path)
    mcp, _ = create_server(s)
    async with db.connect(s.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_test", "filename": "CV.docx", "path": str(tmp_path / "cvs" / "CV.docx"),
            "full_text": "Data analysis SQL Python", "tags": "['data_engineering']",
            "doc_type": "cv", "purpose": "data_engineering",
        })
        now = "2026-12-26T10:00:00+00:00"
        await conn.execute(
            """INSERT INTO jobs (id, content_hash, first_seen, last_seen, source, source_job_id,
                   url, apply_url, title, company, description, extra)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("job_indeed_cu", "job_indeed_cu", now, now, "indeed", "jk_cu",
             "https://uk.indeed.com/viewjob?jk=jk_cu", "https://uk.indeed.com/viewjob?jk=jk_cu",
             "Data Analyst", "Test Co", "", "{}"),
        )
        await conn.commit()

    class FakeSession:
        async def open(self, url: str):
            return {
                "ok": False, "action": "open", "status": "challenge_required",
                "code": "challenge_required", "url": url, "source": "indeed",
                "http_status": 403,
                "challenge": {"kind": "cloudflare", "http_status": 403,
                              "title": "Just a moment...", "url": url},
                "user_action_required": True, "auto_retry": False,
                "manual_review_url": url,
                "computer_use_required": True,
                "computer_use": {"required": True, "skill": "computer-use:computer-use",
                                 "tool": "mcp__node_repl__js", "main_agent_only": True},
                "next_action": "Switch to computer-use:computer-use and complete verification.",
            }

        def note_challenge(self, *a, **k):
            return {"kind": "cloudflare", "http_status": 403, "active": True}

    monkeypatch.setattr(browser_mod, "get_session", lambda _s: FakeSession())
    out = _payload(await mcp.call_tool("fetch_job_description", {"job_ids": ["job_indeed_cu"]}))
    item = out["results"][0]
    assert item["status"] == "challenge_required"
    assert item["retryable"] is False
    assert item["computer_use_required"] is True
    assert item["computer_use"]["skill"] == "computer-use:computer-use"
    assert "computer-use" in item["next_action"]
    assert out["computer_use_required"] is True
    assert out["computer_use"]["tool"] == "mcp__node_repl__js"
    assert "computer-use:computer-use" in out["note"]


async def test_browser_open_wrapper_returns_network_error_after_retry_exhaustion(
    tmp_path: Path, monkeypatch,
) -> None:
    s = _settings(tmp_path)
    mcp, _ = create_server(s)

    async def fake_open(self, *a, **k):
        raise BrowserError(
            "Transient navigation failure on paced source after 2 attempt(s): "
            "Error: Page.goto: net::ERR_HTTP2_PROTOCOL_ERROR. Automatic network retries "
            "are exhausted; record source status='error' (not blocked/challenge) and continue."
        )

    monkeypatch.setattr(BrowserSession, "open", fake_open)
    out = _payload(await mcp.call_tool("browser_open", {"url": "https://www.totaljobs.com/jobs/x"}))
    assert out["ok"] is False and out["code"] == "network_error"
    assert out["retryable"] is True
    assert "status='error'" in out["next_action"]
