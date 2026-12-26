"""v0.5.9 Glassdoor and CV-Library real-DOM extraction + SERP-pane JD flow."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from work_researcher import persistence as db
from work_researcher import providers as providers_mod
import work_researcher.browser as browser_mod
from work_researcher.browser import (
    BrowserSession,
    build_glassdoor_search_url,
    glassdoor_base_serp_url,
    glassdoor_select_job_url,
    resolve_glassdoor_search_url,
    source_for_host,
)
from work_researcher.config import load_settings
from work_researcher.server import _EXTRACT_JD_JS, _aggregate_source_coverage, create_server


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    data = tmp_path / "data"
    cv = tmp_path / "cvs"
    data.mkdir(parents=True, exist_ok=True)
    cv.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        f'[general]\ndata_dir = "{data.as_posix()}"\ncv_dir = "{cv.as_posix()}"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n'
        '[browser]\nheadless = true\nchannel = "msedge"\ndefault_timeout_ms = 8000\n'
        '[browser.pacing]\nforce_headed = false\nclick_delay_min_s = 0\nclick_delay_max_s = 0\n'
        'navigation_delay_min_s = 0\nnavigation_delay_max_s = 0\n'
        'burst_cooldown_min_s = 0\nburst_cooldown_max_s = 0\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.db_path = data / "v059.db"
    return s


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    return json.loads(raw) if isinstance(raw, str) else raw


GLASSDOOR_HTML = """<!doctype html><html><head><title>15 data analyst jobs in Blackpool, England, December 2026 | Glassdoor</title></head>
<body><main>
<ul>
<li data-jobid="1010329916501" data-test="jobListing" class="JobsList_jobListItem__wjTHv JobsList_selected__nFuMW">
  <div class="JobCard_jobCardWrapper__PxaJS JobCard_selected__68D0w" data-test="job-card-wrapper" data-selected="true">
    <span class="EmployerProfile_compactEmployerName__tMCl3">Perch Capital</span>
    <a data-test="job-title" class="JobCard_jobTitle__iv9_X" href="https://www.glassdoor.co.uk/job-listing/strategy-analyst-perch-capital-JV_IC3527387_KO0,16_KE17,30.htm?jl=1010329916501">Strategy Analyst</a>
    <a data-test="job-link" class="JobCard_trackingLink__Qrgku" href="/partner/jobListing.htm?jobListingId=1010329916501" target="_blank"></a>
    <div data-testid="emp-location" class="JobCard_location__OlBF2">Blackpool, England</div>
    <div data-testid="detailSalary" class="JobCard_salaryEstimate__2YJoq">£38k - £45k (Employer provided)</div>
    <div data-testid="job-age" class="JobCard_listingAge__oT9jg">30d+</div>
    <div data-test="descSnippet" class="JobCard_jobDescriptionSnippet__bKYPL">Work with the Operations Team and use SQL to improve strategies.</div>
    <button type="button" data-test="show-more-cta" class="ShowMoreCTA_showMore__EtZpZ">Show more</button>
  </div>
</li>
<li data-jobid="1010348050957" data-test="jobListing" class="JobsList_jobListItem__wjTHv">
  <div class="JobCard_jobCardWrapper__PxaJS" data-test="job-card-wrapper" data-selected="false">
    <span class="EmployerProfile_compactEmployerName__tMCl3">Evri Group</span>
    <a data-test="job-title" class="JobCard_jobTitle__iv9_X" href="https://www.glassdoor.co.uk/job-listing/data-analyst-evri-JV_IC3527416_KO0,12_KE13,17.htm?jl=1010348050957">Data Analyst</a>
    <div data-testid="emp-location" class="JobCard_location__OlBF2">Preston, North West England, England</div>
    <div data-testid="detailSalary" class="JobCard_salaryEstimate__2YJoq">£32k - £36k (Employer provided)</div>
    <div data-testid="job-age" class="JobCard_listingAge__oT9jg">17d</div>
    <div data-test="descSnippet" class="JobCard_jobDescriptionSnippet__bKYPL">For business customers, we offer consolidated deliveries.</div>
  </div>
</li>
</ul>
<div class="JobDetails_jobDetailsContainer__y9P3L">
  <header data-test="job-details-header">Perch Capital Strategy Analyst</header>
  <div class="JobDetails_jobDescription__uW_fK">At Perch Group, our vision is clear: lead UK debt purchase with data-driven analysis. Use SQL, Power BI and stakeholder engagement to improve strategies. This is the complete Glassdoor job description text for validation. Requirements include SQL, data analysis, stakeholder communication, reporting, problem solving, and attention to detail. To apply, submit your CV through the employer site and confirm your right to work in the UK.</div>
</div>
</main></body></html>"""

CV_LIBRARY_HTML = """<!doctype html><html><head><title>data analyst Jobs in Blackpool, Borough of Blackpool | 82 Vacancies | CV-Library</title></head>
<body><main>
<div data-qa="job-card-1" class="Card_card__ySwWs JobCard_job__XjIdN">
  <h2 data-testid="job-card-title"><a data-qa="job-title-link" href="/job/225953422/snowflake-data-analyst?search_id=search.abc">Snowflake Data Analyst</a></h2>
  <span data-qa="job-card-company-link-1">La International</span>
  <div data-qa="job-card-location-1">Hybrid in Manchester, Greater Manchester (40 miles)</div>
  <div data-qa="job-card-salary-1">£425 - £474 per day</div>
  <div data-qa="job-card-job-type-1">Contract</div>
  <p class="JobCard_descText__ZAlTx">Data Analyst Your responsibilities: analyse reporting processes and migrate SQL to Snowflake.</p>
  <time data-qa="job-card-posted-1" datetime="2026-12-21T12:43:34Z">5 days ago</time>
</div>
<div data-qa="job-card-2" class="Card_card__ySwWs JobCard_job__XjIdN">
  <h2 data-testid="job-card-title"><a data-qa="job-title-link" href="/job/225951066/data-analyst?search_id=search.abc">Data Analyst</a></h2>
  <span data-qa="job-card-company-link-1">DCV Technologies</span>
  <div data-qa="job-card-location-1">Manchester, Greater Manchester</div>
  <div data-qa="job-card-salary-1">£450 - £475 per day</div>
  <div data-qa="job-card-job-type-1">Contract</div>
  <p class="JobCard_descText__ZAlTx">Mode of working: Hybrid /2 days in office. Analyse data using SQL.</p>
  <time data-qa="job-card-posted-1" datetime="2026-12-18T16:49:05Z">8 days ago</time>
</div>
<a data-qa="next" rel="next" href="/data-analyst-jobs-in-blackpool?distance=50&amp;page_number=2">Next</a>
<div class="JobView_jobDescription__F3vPA">Data Analyst. Full CV-Library job description: analyse reporting processes, migrate SQL to Snowflake, optimise queries, and collaborate with business analysts. Essential requirements include SQL, data modelling, stakeholder communication and experience delivering reliable reporting in a hybrid team environment.</div>
</main></body></html>"""


async def test_glassdoor_url_builder_resolver_and_selection(monkeypatch) -> None:
    expected = (
        "https://www.glassdoor.co.uk/Job/blackpool-data-analyst-jobs-"
        "SRCH_IL.0,9_IC3527387_KO10,22.htm"
    )
    assert build_glassdoor_search_url(
        "www.glassdoor.co.uk", "data analyst", "blackpool", 3527387,
    ) == expected

    async def fake_locations(host: str, term: str):
        return [
            {"id": 3525123, "cityName": "Blackpool", "country2LetterIso": "NZ", "locationType": "C"},
            {"id": 3527387, "cityName": "Blackpool", "country2LetterIso": "GB", "locationType": "C"},
        ]

    monkeypatch.setattr(browser_mod, "_fetch_glassdoor_locations", fake_locations)
    friendly = (
        "https://www.glassdoor.co.uk/Job/jobs.htm?"
        "sc.keyword=data+analyst&sc.location=Blackpool"
    )
    assert await resolve_glassdoor_search_url(friendly) == expected
    # UK-wide / no-location falls back to the keyword redirect page without
    # making an autocomplete call; detail URLs are never rewritten.
    async def should_not_call(*a, **k):  # pragma: no cover
        raise AssertionError("autocomplete must not be called")

    monkeypatch.setattr(browser_mod, "_fetch_glassdoor_locations", should_not_call)
    assert await resolve_glassdoor_search_url(
        "https://www.glassdoor.co.uk/Job/jobs.htm?sc.keyword=data+analyst&sc.location=UK"
    ) == "https://www.glassdoor.co.uk/Job/jobs.htm?sc.keyword=data+analyst"
    detail = "https://www.glassdoor.co.uk/job-listing/strategy-analyst-perch-capital-JV_IC3527387_KO0,16_KE17,30.htm?jl=1010329916501"
    assert await resolve_glassdoor_search_url(detail) == detail


def test_glassdoor_serp_and_select_job_url_helpers() -> None:
    serp = "https://www.glassdoor.co.uk/Job/blackpool-data-analyst-jobs-SRCH_IL.0,9_IC3527387_KO10,22.htm"
    dirty = serp + "?jl=1010329916501&utm_source=x"
    assert glassdoor_base_serp_url(dirty) == serp
    assert glassdoor_base_serp_url(
        "https://www.glassdoor.co.uk/job-listing/data-analyst-evri-JV_IC3527416_KO0,12_KE13,17.htm?jl=1010348050957"
    ) == ""
    assert glassdoor_select_job_url(dirty, "1010348050957") == serp + "?jl=1010348050957"
    assert source_for_host("www.glassdoor.co.uk") == "glassdoor"
    assert source_for_host("www.cv-library.co.uk") == "cv-library"


def test_provider_fallbacks_contain_working_direct_urls() -> None:
    q = providers_mod.SearchQuery({
        "query": "data analyst", "location": "Blackpool", "radius_miles": 50,
    })
    cv = providers_mod._fallback_for("cv-library", q)
    assert cv is not None
    assert "https://www.cv-library.co.uk/data-analyst-jobs-in-blackpool?distance=50" in cv
    gd = providers_mod._fallback_for("glassdoor", q)
    assert gd is not None
    assert "https://www.glassdoor.co.uk/Job/jobs.htm?sc.keyword=data+analyst&sc.location=Blackpool" in gd
    q2 = providers_mod.SearchQuery({"query": "data analyst", "location": "UK"})
    gd2 = providers_mod._fallback_for("glassdoor", q2)
    assert "sc.location=" not in gd2
    cv2 = providers_mod._fallback_for("cv-library", q2)
    assert "https://www.cv-library.co.uk/data-analyst-jobs" in cv2


async def test_glassdoor_real_dom_extraction_and_full_jd_pane(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    sess = BrowserSession(s)
    try:
        async def route_handler(route):
            await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=GLASSDOOR_HTML)

        # Install a routing helper after the context starts.
        page = await sess.ensure(headless=True)
        await page.route("https://www.glassdoor.co.uk/**", route_handler)
        serp = "https://www.glassdoor.co.uk/Job/blackpool-data-analyst-jobs-SRCH_IL.0,9_IC3527387_KO10,22.htm"
        opened = await sess.open(serp, include_snapshot=False)
        assert opened.get("http_status") == 200 and opened.get("status") != "challenge_required"
        cards = await sess.extract_cards(limit=25, offset=0)
        assert cards["total_unfiltered"] == 2 and cards["total"] == 2
        assert cards["pagination"]["found"] is False  # Show more = JD expand, not pagination
        first = next(c for c in cards["cards"] if c["source_job_id"] == "1010329916501")
        assert first["title"] == "Strategy Analyst" and first["company"] == "Perch Capital"
        assert first["location"] == "Blackpool, England"
        assert first["salary"]["raw"].startswith("£38k - £45k")
        assert first["posted_at"] == "30d+"
        assert first["href"].endswith("?jl=1010329916501")
        assert first["source"] == "glassdoor" and first["source_page_url"] == serp
        assert "Operations Team" in first["snippet"]
        jd_raw = await sess.evaluate(_EXTRACT_JD_JS)
        jd = jd_raw.get("result", jd_raw)
        assert jd["selector"] == '[class*="JobDetails_jobDescription" i]'
        assert "complete Glassdoor job description" in jd["text"]
        # Selecting a job in the SERP pane lives on the same URL via ?jl=.
        selected = glassdoor_select_job_url(serp, "1010348050957")
        assert selected.endswith("?jl=1010348050957")
    finally:
        await sess.close()


async def test_cv_library_real_dom_extraction_and_full_jd(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    sess = BrowserSession(s)
    try:
        async def route_handler(route):
            await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=CV_LIBRARY_HTML)

        page = await sess.ensure(headless=True)
        await page.route("https://www.cv-library.co.uk/**", route_handler)
        url = "https://www.cv-library.co.uk/data-analyst-jobs-in-blackpool?distance=50"
        opened = await sess.open(url, include_snapshot=False)
        assert opened.get("http_status") == 200
        cards = await sess.extract_cards(limit=25, offset=0)
        assert cards["total"] == 2
        first = next(c for c in cards["cards"] if c["source_job_id"] == "225953422")
        assert first["company"] == "La International"
        assert first["location"] == "Manchester, Greater Manchester"
        assert first["work_mode"] == "hybrid"
        assert first["contract_type"] == "contract"
        assert first["salary"] == {"raw": "£425 - £474 per day", "currency": "GBP", "period": "day"}
        assert "responsibilities" in first["snippet"]
        assert first["href"] == "https://www.cv-library.co.uk/job/225953422/snowflake-data-analyst"
        second = next(c for c in cards["cards"] if c["source_job_id"] == "225951066")
        assert second["work_mode"] == "hybrid"  # from "Mode of working: Hybrid /2 days..."
        assert cards["pagination"]["next_url"] == (
            "https://www.cv-library.co.uk/data-analyst-jobs-in-blackpool?distance=50&page_number=2"
        )
        assert cards["next_action"]["tool"] == "browser_open"
        jd_raw = await sess.evaluate(_EXTRACT_JD_JS)
        jd = jd_raw.get("result", jd_raw)
        assert jd["selector"] == '[class*="JobView_jobDescription" i]'
        assert "Full CV-Library job description" in jd["text"]
    finally:
        await sess.close()


async def test_submit_observation_source_page_url_and_fetch_glassdoor_serp_pane(
    tmp_path: Path, monkeypatch,
) -> None:
    s = _settings(tmp_path)
    mcp, _ = create_server(s)
    async with db.connect(s.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_gd", "filename": "CV_Data.docx",
            "path": str(tmp_path / "cvs" / "CV_Data.docx"),
            "full_text": "Data engineering, SQL, Python, Power BI.",
            "tags": "['data_engineering']", "doc_type": "cv",
            "purpose": "data_engineering",
        })
        await conn.commit()
    serp = "https://www.glassdoor.co.uk/Job/blackpool-data-analyst-jobs-SRCH_IL.0,9_IC3527387_KO10,22.htm"
    out = _payload(await mcp.call_tool("submit_job_observations", {
        "search_id": "sch_gd_v059",
        "cv_id": "cv_gd",
        "role_domain": "data_engineering",
        "source_statuses": {"glassdoor": "ok"},
        "observations": [{
            "source": "glassdoor",
            "url": "https://www.glassdoor.co.uk/job-listing/strategy-analyst-perch-capital-JV_IC3527387_KO0,16_KE17,30.htm?jl=1010329916501",
            "source_job_id": "1010329916501",
            "title": "Strategy Analyst",
            "company": "Perch Capital",
            "location": "Blackpool, England",
            "salary": "£38k - £45k (Employer provided)",
            "posted_at": "30d+",
            "source_page_url": serp,
        }],
    }))
    assert out["stored"] == 1
    async with db.connect(s.db_path) as conn:
        row = await (await conn.execute("SELECT id, extra FROM jobs WHERE source='glassdoor'")).fetchone()
    job_id = row["id"]
    extra = json.loads(row["extra"])
    assert extra["source_page_url"] == serp

    opened: list[str] = []

    class FakeSession:
        async def open(self, url: str):
            opened.append(url)
            return {"ok": True, "status": "ok", "http_status": 200,
                    "url": url, "title": "15 data analyst jobs in Blackpool | Glassdoor"}

        def _active(self):
            class A:
                async def wait_for_timeout(self, ms: int) -> None:
                    await asyncio.sleep(0)
            return A()

        async def evaluate(self, js: str):
            return {"result": {
                "text": "At Perch Group, our vision is clear: complete Glassdoor job description "
                        "text with SQL, Power BI, stakeholder engagement and strategy responsibilities.",
                "selector": '[class*="JobDetails_jobDescription" i]',
                "url": opened[-1],
                "body_text_sample": "Data Analyst Blackpool",
            }}

    monkeypatch.setattr(browser_mod, "get_session", lambda _s: FakeSession())
    res = _payload(await mcp.call_tool("fetch_job_description", {"job_ids": [job_id]}))
    assert res["succeeded"] == 1 and res["failed"] == 0
    assert opened == [serp + "?jl=1010329916501"]  # never opens the blocked /job-listing/ URL
    assert res["results"][0]["selector"] == '[class*="JobDetails_jobDescription" i]'
    async with db.connect(s.db_path) as conn:
        row2 = await (await conn.execute("SELECT description, extra FROM jobs WHERE id=?", (job_id,))).fetchone()
    assert "complete Glassdoor job description" in row2["description"]
    ex2 = json.loads(row2["extra"])
    assert ex2["source_page_url"] == serp and int(ex2.get("description_fetch_attempts") or 0) == 0
    got = _payload(await mcp.call_tool("get_job", {"job_ids": [job_id]}))
    assert got.get("source_page_url") == serp


async def test_submit_observation_autofills_glassdoor_source_page_from_active_tab(
    tmp_path: Path, monkeypatch,
) -> None:
    s = _settings(tmp_path)
    mcp, _ = create_server(s)
    async with db.connect(s.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_gd2", "filename": "CV_Data2.docx",
            "path": str(tmp_path / "cvs" / "CV_Data2.docx"),
            "full_text": "Data engineering, SQL, Python.",
            "tags": "['data_engineering']", "doc_type": "cv",
            "purpose": "data_engineering",
        })
        await conn.commit()
    serp = "https://www.glassdoor.co.uk/Job/blackpool-data-analyst-jobs-SRCH_IL.0,9_IC3527387_KO10,22.htm"

    class FakeBrowser:
        running = True

        class _Page:
            url = serp + "?jl=1010329916501"

        _page = _Page()

    monkeypatch.setattr(browser_mod, "get_session", lambda _s: FakeBrowser())
    out = _payload(await mcp.call_tool("submit_job_observations", {
        "search_id": "sch_gd_autofill",
        "cv_id": "cv_gd2",
        "role_domain": "data_engineering",
        "source_statuses": {"glassdoor": "ok"},
        "observations": [{
            "source": "glassdoor",
            "url": "https://www.glassdoor.co.uk/job-listing/strategy-analyst-perch-capital-JV_IC3527387_KO0,16_KE17,30.htm?jl=1010329916501",
            "source_job_id": "1010329916501",
            "title": "Strategy Analyst",
            "company": "Perch Capital",
            "location": "Blackpool, England",
        }],
    }))
    assert out["stored"] == 1
    async with db.connect(s.db_path) as conn:
        row = await (await conn.execute("SELECT extra FROM jobs WHERE source='glassdoor'")).fetchone()
    assert json.loads(row["extra"])["source_page_url"] == serp
