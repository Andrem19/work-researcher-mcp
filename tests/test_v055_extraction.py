"""v0.5.5 extraction regressions: Workday remote type, Rigzone/Halliburton
metadata and IDs, work-mode honesty and MWD vs m/w/d relevance."""
from __future__ import annotations

import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from work_researcher import dedup
from work_researcher.config import load_settings
from work_researcher.domain import JobCard, ProviderReport
from work_researcher.ranking import score_job
from work_researcher.server import create_server
from work_researcher.textutils import query_terms, term_coverage

PAGES = {
    "/workday": """<!doctype html><html><body><main>
      <article class="job-card">
        <a href="https://fugro.wd3.myworkdayjobs.com/en-US/Careers/job/Nootdorp-Netherlands/Boormeester_R0032663?q=geotechnical">Boormeester</a>
        <div>remote type On Site locations 6 Locations R0032663</div>
      </article>
      <article class="job-card">
        <a href="https://fugro.wd3.myworkdayjobs.com/en-US/Careers/job/Mississauga-Canada/Commercial-Manager---Canada_R0032734?q=geotechnical">Commercial Manager - Canada</a>
        <div>remote type Hybrid locations Mississauga, Canada R0032734</div>
      </article>
      <article class="job-card">
        <a href="https://fugro.wd3.myworkdayjobs.com/en-US/Careers/job/Cairo-Egypt/Tender-Engineer_R0032767?q=geotechnical">Tender Engineer</a>
        <div>remote type Remote locations Cairo, Egypt R0032767</div>
      </article>
      <article class="job-card">
        <a href="https://fugro.wd3.myworkdayjobs.com/en-US/Careers/job/London-UK/Flexible-Role_R0033000?q=geotechnical">Flexible Role</a>
        <div>remote type Remote or Hybrid locations London, UK R0033000</div>
      </article>
      <article class="job-card">
        <a href="https://fugro.wd3.myworkdayjobs.com/en-US/Careers/job/Aberdeen-UK/FIFO-Role_R0033001?q=geotechnical">FIFO Role</a>
        <div>remote type Onshore locations Aberdeen, UK R0033001 FIFO 28/28 rotation</div>
      </article>
    </main></body></html>""",
    "/rigzone": """<!doctype html><html><body><main>
      <article class="update-block">
        <div class="holder">
          <h3><a href="https://www.rigzone.com/oil/jobs/postings/1298075_MWD_Specialist?s=8">MWD Specialist</a></h3>
          <div>NES Fircroft&nbsp;&nbsp;Featured Employer</div>
          <div>Perth, WA, Australia</div>
        </div>
        <p>Ensure job deliverables are accurate and delivered on time. MWD / LWD operations.</p>
        <div>Posted: December 16, 2026</div>
      </article>
      <article class="update-block">
        <div class="holder">
          <h3><a href="https://www.rigzone.com/oil/jobs/postings/1298076_Geologist?s=8">Geologist</a></h3>
          <div>Leap29</div>
          <div>India, India</div>
        </div>
        <p>Geological reporting role.</p>
      </article>
    </main></body></html>""",
    "/halliburton": """<!doctype html><html><body><main>
      <article class="job-card">
        <a href="https://jobs.halliburton.com/job/Nisku-Associate-Field-Professional-MWD/1453611200/">Associate Field Professional - MWD</a>
        <p>Nisku, AB, CA, T9E 7R6</p>
        <p>Experience level entry. MWD field role.</p>
      </article>
      <article class="job-card">
        <a href="https://jobs.halliburton.com/job/Rio-Software-Tester-Landmark-Hybrid/1461019100/">Software Tester - Hybrid</a>
        <p>Rio de Janeiro, RJ, BR, 21941-907</p>
        <p>Hybrid role supporting MWD/SDL/DD field teams.</p>
      </article>
    </main></body></html>""",
    "/mwdbad": """<!doctype html><html><body><main>
      <article class="job-card" data-job-id="DE-1">
        <a href="https://www.rigzone.com/oil/jobs/postings/1287216_Accounting_Specialist_mwd/">Accounting Specialist (m/w/d)</a>
        <p>Eni Featured Employer</p><p>Wurzburg, BY, Germany</p>
        <p>Finance and accounting support for the German office.</p>
      </article>
      <article class="job-card" data-job-id="DE-2">
        <a href="https://www.rigzone.com/oil/jobs/postings/1298306_Safety_Engineer_mwd/">Safety Engineer (m/w/d)</a>
        <p>Eni Featured Employer</p><p>Oberhausen, NRW, Germany</p>
        <p>Safety engineering for the chemicals site.</p>
      </article>
    </main></body></html>""",
    "/jobs": """<!doctype html><html><body><main>
      <article class="job-card" data-job-id="GT-1">
        <a href="https://www.reed.co.uk/jobs/geotechnical-engineer-offshore/57670603">Geotechnical Engineer (Offshore)</a>
        <p>Ground investigation and reporting role.</p>
      </article>
      <article class="job-card" data-job-id="GT-2">
        <a href="https://www.reed.co.uk/jobs/geologist/57670604">Geologist</a>
        <p>General geology role.</p>
      </article>
    </main></body></html>""",
}


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = PAGES.get(self.path.split("?")[0], "<html><body>not found</body></html>")
        raw = body.encode("utf-8")
        self.send_response(200 if self.path.split("?")[0] in PAGES else 404)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *_args):
        return


@pytest.fixture(scope="module")
def tiny_site():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[general]\ndata_dir = "{(tmp_path / "data").as_posix()}"\n'
        f'cv_dir = "{(tmp_path / "cvs").as_posix()}"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n'
        '[search]\ndefault_location = "UK"\n'
        '[browser]\nheadless = true\nchannel = "msedge"\ndefault_timeout_ms = 8000\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir.mkdir(parents=True, exist_ok=True)
    s.cv_dir.mkdir(parents=True, exist_ok=True)
    s.db_path = s.data_dir / "v055_extract.db"
    return s


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    return json.loads(raw) if isinstance(raw, str) else raw


async def _extract(tmp_path: Path, tiny_site: str, path: str) -> dict:
    s = _settings(tmp_path)
    mcp, _ = create_server(s)
    try:
        await mcp.call_tool("browser_open", {"url": tiny_site + path})
        return _payload(await mcp.call_tool("browser_extract_cards", {"limit": 25}))
    finally:
        try:
            await mcp.call_tool("browser_close", {})
        except Exception:
            pass


async def test_workday_remote_type_value_not_label_and_ids_location(tmp_path: Path, tiny_site: str) -> None:
    data = await _extract(tmp_path, tiny_site, "/workday")
    cards = {c["title"]: c for c in data["cards"]}
    boor = cards["Boormeester"]
    assert boor["work_mode"] == "onsite"  # NOT "remote" from the label "remote type"
    assert boor["company"] == "Fugro"
    assert boor["location"] == "Multiple Locations"
    assert boor["requisition_id"] == "R0032663" and boor["source_job_id"] is None
    assert "q=" not in boor["href"]
    hyb = cards["Commercial Manager - Canada"]
    assert hyb["work_mode"] == "hybrid"
    assert hyb["location"] == "Mississauga, Canada"
    assert hyb["requisition_id"] == "R0032734"
    rem = cards["Tender Engineer"]
    assert rem["work_mode"] == "remote" and rem["location"] == "Cairo, Egypt"
    flex = cards["Flexible Role"]
    assert flex["work_mode"] is None and set(flex["work_modes"]) == {"remote", "hybrid"}
    fifo = cards["FIFO Role"]
    assert fifo["work_mode"] == "field"
    assert fifo["rotation_pattern"] == "fifo"


async def test_rigzone_and_halliburton_company_location_ids(tmp_path: Path, tiny_site: str) -> None:
    rz = await _extract(tmp_path, tiny_site, "/rigzone")
    by_title = {c["title"]: c for c in rz["cards"]}
    mwd = by_title["MWD Specialist"]
    assert mwd["company"] == "NES Fircroft"
    assert mwd["location"] == "Perth, WA, Australia"
    assert mwd["source_job_id"] == "1298075"
    assert mwd["href"] == "https://www.rigzone.com/oil/jobs/postings/1298075_MWD_Specialist"
    geo = by_title["Geologist"]
    assert geo["company"] == "Leap29" and geo["location"] == "India, India"
    assert geo["source_job_id"] == "1298076"

    hb = await _extract(tmp_path, tiny_site, "/halliburton")
    hb_cards = {c["title"]: c for c in hb["cards"]}
    prof = hb_cards["Associate Field Professional - MWD"]
    assert prof["company"] == "Halliburton"
    assert prof["location"] == "Nisku, AB, CA, T9E 7R6"
    assert prof["source_job_id"] == "1453611200" and prof["requisition_id"] is None
    tester = hb_cards["Software Tester - Hybrid"]
    assert tester["work_mode"] == "hybrid"
    assert tester["source_job_id"] == "1461019100"


def test_mwd_does_not_match_german_mwd_gender_marker() -> None:
    terms = query_terms("MWD")
    assert term_coverage(terms, "Accounting Specialist (m/w/d)") == 0.0
    assert term_coverage(terms, "Sales Key Account Manager (m/w/d)") == 0.0
    assert term_coverage(terms, "MWD Specialist") == 1.0
    assert term_coverage(terms, "Measurement While Drilling Specialist") == 1.0
    assert term_coverage(terms, "MWD/LWD Field Engineer") == 1.0
    # Partial single-keyword relevance still scores above zero (not dropped blindly).
    cov = term_coverage(query_terms("engineering geologist offshore"), "Geologist")
    assert 0 < cov < 1

    bad = JobCard(source="rigzone.com", source_job_id="1287216",
                  url="https://www.rigzone.com/oil/jobs/postings/1287216_Accounting_Specialist_mwd/",
                  title="Accounting Specialist (m/w/d)", company="Eni",
                  description="Finance and accounting support for the German office.")
    good = JobCard(source="rigzone.com", source_job_id="1298075",
                   url="https://www.rigzone.com/oil/jobs/postings/1298075_MWD_Specialist",
                   title="MWD Specialist", company="NES Fircroft",
                   description="Ensure job deliverables are accurate on time.")
    sb, _ = score_job(bad, "MWD")
    sg, _ = score_job(good, "MWD")
    assert sg > sb


async def test_relevance_filter_skips_zero_match_but_keeps_partial(tmp_path: Path, monkeypatch) -> None:
    import work_researcher.server as srv_mod

    s = _settings(tmp_path)
    cards = [
        JobCard(source="rigzone.com", source_job_id="1287216",
                url="https://www.rigzone.com/oil/jobs/postings/1287216_Accounting_Specialist_mwd/",
                title="Accounting Specialist (m/w/d)", company="Eni",
                location_text="Wurzburg, Germany",
                description="Finance and accounting support for the German office."),
        JobCard(source="rigzone.com", source_job_id="1298306",
                url="https://www.rigzone.com/oil/jobs/postings/1298306_Safety_Engineer_mwd/",
                title="Safety Engineer (m/w/d)", company="Eni",
                location_text="Oberhausen, Germany",
                description="Safety engineering for the chemicals site."),
        JobCard(source="reed", source_job_id="57670603",
                url="https://www.reed.co.uk/jobs/geotechnical-engineer-offshore/57670603",
                title="Geotechnical Engineer (Offshore)", company="Geo Ltd",
                location_text="Aberdeen, UK",
                description="Ground investigation and reporting role."),
    ]

    async def fake_run_search(settings, params, prior_reports=None):
        return ({"rigzone.com": cards[:2], "reed": cards[2:]}, [
            ProviderReport(provider="rigzone.com", ok=True, status="ok", jobs=2, method="browser"),
            ProviderReport(provider="reed", ok=True, status="ok", jobs=1),
        ])

    monkeypatch.setattr(srv_mod, "run_search", fake_run_search)
    mcp, _ = create_server(s)
    out = _payload(await mcp.call_tool("search_jobs", {
        "query": "MWD", "search_id": "sch_rel", "context_window": 1000000,
        "location_policy": "any", "limit": 50, "compact": False,
    }))
    titles = [r["title"] for r in out["results"]]
    assert "Accounting Specialist (m/w/d)" not in titles
    assert "Safety Engineer (m/w/d)" not in titles
    assert out.get("relevance_skipped") == 3  # none of the three match query MWD

    # A partial single-keyword match must remain (not dropped blindly).
    out2 = _payload(await mcp.call_tool("search_jobs", {
        "query": "engineering geologist offshore geotechnical", "search_id": "sch_rel2",
        "context_window": 1000000, "location_policy": "any", "limit": 50, "compact": False,
    }))
    titles2 = [r.get("title") or "" for r in out2["results"]]
    assert any("Geotechnical Engineer" in t for t in titles2)
    assert "Accounting Specialist (m/w/d)" not in titles2
    assert any("Safety Engineer" in t for t in titles2)  # partial keyword match kept
    assert out2.get("relevance_skipped") == 1


def test_dedup_identities_for_workday_rigzone_halliburton_baker_slb() -> None:
    wd = dedup.extract_external_identity(
        url="https://fugro.wd3.myworkdayjobs.com/en-US/Careers/job/Cairo-Egypt/Tender-Engineer_R0032767?q=geotechnical")
    assert wd["host_family"] == "fugro.wd3.myworkdayjobs.com"
    assert wd["external_id"] == "r0032767" and wd["requisition_id"] == "r0032767"
    assert wd["id_kind"] == "fugro.wd3.myworkdayjobs.com_req"
    rz = dedup.extract_external_identity(url="https://www.rigzone.com/oil/jobs/postings/1298075_MWD_Specialist?s=8")
    assert rz["host_family"] == "rigzone.com" and rz["external_id"] == "1298075"
    hb = dedup.extract_external_identity(url="https://jobs.halliburton.com/job/Nisku-Associate-MWD/1453611200/")
    assert hb["host_family"] == "jobs.halliburton.com" and hb["external_id"] == "1453611200"
    bh = dedup.extract_external_identity(url="https://jobs.bakerhughes.com/job/Field-Specialist/175014/")
    assert bh["external_id"] == "175014" and bh["requisition_id"] == "175014"
    slb = dedup.extract_external_identity(url="https://careers.slb.com/jobdescription.aspx?id=87612")
    assert slb["host_family"] == "careers.slb.com" and slb["external_id"] == "87612"
    # Distinct Workday jobs never collide on the location slug.
    wd2 = dedup.extract_external_identity(
        url="https://fugro.wd3.myworkdayjobs.com/en-US/Careers/job/Cairo-Egypt/Other_Role_R0039999")
    assert wd2["external_id"] != wd["external_id"]


async def test_submit_observation_preserves_rotation_requisition_and_work_mode(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    mcp, _ = create_server(s)
    res = _payload(await mcp.call_tool("submit_job_observations", {
        "observations": [{
            "source": "fugro.wd3.myworkdayjobs.com",
            "url": "https://fugro.wd3.myworkdayjobs.com/en-US/Careers/job/Nootdorp-Netherlands/Boormeester_R0032663",
            "title": "Boormeester", "company": "Fugro",
            "location_text": "Multiple Locations",
            "work_mode": "On Site", "rotation_pattern": "FIFO 28/28",
            "requisition_id": "R0032663",
            "description": "Rotational offshore geotechnical drilling role on 28/28 FIFO rotation.",
        }],
        "query": "offshore geotechnical driller", "compact": False,
    }))
    item = next(it for it in res["items"] if it.get("job_id"))
    con = sqlite3.connect(s.db_path)
    con.row_factory = sqlite3.Row
    row = dict(con.execute("SELECT * FROM jobs WHERE id=?", (item["job_id"],)).fetchone())
    con.close()
    extra = json.loads(row["extra"])
    assert extra["work_mode"] == "on_site"
    assert extra["rotation_pattern"] == "fifo"
    assert extra["requisition_id"] == "R0032663"
    ext = extra.get("external_identity") or {}
    assert ext.get("external_id") == "r0032663"
    assert ext.get("requisition_id") == "r0032663"
