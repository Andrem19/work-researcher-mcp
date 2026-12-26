"""v0.5.8 paced anti-bot browser architecture: real headed policy, randomized
delays, bounded consecutive navigations, cooldown and stop-on-challenge."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from work_researcher import persistence as db
from work_researcher import providers as providers_mod
from work_researcher.browser import (
    BrowserSession,
    PacingPolicy,
    detect_challenge_page,
    is_paced_url,
    source_for_host,
)
from work_researcher.config import Settings, load_settings
from work_researcher.server import _aggregate_source_coverage, create_server


def _policy(**overrides) -> PacingPolicy:
    cfg = {
        "enabled": True,
        "force_headed": True,
        "paced_sources": ["indeed", "totaljobs", "glassdoor", "cv-library", "linkedin"],
        "extra_paced_hosts": ["blocked.example"],
        "click_delay_min_s": 1.0,
        "click_delay_max_s": 2.0,
        "navigation_delay_min_s": 2.0,
        "navigation_delay_max_s": 4.0,
        "max_consecutive_navigations": 3,
        "burst_cooldown_min_s": 10.0,
        "burst_cooldown_max_s": 20.0,
        "persist_learned_hosts": False,
    }
    cfg.update(overrides)
    return PacingPolicy(Settings(browser={"pacing": cfg}))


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
    s.db_path = s.data_dir / "v058_pacing.db"
    return s


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    return json.loads(raw) if isinstance(raw, str) else raw


def test_paced_source_detection_only_affects_problematic_boards() -> None:
    s = _policy().settings
    for url in (
        "https://uk.indeed.com/jobs?q=geologist",
        "https://smartapply.indeed.com/x",
        "https://www.totaljobs.com/jobs/geologist",
        "https://www.glassdoor.co.uk/Job/geologist",
        "https://www.cv-library.co.uk/search-jobs?keywords=x",
        "https://www.linkedin.com/jobs/view/1",
        "https://blocked.example/jobs/1",
    ):
        assert is_paced_url(s, url) is True, url
    for url in (
        "https://acme.wd3.myworkdayjobs.com/Careers/job/x",
        "https://jobs.smartrecruiters.com/x/1",
        "https://jobs.halliburton.com/job/x/1",
        "https://www.reed.co.uk/jobs/x/1",
        "https://www.jobs.service.gov.uk/jobs/search?keywords=x",
    ):
        assert is_paced_url(s, url) is False, url
    assert source_for_host("uk.indeed.com") == "indeed"
    assert source_for_host("www.glassdoor.co.uk") == "glassdoor"
    assert _policy().force_headed is True
    assert _policy().enabled is True


async def test_click_and_navigation_delays_are_randomized_and_within_bounds() -> None:
    p = _policy()
    sleeps: list[float] = []
    clock = [0.0]

    async def fake_sleep(sec: float) -> None:
        sleeps.append(round(float(sec), 2))
        clock[0] += float(sec)

    p._sleep = fake_sleep
    p._clock = lambda: clock[0]
    p._random = lambda lo, hi: lo
    info = await p.before_action("https://uk.indeed.com/jobs?q=x", "click")
    assert info["paced"] is True and info["click_delay_s"] == 1.0 and info["delay_s"] == 1.0
    assert sleeps == [1.0]

    p._random = lambda lo, hi: hi
    info2 = await p.before_action("https://uk.indeed.com/jobs?q=x", "click")
    assert info2["click_delay_s"] == 2.0 and sleeps[-1] == 2.0

    p2 = _policy()
    sleeps2: list[float] = []

    async def fake_sleep2(sec: float) -> None:
        sleeps2.append(round(float(sec), 2))

    p2._sleep = fake_sleep2
    p2._random = lambda lo, hi: (lo + hi) / 2.0
    n1 = await p2.before_navigation("https://www.totaljobs.com/jobs/geologist")
    n2 = await p2.before_navigation("https://www.totaljobs.com/jobs/geologist")
    n3 = await p2.before_navigation("https://www.totaljobs.com/jobs/geologist")
    assert [n1["navigation_delay_s"], n2["navigation_delay_s"], n3["navigation_delay_s"]] == [3.0, 3.0, 3.0]
    assert [n1["consecutive_navigations"], n2["consecutive_navigations"], n3["consecutive_navigations"]] == [1, 2, 3]
    # 4th consecutive page load gets a 10-20s burst cooldown (midpoint 15) + nav delay.
    n4 = await p2.before_navigation("https://www.totaljobs.com/jobs/geologist")
    assert n4["burst_cooldown_s"] == 15.0 and n4["navigation_delay_s"] == 3.0
    assert n4["consecutive_navigations"] == 1
    assert sleeps2 == [3.0, 3.0, 3.0, 15.0, 3.0]

    # Non-paced official ATS pages are NEVER delayed.
    sleeps3: list[float] = []

    async def fake_sleep3(sec: float) -> None:
        sleeps3.append(float(sec))

    p3 = _policy()
    p3._sleep = fake_sleep3
    acme = "https://acme.wd3.myworkdayjobs.com/Careers/job/x"
    assert (await p3.before_navigation(acme))["paced"] is False
    assert (await p3.before_action(acme, "click"))["paced"] is False
    assert p3.note_navigation(acme, via="click") is None
    assert sleeps3 == []


async def test_burst_cooldown_counts_navigations_started_by_click() -> None:
    p = _policy()
    sleeps: list[float] = []

    async def fake_sleep(sec: float) -> None:
        sleeps.append(round(float(sec), 2))

    p._sleep = fake_sleep
    p._random = lambda lo, hi: (lo + hi) / 2.0
    url = "https://www.cv-library.co.uk/search-jobs?keywords=x"
    await p.before_action(url, "click")
    p.note_navigation(url, via="click")
    await p.before_action(url, "click")
    p.note_navigation(url, via="click")
    await p.before_action(url, "click")
    p.note_navigation(url, via="click")  # 3rd navigated click reached the cap
    before = await p.before_action(url, "click")
    assert before["click_delay_s"] == 1.5
    assert before["burst_cooldown_s"] == 15.0
    assert sleeps == [1.5, 1.5, 1.5, 15.0, 1.5]


async def test_challenge_detection_stops_source_and_clears_only_for_real_page() -> None:
    assert detect_challenge_page(200, "Just a moment...", "Verify you are human")["kind"] == "cloudflare"
    assert detect_challenge_page(200, "Challenge Validation", "cp_clge_done")["kind"] == "akamai"
    assert detect_challenge_page(403, "Access Denied", "")["kind"] == "access_denied"
    assert detect_challenge_page(429, "", "")["kind"] == "rate_limited"
    assert detect_challenge_page(200, "Jobs | Totaljobs", "Graduate geologist roles") is None

    p = _policy()
    sleeps: list[float] = []

    async def fake_sleep(sec: float) -> None:
        sleeps.append(float(sec))

    p._sleep = fake_sleep
    p._random = lambda lo, hi: (lo + hi) / 2.0
    url = "https://uk.indeed.com/jobs?q=geologist"
    first = await p.before_navigation(url)
    assert first["paced"] is True
    state = p.mark_challenge(url, detect_challenge_page(403, "Access Denied", ""),
                             action="open", http_status=403)
    assert state["active"] is True and state["kind"] == "access_denied"
    blocked = await p.before_navigation(url)
    assert blocked["blocked"] is True and blocked["blocked_reason"] == "challenge_active"
    blocked2 = await p.before_action(url, "click")
    assert blocked2["blocked"] is True
    # Snapshot of the still-challenged page does not clear it.
    assert p.observe_page(url, "Just a moment...", "Checking your browser", http_status=200)
    assert p.active_challenge(url) is not None
    # User completes verification -> real page title/text clears the block.
    assert p.observe_page(url, "Jobs | Indeed", "Graduate Geologist Blackpool UK " * 3,
                          http_status=200) is None
    assert p.active_challenge(url) is None
    resumed = await p.before_navigation(url)
    assert resumed.get("blocked") is not True and resumed["paced"] is True

    # A previously unknown blocked portal becomes paced after the first challenge.
    assert p.is_paced_host("https://new-portal.example/jobs") is False
    p.mark_challenge("https://new-portal.example/jobs",
                     detect_challenge_page(429, "", ""), action="open", http_status=429)
    assert p.is_paced_host("https://new-portal.example/other") is True


async def test_browser_open_challenge_response_has_no_auto_retry_and_forces_headed(
    tmp_path: Path, monkeypatch,
) -> None:
    s = _settings(tmp_path)
    calls: list[str] = []

    class Resp:
        status = 403

    class FakePage:
        def __init__(self, url: str):
            self.url = url
            self._closed = False
            self.target = None

        def is_closed(self) -> bool:
            return self._closed

        async def goto(self, url: str, wait_until=None):
            calls.append(url)
            self.url = url
            return Resp()

        async def wait_for_load_state(self, *a, **k):
            return None

        async def wait_for_timeout(self, *a, **k):
            return None

    # Force zero pacing delays for this unit test, but keep default pacing hosts.
    s.browser["pacing"] = {
        **s.browser["pacing"],
        "extra_paced_hosts": ["127.0.0.1"],
        "click_delay_min_s": 0, "click_delay_max_s": 0,
        "navigation_delay_min_s": 0, "navigation_delay_max_s": 0,
        "burst_cooldown_min_s": 0, "burst_cooldown_max_s": 0,
    }
    # Keep this unit test hermetic: do not launch a real native Edge window.
    import work_researcher.browser as browser_mod
    monkeypatch.setattr(browser_mod, "find_native_edge_executable", lambda settings=None: None)
    page = FakePage("about:blank")
    sess = BrowserSession(s)
    sess._page = page
    sess._headless = False
    closed = {"called": False}
    ensured = {"headless": "unset"}

    async def fake_close():
        closed["called"] = True
        page._closed = True
        sess._page = None
        return {"closed": True}

    async def fake_ensure(headless=None):
        ensured["headless"] = headless
        page._closed = False
        sess._page = page
        sess._headless = bool(headless)
        return page

    async def fake_snap(text_chars=0, **kwargs):
        return {
            "url": page.url, "title": "Access Denied", "text": "Just a moment...",
            "elements": [], "frame_count": 1,
        }

    async def fake_quick():
        return "state"

    async def fake_settle(*a, **k):
        return None

    monkeypatch.setattr(sess, "close", fake_close)
    monkeypatch.setattr(sess, "ensure", fake_ensure)
    monkeypatch.setattr(sess, "_snap", fake_snap)
    monkeypatch.setattr(sess, "_quick_state", fake_quick)
    monkeypatch.setattr(sess, "_settle", fake_settle)

    # A previously headless session is replaced with a headed Edge launch for a paced host.
    sess._headless = True
    page._closed = False
    sess._page = page
    first = await sess.open("https://uk.indeed.com/jobs?q=geologist", headless=True,
                            include_snapshot=True)
    assert closed["called"] is True and ensured["headless"] is False
    assert first["status"] == "challenge_required" and first["ok"] is False
    assert first["auto_retry"] is False and first["user_action_required"] is True
    assert first["manual_review_url"] == "https://uk.indeed.com/jobs?q=geologist"
    assert first["challenge"]["kind"] == "cloudflare" and first["challenge"]["http_status"] == 403
    assert len(calls) == 1

    # Second attempt while challenge is active: blocked immediately, no navigation/retry.
    second = await sess.open("https://uk.indeed.com/jobs?q=geologist", include_snapshot=True)
    assert second["status"] == "challenge_required" and second["auto_retry"] is False
    assert len(calls) == 1


async def test_fetch_job_description_stops_on_challenge_and_records_manual_review(
    tmp_path: Path, monkeypatch,
) -> None:
    s = _settings(tmp_path)
    now = "2026-12-26T10:00:00+00:00"
    async with db.connect(s.db_path) as conn:
        for jid in ("job_challenge_1", "job_challenge_2"):
            await conn.execute(
                """INSERT INTO jobs (id, content_hash, first_seen, last_seen, source, url,
                       apply_url, title, company, description, extra)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (jid, jid, now, now, "indeed", f"https://uk.indeed.com/viewjob?jk={jid}",
                 f"https://uk.indeed.com/viewjob?jk={jid}", "Graduate Geologist", "Test Co",
                 "original stored description", json.dumps({"vacancy_closed": False})),
            )
        await conn.commit()

    opened: list[str] = []

    class FakeSession:
        async def open(self, url: str, include_snapshot: bool = False):
            opened.append(url)
            return {
                "ok": False, "action": "open", "status": "challenge_required",
                "code": "challenge_required", "url": url, "source": "indeed",
                "http_status": 403,
                "challenge": {"kind": "access_denied", "http_status": 403,
                              "title": "Access Denied", "url": url, "action": "open"},
                "user_action_required": True, "auto_retry": False,
                "manual_review_url": url,
                "error": "Anti-bot challenge detected — automatic retries are disabled.",
                "next_action": "Ask the user to complete verification in the visible Edge window.",
            }

        def note_challenge(self, *a, **k):
            return {"kind": "access_denied", "http_status": 403, "active": True}

    fake = FakeSession()
    import work_researcher.browser as browser_mod

    monkeypatch.setattr(browser_mod, "get_session", lambda _s: fake)
    mcp, _ = create_server(s)
    out = _payload(await mcp.call_tool("fetch_job_description", {
        "job_ids": ["job_challenge_1", "job_challenge_2"],
    }))
    # One protected job per call: only the first URL was opened, no retry.
    assert opened == ["https://uk.indeed.com/viewjob?jk=job_challenge_1"]
    assert len(out["results"]) == 1
    item = out["results"][0]
    assert item["status"] == "challenge_required" and item["ok"] is False
    assert item["user_action_required"] is True and item["retryable"] is False
    assert item["manual_review_url"] == "https://uk.indeed.com/viewjob?jk=job_challenge_1"
    assert out["challenge_required_job_ids"] == ["job_challenge_1"]
    assert out["pending_challenge_job_ids"] == ["job_challenge_1", "job_challenge_2"]
    assert out["remaining_job_ids"] == ["job_challenge_2"]
    assert out["auto_retry"] is False and out["user_action_required"] is True
    assert out["manual_review_urls"][0]["job_id"] == "job_challenge_1"
    assert "Anti-bot challenge" in out["note"]
    async with db.connect(s.db_path) as conn:
        row = await (await conn.execute(
            "SELECT description, extra FROM jobs WHERE id='job_challenge_1'")).fetchone()
        assert row["description"] == "original stored description"
        extra = json.loads(row["extra"])
        assert extra["manual_review_required"] is True
        assert extra["manual_review_url"] == "https://uk.indeed.com/viewjob?jk=job_challenge_1"
        assert extra["last_description_fetch_error"].startswith("challenge_required:")
        assert int(extra.get("description_fetch_attempts") or 0) == 0
    got = _payload(await mcp.call_tool("get_job", {"job_ids": ["job_challenge_1"]}))
    assert got["manual_review_required"] is True
    assert got["manual_review_url"] == "https://uk.indeed.com/viewjob?jk=job_challenge_1"


async def test_learned_hosts_persist_across_policy_instances(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    s.browser["pacing"]["extra_paced_hosts"] = []
    s.browser["pacing"]["persist_learned_hosts"] = True
    host_url = "https://fresh-blocked.example/jobs/1"
    first = PacingPolicy(s)
    assert first.is_paced_host(host_url) is False
    assert is_paced_url(s, host_url) is False
    first.mark_challenge(host_url, detect_challenge_page(403, "Access Denied", ""),
                         action="open", http_status=403)
    state_file = tmp_path / "data" / "pacing_learned_hosts.json"
    assert state_file.exists() and "fresh-blocked.example" in state_file.read_text(encoding="utf-8")
    second = PacingPolicy(s)
    assert second.is_paced_host(host_url) is True
    assert second.source_key(host_url) == "fresh-blocked.example"
    assert is_paced_url(s, host_url) is True
    assert second.summary()["learned_hosts"] == ["fresh-blocked.example"]


async def test_browser_actions_blocked_while_challenge_active(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    s.browser["pacing"] = {
        **s.browser["pacing"],
        "click_delay_min_s": 0, "click_delay_max_s": 0,
        "navigation_delay_min_s": 0, "navigation_delay_max_s": 0,
    }
    sess = BrowserSession(s)

    class FakePage:
        url = "https://uk.indeed.com/jobs?q=geologist"

        def is_closed(self) -> bool:
            return False

    sess._page = FakePage()
    sess._headless = False
    sess.note_challenge(sess._page.url, 403, "Access Denied", "Just a moment...", action="open")
    for action, call in (
        ("click", sess.click(1)),
        ("set", sess.set(1, "x")),
        ("type", sess.type_text(1, "x")),
        ("press", sess.press("Enter")),
    ):
        out = await call
        assert out["status"] == "challenge_required" and out["ok"] is False, action
        assert out["code"] == "challenge_required" and out["auto_retry"] is False, action
        assert out["user_action_required"] is True, action
        assert out["manual_review_url"] == sess._page.url, action


async def test_fetch_mixed_batch_keeps_fast_jobs_and_only_one_paced(
    tmp_path: Path, monkeypatch,
) -> None:
    s = _settings(tmp_path)
    now = "2026-12-26T10:00:00+00:00"
    jobs = [
        ("job_fast_1", "reed", "https://example.com/reed/1"),
        ("job_fast_2", "reed", "https://example.com/reed/2"),
        ("job_paced_1", "indeed", "https://uk.indeed.com/viewjob?jk=job_paced_1"),
        ("job_paced_2", "indeed", "https://uk.indeed.com/viewjob?jk=job_paced_2"),
    ]
    async with db.connect(s.db_path) as conn:
        for jid, source, url in jobs:
            await conn.execute(
                """INSERT INTO jobs (id, content_hash, first_seen, last_seen, source, url,
                       apply_url, title, company, description, extra)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (jid, jid, now, now, source, url, url, "Graduate Geologist", "Test Co",
                 "original stored description", json.dumps({"vacancy_closed": False})),
            )
        await conn.commit()

    opened: list[str] = []

    class FakeSession:
        async def open(self, url: str):
            opened.append(url)
            return {"ok": True, "status": "ok", "http_status": 200, "title": "Jobs"}

        def _active(self):
            class Active:
                async def wait_for_timeout(self, ms: int) -> None:
                    await asyncio.sleep(0)

            return Active()

        async def evaluate(self, js: str):
            return {"result": {
                "text": "About the role. Join our ground investigation team delivering site "
                        "investigation, borehole logging and geotechnical reporting across the UK. "
                        "Essential requirements: BSc Geology, full UK driving licence.",
                "selector": "main", "url": opened[-1],
                "body_text_sample": "full job description. apply now.",
            }}

    import work_researcher.browser as browser_mod

    monkeypatch.setattr(browser_mod, "get_session", lambda _s: FakeSession())
    mcp, _ = create_server(s)
    out = _payload(await mcp.call_tool("fetch_job_description", {
        "job_ids": ["job_fast_1", "job_fast_2", "job_paced_1", "job_paced_2"],
    }))
    # Two fast official jobs plus exactly one protected job in this call.
    assert [r["job_id"] for r in out["results"]] == ["job_fast_1", "job_fast_2", "job_paced_1"]
    assert opened == [
        "https://example.com/reed/1",
        "https://example.com/reed/2",
        "https://uk.indeed.com/viewjob?jk=job_paced_1",
    ]
    assert out["remaining_job_ids"] == ["job_paced_2"]
    assert out["challenge_required_job_ids"] == []


async def test_totaljobs_provider_uses_browser_first_and_coverage_tracks_new_statuses(
    tmp_path: Path,
) -> None:
    s = _settings(tmp_path)
    _cards, reports = await providers_mod.run_search(
        s, {"query": "Geologist", "location": "UK", "limit_per_source": 5, "sources": ["totaljobs"]}
    )
    by = {r.provider: r for r in reports}
    assert "totaljobs" in by
    assert by["totaljobs"].status == "browser_required"
    assert by["totaljobs"].method == "browser"
    assert by["totaljobs"].browser_required is True
    assert by["totaljobs"].browser_fallback and "totaljobs.com" in by["totaljobs"].browser_fallback
    assert "browser-first policy" in (by["totaljobs"].error or "")

    entries, summary = _aggregate_source_coverage({
        "coverage": [{
            "query": "Geologist",
            "reports": [{
                "provider": "indeed", "status": "challenge_required", "method": "browser",
                "jobs": 0, "new_jobs": 0, "error": "browser pass: challenge_required",
            }, {
                "provider": "glassdoor", "status": "manual_review", "method": "browser",
                "jobs": 0, "new_jobs": 0, "error": "browser pass: manual_review",
            }],
        }],
    })
    by_src = {e["source"]: e for e in entries}
    assert by_src["indeed"]["status"] == "challenge_required"
    assert by_src["glassdoor"]["status"] == "manual_review"
    assert "indeed" in summary["challenge_required_sources"]
    assert "glassdoor" in summary["manual_review_sources"]


async def test_extract_cards_returns_challenge_instead_of_empty_cards(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    s.browser["pacing"] = {
        **s.browser["pacing"],
        "click_delay_min_s": 0, "click_delay_max_s": 0,
        "navigation_delay_min_s": 0, "navigation_delay_max_s": 0,
    }
    sess = BrowserSession(s)
    calls = {"n": 0}

    class FakeFrame:
        url = "https://uk.indeed.com/jobs?q=geologist"
        name = ""

        def is_detached(self) -> bool:
            return False

        async def evaluate(self, js: str, *a, **k):
            calls["n"] += 1
            return {
                "url": self.url, "title": "Just a moment...",
                "body_text_sample": "Verify you are human. Checking your browser.",
                "cards": [], "pagination": None, "shadow_roots_visited": 0, "next_ref": 0,
            }

    class FakePage:
        url = "https://uk.indeed.com/jobs?q=geologist"
        main_frame = FakeFrame()
        frames: list = []

        def is_closed(self) -> bool:
            return False

        async def wait_for_timeout(self, ms: int) -> None:
            await asyncio.sleep(0)

    page = FakePage()
    page.frames = [page.main_frame]
    sess._page = page
    sess._headless = False
    first = await sess.extract_cards()
    assert first["status"] == "challenge_required" and first["ok"] is False
    assert first["user_action_required"] is True and first["auto_retry"] is False
    assert first["challenge"]["kind"] == "cloudflare"
    assert first["manual_review_url"] == page.url
    assert calls["n"] == 2  # initial scan + single hydrate retry; no repeated challenge retry
    second = await sess.extract_cards()
    assert second["status"] == "challenge_required" and second["code"] == "challenge_required"
    assert calls["n"] == 2  # active challenge is blocked before touching the page


async def test_get_status_exposes_pacing_and_browser_first_totaljobs(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    mcp, _ = create_server(s)
    out = _payload(await mcp.call_tool("get_status", {}))
    pacing = out["browser_pacing"]
    assert pacing["enabled"] is True and pacing["force_headed"] is True
    assert set(pacing["paced_sources"]) >= {
        "indeed", "totaljobs", "glassdoor", "cv-library", "linkedin",
    }
    assert "adnoc.ae" in pacing["extra_paced_hosts"]
    assert pacing["max_consecutive_navigations"] == 3
    plan = {row["source"]: row for row in out["source_plan"]}
    assert plan["totaljobs"]["type"] == "browser"
    assert "paced" in plan["totaljobs"]["fallback"].lower()
