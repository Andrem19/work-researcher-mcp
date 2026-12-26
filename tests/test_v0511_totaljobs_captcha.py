"""v0.5.11: Totaljobs localized search/cards and bounded CAPTCHA verification."""
from __future__ import annotations

import json
from pathlib import Path

from work_researcher import providers as providers_mod
import work_researcher.browser as browser_mod
from work_researcher.browser import (
    BrowserError,
    BrowserSession,
    PacingPolicy,
    build_totaljobs_search_url,
    detect_challenge_page,
    launch_native_edge_verification,
    resolve_totaljobs_search_url,
)
from work_researcher.config import load_settings
from work_researcher.domain import ObservationIn
from work_researcher.server import create_server


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    return json.loads(raw) if isinstance(raw, str) else raw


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
        'burst_cooldown_min_s = 0\nburst_cooldown_max_s = 0\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.db_path = data / "v0511.db"
    return s


TOTALJOBS_HTML = """<!doctype html><html><head><title>Data Engineer Jobs in Blackpool - Updated Daily | Data Engineer Job Vacancies Blackpool</title></head>
<body>
<aside>
  <a href="/jobs/data-engineer/in-blackpool?action=facet_selected;age;age_30&amp;postedWithin=age_30" data-at="facet-link">Last 30 days</a>
  <a href="/jobs/data-engineer/in-blackpool?action=facet_selected;age;age_7&amp;postedWithin=age_7" data-at="facet-link">Last 7 days</a>
</aside>
<section data-at="resultlist-flex-container">
  <article class="res-rqk6ol" role="button" id="job-item-108467423" data-at="job-item" data-testid="job-item">
    <div data-testid="job-card-content" data-genesis-element="CARD_CONTENT">
      <div><span>Good Fit</span></div>
      <a href="/jobs/cathcart-technology?cmpId=533807&amp;cmp=1" data-at="company-logo">Cathcart Technology</a>
      <h2><a href="https://www.totaljobs.com/job/data-engineer/cathcart-technology-job108467423" data-testid="job-item-title" data-at="job-item-title">Data Engineer</a></h2>
      <span data-at="job-item-company-name">Cathcart Technology</span>
      <span data-at="job-item-location">Edinburgh (EH2), EH2 2LE</span>
      <span data-at="job-item-salary-info">£55,000 - £65,000 per annum</span>
      <div data-at="job-item-middle">Build and maintain Python/SQL data pipelines for forecasting products.</div>
      <span data-at="job-item-timeago">1 week ago</span>
    </div>
  </article>
  <article class="res-rqk6ol" id="job-item-108505560" data-at="job-item" data-testid="job-item">
    <div data-testid="job-card-content">
      <a href="/jobs/faculty?cmpId=1436090&amp;cmp=1" data-at="company-logo">Faculty</a>
      <h2><a href="/job/data-engineer/faculty-job108505560" data-testid="job-item-title" data-at="job-item-title">Data Engineer</a></h2>
      <span data-at="job-item-company-name">Faculty</span>
      <span data-at="job-item-location">London</span>
      <span data-at="job-item-salary-info">Competitive</span>
      <div data-at="job-item-middle">Design reliable data pipelines with SQL, Python and cloud services.</div>
      <span data-at="job-item-timeago">16 hours ago</span>
    </div>
  </article>
  <article class="res-rqk6ol" id="job-item-108467423" data-at="job-item" data-testid="job-item">
    <div data-testid="job-card-content">
      <h2><a href="/job/data-engineer/cathcart-technology-job108467423" data-testid="job-item-title" data-at="job-item-title">Data Engineer</a></h2>
      <span data-at="job-item-company-name">Cathcart Technology</span>
      <span data-at="job-item-location">Edinburgh (EH2), EH2 2LE</span>
      <span data-at="job-item-salary-info">£55,000 - £65,000 per annum</span>
      <div data-at="job-item-middle">Duplicate card for the same vacancy.</div>
    </div>
  </article>
  <article class="res-rqk6ol" id="job-item-108350594" data-at="job-item" data-testid="job-item">
    <div data-testid="job-card-content">
      <h2><a href="https://www.totaljobs.com/job/apprentice-data-engineer/nowskills-job108350594" data-testid="job-item-title" data-at="job-item-title">Apprentice Data Engineer</a></h2>
      <span data-at="job-item-company-name">NowSkills</span>
      <span data-at="job-item-location">Birkenhead (CH41)</span>
      <span data-at="job-item-salary-info">£20,000 per annum</span>
      <span data-at="job-item-timeago">3 weeks ago</span>
    </div>
  </article>
</section>
<a aria-label="Next" href="/jobs/data-engineer/in-blackpool?siteId=4&amp;page=2">Next</a>
</body></html>"""


def test_totaljobs_url_builder_and_resolver() -> None:
    assert build_totaljobs_search_url(
        "www.totaljobs.com", "data engineer", "Blackpool"
    ) == "https://www.totaljobs.com/jobs/data-engineer/in-blackpool"
    assert build_totaljobs_search_url(
        "www.totaljobs.com", "data analyst", "UK"
    ) == "https://www.totaljobs.com/jobs/data-analyst"

    assert resolve_totaljobs_search_url(
        "https://www.totaljobs.com/jobs/data-engineer-in-blackpool?radius=25"
    ) == "https://www.totaljobs.com/jobs/data-engineer/in-blackpool"
    assert resolve_totaljobs_search_url(
        "https://www.totaljobs.com/jobs/data-engineer?location=Blackpool&radius=25"
    ) == "https://www.totaljobs.com/jobs/data-engineer/in-blackpool"
    assert resolve_totaljobs_search_url(
        "https://www.totaljobs.com/jobs/data-engineer/in-blackpool?siteId=4&page=2&radius=25"
    ) == "https://www.totaljobs.com/jobs/data-engineer/in-blackpool?siteId=4&page=2"
    # Detail and company URLs must never be rewritten.
    detail = "https://www.totaljobs.com/job/data-engineer/cathcart-technology-job108467423"
    assert resolve_totaljobs_search_url(detail) == detail
    company = "https://www.totaljobs.com/jobs/cathcart-technology?cmpId=533807&cmp=1"
    assert resolve_totaljobs_search_url(company) == company

    q = providers_mod.SearchQuery({"query": "data engineer", "location": "Blackpool", "radius_miles": 25})
    fb = providers_mod._fallback_for("totaljobs", q)
    assert "https://www.totaljobs.com/jobs/data-engineer/in-blackpool" in fb


def test_relative_posted_at_supports_totaljobs_age_labels() -> None:
    for label in ("1 week ago", "2 weeks ago", "16 hours ago", "30 minutes ago", "1 month ago", "30d+", "17d"):
        obs = ObservationIn.model_validate({
            "source": "totaljobs", "title": "Data Engineer", "company": "Perch",
            "url": "https://www.totaljobs.com/job/data-engineer/perch-job108467423",
            "posted_at": label,
        })
        assert obs.posted_at is not None


async def test_totaljobs_real_dom_extraction_localized_fields_and_pagination(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    sess = BrowserSession(s)
    try:
        async def route_handler(route):
            await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=TOTALJOBS_HTML)

        page = await sess.ensure(headless=True)
        await page.route("https://www.totaljobs.com/**", route_handler)
        requested = []
        page.on("request", lambda r: requested.append(r.url) if "totaljobs.com" in r.url else None)
        opened = await sess.open(
            "https://www.totaljobs.com/jobs/data-engineer-in-blackpool?radius=25",
            include_snapshot=False,
        )
        assert opened.get("http_status") == 200
        assert "https://www.totaljobs.com/jobs/data-engineer/in-blackpool" in requested
        cards = await sess.extract_cards(limit=25, offset=0)
        assert cards["total_unfiltered"] == 3 and cards["total"] == 3
        by_id = {c["source_job_id"]: c for c in cards["cards"]}
        assert set(by_id) == {"108467423", "108505560", "108350594"}
        first = by_id["108467423"]
        assert first["source"] == "totaljobs"
        assert first["title"] == "Data Engineer" and first["company"] == "Cathcart Technology"
        assert first["location"] == "Edinburgh (EH2), EH2 2LE"
        assert first["salary"]["raw"] == "£55,000 - £65,000 per annum"
        assert first["posted_at"] == "1 week ago"
        assert "Python/SQL data pipelines" in first["snippet"]
        assert first["href"] == "https://www.totaljobs.com/job/data-engineer/cathcart-technology-job108467423"
        # Company logo links (/jobs/<company>?cmpId=...) are not cards.
        assert all("/jobs/cathcart-technology" not in c["href"] for c in cards["cards"])
        assert all("action=facet_selected" not in c["href"] for c in cards["cards"])
        second = by_id["108505560"]
        assert second["posted_at"] == "16 hours ago"
        assert cards["pagination"]["found"] is True
        assert cards["pagination"]["next_url"] == (
            "https://www.totaljobs.com/jobs/data-engineer/in-blackpool?siteId=4&page=2"
        )
    finally:
        await sess.close()


def test_captcha_policy_has_hard_ten_attempt_cap_and_clears_after_verification(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    p = PacingPolicy(s)
    assert p.captcha_max_attempts == 10
    assert p.captcha_verify_timeout_s == 35.0
    assert p.native_edge_verification is True
    s.browser["pacing"]["captcha_max_attempts"] = 99
    assert PacingPolicy(s).captcha_max_attempts == 10
    s.browser["pacing"]["captcha_max_attempts"] = 0
    assert PacingPolicy(s).captcha_max_attempts == 1

    url = "https://uk.indeed.com/jobs?q=data+engineer&l=Blackpool"
    det = detect_challenge_page(403, "Just a moment...", "Verify you are human")
    assert det is not None
    p.mark_challenge(url, det, action="open", http_status=403)
    assert p.active_challenge(url) is not None
    assert p.clear_challenge(url) is True
    assert p.active_challenge(url) is None
    assert any(e.get("event") == "challenge_verified" for e in p.events)


def test_captcha_handoff_and_native_edge_payload(tmp_path: Path, monkeypatch) -> None:
    s = _settings(tmp_path)
    sess = BrowserSession(s)
    sess._headless = False
    launch_calls: list[tuple] = []
    close_calls: list[bool] = []

    async def fake_close(*args, **kwargs):
        close_calls.append(True)
        return {"closed": True}

    def fake_launch(profile_dir, url, executable):
        launch_calls.append((Path(profile_dir), url, executable))
        return {
            "pid": 4242,
            "executable": executable,
            "profile_dir": str(profile_dir),
            "url": url,
        }

    monkeypatch.setattr(BrowserSession, "close", fake_close)
    monkeypatch.setattr(browser_mod, "find_native_edge_executable", lambda settings=None: r"C:\Edge\msedge.exe")
    monkeypatch.setattr(browser_mod, "launch_native_edge_verification", fake_launch)

    payload = sess._attach_challenge_handoff({"status": "challenge_required"}, "indeed")
    handoff = payload["computer_use"]
    assert handoff["max_attempts"] == 10
    assert handoff["verify_timeout_s"] == 35.0
    assert any("verify_timeout_s" in step or "35" in step for step in handoff["steps"])
    assert any("max_attempts=10" in step or "10 consecutive" in step for step in handoff["steps"])
    assert "browser_open" in payload["next_action"] and "captcha_verified=true" in payload["next_action"]
    assert "Never auto-retry" in payload["next_action"]

    url = "https://uk.indeed.com/jobs?q=data+engineer&l=Blackpool"
    out = __import__("asyncio").run(
        sess._prepare_native_verification(payload, url, "indeed")
    )
    ne = out["computer_use"]["native_edge"]
    assert out["native_edge_verification"] is True
    assert out["browser_released_for_verification"] is True
    assert ne["launched"] is True and ne["pid"] == 4242
    assert ne["max_attempts"] == 10 and ne["verify_timeout_s"] == 35.0
    assert "CloseMainWindow" in ne["close_hint"]
    assert "browser_open" in ne["resume_call"] and "captcha_verified=true" in ne["resume_call"]
    assert "4242" in out["next_action"] and "10 consecutive attempts" in out["next_action"]
    assert "third-party CAPTCHA solvers" in out["next_action"]
    assert launch_calls and close_calls == [True]

    # Other sources keep the old ask-the-user path.
    plain = {"status": "challenge_required", "auto_retry": False}
    out_plain = __import__("asyncio").run(
        sess._prepare_native_verification(plain, "https://www.totaljobs.com/jobs/x", "totaljobs")
    )
    assert out_plain == plain and len(launch_calls) == 1


def test_launch_native_edge_uses_clean_flags(tmp_path: Path, monkeypatch) -> None:
    recorded = {}

    class _P:
        pid = 9876

    def fake_popen(cmd, **kwargs):
        recorded["cmd"] = list(cmd)
        recorded["kwargs"] = kwargs
        return _P()

    monkeypatch.setattr(browser_mod.subprocess, "Popen", fake_popen)
    prof = tmp_path / "profile"
    out = launch_native_edge_verification(
        prof, "https://uk.indeed.com/jobs?q=data+engineer&l=Blackpool", r"C:\Edge\msedge.exe",
    )
    assert out["pid"] == 9876
    cmd = recorded["cmd"]
    assert cmd[0] == r"C:\Edge\msedge.exe"
    assert f"--user-data-dir={prof}" in cmd and "--new-window" in cmd
    # Same benign first-run/sync switches as Playwright: a fresh or partial
    # dedicated profile must never open the Welcome/sync wizard in native Edge.
    assert "--no-first-run" in cmd
    assert "--no-default-browser-check" in cmd
    assert "--disable-sync" in cmd
    assert cmd[cmd.index("--no-first-run") + 1] == "--no-default-browser-check"
    joined = " ".join(cmd)
    assert "--no-sandbox" not in joined
    assert "AutomationControlled" not in joined
    assert "remote-debugging" not in joined


async def test_open_captcha_verified_clears_block_and_reloads(tmp_path: Path, monkeypatch) -> None:
    s = _settings(tmp_path)
    sess = BrowserSession(s)
    url = "https://uk.indeed.com/jobs?q=data+engineer&l=Blackpool"

    class _Resp:
        status = 200

    class _Page:
        def __init__(self):
            self.url = url
            self.calls = []

        def is_closed(self):
            return False

        async def goto(self, u, wait_until=None):
            self.calls.append(u)
            return _Resp()

        async def wait_for_timeout(self, ms):
            return None

    page = _Page()

    async def fake_ensure(headless=None):
        sess._page = page
        sess._headless = True
        return page

    async def fake_snap(text_chars=0, **kwargs):
        return {"url": page.url, "title": "Jobs in Blackpool | Indeed", "text": "Graduate data engineer jobs " * 5, "elements": [], "frame_count": 1}

    async def fake_quick():
        return "state"

    async def fake_settle(*a, **k):
        return None

    sess.ensure = fake_ensure  # type: ignore[method-assign]
    sess._snap = fake_snap  # type: ignore[method-assign]
    sess._quick_state = fake_quick  # type: ignore[method-assign]
    sess._settle = fake_settle  # type: ignore[method-assign]
    det = detect_challenge_page(403, "Just a moment...", "Verify you are human")
    sess._pacing.mark_challenge(url, det, action="open", http_status=403)
    sess._pacing._nav_count["indeed"] = 3

    out = await sess.open(url, captcha_verified=True, include_snapshot=False)
    assert out.get("status") != "challenge_required"
    assert out.get("http_status") == 200
    assert sess._pacing.active_challenge(url) is None
    assert len(page.calls) == 1


async def test_browser_open_wrapper_passes_captcha_verified_and_native_lock_error(
    tmp_path: Path, monkeypatch,
) -> None:
    s = _settings(tmp_path)
    mcp, _ = create_server(s)
    captured = {}

    async def fake_open(self, url, *a, **k):
        captured.update({"url": url, **k})
        return {"ok": True, "url": url, "http_status": 200, "title": "Jobs"}

    monkeypatch.setattr(BrowserSession, "open", fake_open)
    out = _payload(await mcp.call_tool("browser_open", {
        "url": "https://uk.indeed.com/jobs?q=data+engineer&l=Blackpool",
        "captcha_verified": True,
    }))
    assert out["ok"] is True
    assert captured["captcha_verified"] is True

    async def locked_open(self, *a, **k):
        raise BrowserError(
            "Work Researcher browser profile is still in use by the native Edge verification window. "
            "Close that window gracefully ... then call browser_open(url, captcha_verified=true) again."
        )

    monkeypatch.setattr(BrowserSession, "open", locked_open)
    locked = _payload(await mcp.call_tool("browser_open", {"url": "https://uk.indeed.com/jobs?q=x"}))
    assert locked["code"] == "native_edge_still_open" and locked["retryable"] is True
    assert "CloseMainWindow" in locked["next_action"] and "captcha_verified=true" in locked["next_action"]


async def test_get_status_exposes_captcha_attempt_policy(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    mcp, _ = create_server(s)
    out = _payload(await mcp.call_tool("get_status", {}))
    pacing = out["browser_pacing"]
    assert pacing["captcha_max_attempts"] == 10
    assert pacing["captcha_verify_timeout_s"] == 35.0
    assert pacing["native_edge_verification"] is True
