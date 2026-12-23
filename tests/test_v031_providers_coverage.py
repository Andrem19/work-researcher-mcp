"""v0.3.1 source coverage, Earthworks HTTP/2 fallback and observation provenance (card 04)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from work_researcher import dedup
from work_researcher import persistence as db
from work_researcher import providers as providers_mod
from work_researcher import server as server_mod
from work_researcher.config import load_settings
from work_researcher.domain import JobCard, ProviderReport
from work_researcher.providers import earthworks
from work_researcher.providers.base import ProviderSkip, SearchQuery
from work_researcher.server import create_server


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[general]\ndata_dir = "data"\ncv_dir = "cvs"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n'
        '[search]\ndefault_location = "UK"\n'
        '[providers.reed]\nenabled = true\n'
        '[providers.totaljobs]\nenabled = true\n',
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


async def test_earthworks_falls_back_to_http1_when_h2_unavailable(monkeypatch) -> None:
    html = (
        '<html><head><script type="application/ld+json">'
        + json.dumps({
            "@type": "JobPosting",
            "title": "Field Geologist",
            "url": "https://www.earthworks-jobs.com/jobs/uk-field-geologist",
            "identifier": "ew-1",
            "datePosted": "2026-12-20",
            "description": "UK field geologist role, site investigation and logging.",
            "hiringOrganization": {"@type": "Organization", "name": "Example Geoscience Ltd"},
            "jobLocation": {"@type": "Place", "address": {
                "@type": "PostalAddress", "addressLocality": "Manchester", "addressCountry": "UK",
            }},
        })
        + "</script></head><body>ok</body></html>"
    )
    captured: dict = {}

    class FakeResp:
        status_code = 200
        text = html

    class FakeClient:
        def __init__(self, **kwargs):
            captured["http2"] = kwargs.get("http2")
            captured["ua"] = (kwargs.get("headers") or {}).get("User-Agent")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            return FakeResp()

    monkeypatch.setattr(earthworks, "_http2_available", lambda: False)
    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    cards = await earthworks.fetch(
        SearchQuery({"query": "Geologist", "location": "UK", "limit": 10}), {"uk_only": True}
    )
    assert captured["http2"] is False
    assert "Firefox/128.0" in (captured["ua"] or "")
    assert len(cards) == 1 and cards[0].title == "Field Geologist"
    assert cards[0].company == "Example Geoscience Ltd"
    assert cards[0].source == "earthworks"


async def test_earthworks_uses_h2_when_available(monkeypatch) -> None:
    # h2 is a declared portable dependency now.
    assert earthworks._http2_available() is True


async def test_run_search_statuses_reuse_and_browser_fallbacks(tmp_path: Path, monkeypatch) -> None:
    settings = _settings(tmp_path)
    calls = {"totaljobs": 0, "reed": 0}

    class BlockedMod:
        async def fetch(self, query, cfg):
            calls["totaljobs"] += 1
            raise ProviderSkip("Totaljobs blocked HTTP 403 — use browser_* tools", status="blocked")

    class OkMod:
        async def fetch(self, query, cfg):
            calls["reed"] += 1
            return [JobCard(source="reed", url=f"https://www.reed.co.uk/jobs/x/{57700000+calls['reed']}",
                            title="Geologist", company="Direct Employer Ltd",
                            description="Ground investigation geologist role " * 10)]

    monkeypatch.setattr(providers_mod, "provider_modules", lambda _s: {"totaljobs": BlockedMod(), "reed": OkMod()})
    params = {"query": "Geologist", "location": "UK", "limit_per_source": 5, "max_days_old": 14}
    _cards, reports = await providers_mod.run_search(settings, params)
    by = {r.provider: r for r in reports}
    assert by["totaljobs"].status == "blocked" and by["totaljobs"].browser_fallback
    assert by["reed"].status == "ok" and by["reed"].method == "html"
    for board in ("indeed", "cv-library", "glassdoor"):
        assert by[board].status == "browser_required"
        assert by[board].browser_required is True
        assert by[board].browser_fallback
    assert by["linkedin"].status == "skipped_by_domain"
    assert by["glassdoor"].method == "browser"

    # Same search_id second synonym: blocked provider is reused, not re-requested.
    prior = {r.provider: r.model_dump() for r in reports}
    _cards2, reports2 = await providers_mod.run_search(
        settings, {**params, "query": "Engineering Geologist"}, prior_reports=prior
    )
    by2 = {r.provider: r for r in reports2}
    assert calls["totaljobs"] == 1, "blocked provider must not be retried for a synonym"
    assert by2["totaljobs"].status == "blocked" and by2["totaljobs"].reused is True
    assert calls["reed"] == 2
    assert by2["reed"].reused is False

    # not_configured (jooble-like) also reused
    class SkipMod:
        async def fetch(self, query, cfg):
            calls.setdefault("jooble", 0)
            calls["jooble"] += 1
            raise ProviderSkip("not_configured: missing api_key", status="not_configured")

    monkeypatch.setattr(providers_mod, "provider_modules", lambda _s: {"jooble": SkipMod()})
    _c, r1 = await providers_mod.run_search(settings, params)
    _c, r2 = await providers_mod.run_search(
        settings, {**params, "query": "Geology"}, prior_reports={r.provider: r.model_dump() for r in r1}
    )
    assert calls["jooble"] == 1
    assert r2[0].reused is True and r2[0].status == "not_configured"


async def test_server_coverage_observation_contribution_and_freshness(tmp_path: Path, monkeypatch) -> None:
    settings = _settings(tmp_path)
    mcp, _ = create_server(settings)
    api_job = JobCard(
        source="reed", source_job_id="57711111",
        url="https://www.reed.co.uk/jobs/field-geologist/57711111",
        title="Field Geologist", company="Direct Geoscience Ltd",
        location_text="Blackpool", description="Ground investigation and borehole logging role. " * 8,
        posted_at=None,
    )
    reports = [
        ProviderReport(provider="reed", ok=True, status="ok", jobs=1, method="html", query="Geologist"),
        ProviderReport(provider="totaljobs", ok=False, status="blocked", jobs=0,
                       error="anti-bot Challenge Validation", method="html", query="Geologist",
                       browser_fallback="browser_open https://www.totaljobs.com/jobs/geologist"),
        ProviderReport(provider="earthworks", ok=True, status="empty", jobs=0, method="html", query="Geologist"),
        ProviderReport(provider="jooble", ok=True, status="not_configured", jobs=0,
                       error="missing api_key", method="api", query="Geologist"),
        ProviderReport(provider="findajob", ok=True, status="browser_required", jobs=0,
                       error="JS SPA", method="browser", query="Geologist",
                       browser_required=True, browser_fallback="browser_open https://www.jobs.service.gov.uk/jobs"),
        ProviderReport(provider="indeed", ok=True, status="browser_required", jobs=0,
                       error="browser pass required", method="browser", query="Geologist",
                       browser_required=True, browser_fallback="browser_open https://uk.indeed.com"),
        ProviderReport(provider="linkedin", ok=True, status="skipped_by_domain", jobs=0,
                       error="ToS manual only", method="browser", query="Geologist"),
    ]

    async def fake_run_search(_settings, params, prior_reports=None):
        return {"reed": [api_job]}, reports

    monkeypatch.setattr(server_mod, "run_search", fake_run_search)
    res = _payload(await mcp.call_tool("search_jobs", {
        "query": "Geologist", "location": "Blackpool", "limit": 10, "context_window": 1000000,
    }))
    sid = res["search_id"]
    assert res["total"] == 1
    cov = {e["source"]: e for e in res["source_coverage"]}
    assert cov["reed"]["status"] == "ok" and cov["reed"]["method"] == "html"
    assert cov["totaljobs"]["status"] == "blocked" and cov["totaljobs"]["browser_fallback"]
    assert cov["earthworks"]["status"] == "empty"
    assert cov["jooble"]["status"] == "not_configured"
    assert cov["findajob"]["status"] == "browser_required" and cov["findajob"]["browser_required"]
    assert cov["indeed"]["status"] == "browser_required"
    assert cov["linkedin"]["status"] == "skipped_by_domain"
    assert res["coverage_summary"]["browser_required_sources"] == ["findajob", "indeed"]
    assert res["coverage_summary"]["blocked_sources"] == ["totaljobs"]

    # Browser observation joins the same search_id with canonical ID/provenance/date.
    obs = _payload(await mcp.call_tool("submit_job_observations", {
        "search_id": sid,
        "query": "Geologist",
        "observations": [{
            "source": "indeed",
            "url": "https://uk.indeed.com/viewjob?jk=75ae33a1bdf1272a&utm_source=x",
            "title": "Graduate Engineering Geologist",
            "company": "Manual Observed Employer",
            "location_text": "Blackpool",
            "description": "Graduate engineering geologist role with ground investigation.",
            "observed_at": "2026-12-23T12:00:00+00:00",
            "discovered_via": "manual_browser_observation",
        }],
    }))
    assert obs["stored"] == 1 and obs["items"][0]["job_id"].startswith("job_")
    page = _payload(await mcp.call_tool("search_jobs", {"search_id": sid}))
    assert page["total"] == 2
    assert page["unique_jobs_by_channel"]["browser_observed_jobs"] == 1
    assert page["unique_jobs_by_channel"]["unique_jobs_by_source"]["indeed"] == 1
    assert page["unique_jobs_by_channel"]["unique_jobs_by_source"]["reed"] == 1
    cov2 = {e["source"]: e for e in page["source_coverage"]}
    assert cov2["indeed"]["status"] == "ok" and cov2["indeed"]["method"] == "browser"
    # find observed row in the page (page contains both small rows)
    obs_brief = next(r for r in page["results"] if r.get("title") == "Graduate Engineering Geologist")
    assert obs_brief["observed"] is True
    assert obs_brief["observed_at"] == "2026-12-23T12:00:00+00:00"
    assert obs_brief["discovered_via"] == "manual_browser_observation"

    stored = _payload(await mcp.call_tool("list_stored_jobs", {"search_id": sid, "company": "Manual Observed"}))
    assert stored["total"] == 1
    sj = stored["jobs"][0]
    assert sj["observed"] is True and sj["observed_at"] == "2026-12-23T12:00:00+00:00"
    assert sj["discovered_via"] == "manual_browser_observation"
    assert sj["canonical_url_key"].endswith("jk=75ae33a1bdf1272a")


async def test_stale_cached_facts_are_not_reused_after_ttl(tmp_path: Path) -> None:
    async with db.connect(tmp_path / "fresh.db") as conn:
        old = JobCard(
            source="reed", url="https://www.reed.co.uk/jobs/x/57722222",
            title="Geologist", company="Employer", location_text="Blackpool",
            description="short description",
            extra={
                "work_mode": "remote", "posted_by": "employer", "requirements_status": "match",
                "vacancy_closed": True, "closed_checked_at": "2026-01-01T00:00:00+00:00",
            },
        )
        decs, rmap, _ = dedup.resolution_map_detailed([old], [])
        hm = await db.upsert_jobs(conn, [old], rmap, decisions=decs)
        jid, _ = hm[decs[0]["card_hash"]]
        # Backdate the stored facts beyond the 14-day TTL
        await conn.execute(
            "UPDATE jobs SET fetched_at=?, extra=? WHERE id=?",
            ("2026-01-01T00:00:00+00:00", json.dumps({
                "work_mode": "remote", "posted_by": "employer",
                "requirements_status": "match", "vacancy_closed": True,
                "closed_checked_at": "2026-01-01T00:00:00+00:00",
            }), jid),
        )
        new = JobCard(
            source="reed", url="https://www.reed.co.uk/jobs/x/57722222",
            title="Geologist", company="Employer", location_text="Blackpool",
            description="longer new description without cached facts " * 3,
            extra={},
        )
        decs2, rmap2, _ = dedup.resolution_map_detailed([new], await dedup.load_pool(conn))
        hm2 = await db.upsert_jobs(conn, [new], rmap2, decisions=decs2)
        assert hm2[decs2[0]["card_hash"]][0] == jid
        row = await db.get_job(conn, jid)
        extra = json.loads(row["extra"] or "{}")
        assert "work_mode" not in extra and "vacancy_closed" not in extra
        assert "closed_checked_at" not in extra and "requirements_status" not in extra
