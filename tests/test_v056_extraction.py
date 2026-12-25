"""v0.5.6 Browser Extract Cards fixes: Airswift structure/nav links, Rigzone false
IDs, saved Fugro Workday Remote Type values and MWD vs German m/w/d relevance."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from work_researcher.config import load_settings
from work_researcher.server import create_server

AIRSWIFT = """<!doctype html><html><body>
<header><a href="https://www.airswift.com/jobs">Find Jobs</a></header>
<main><section class="c-card-job__list">
  <article class="c-card-job-item">
    <div class="c-card-job-item__top">
      <p class="c-card-job-item__top-cell c-card-job-item__top-cell--left">Contract</p>
      <p class="c-card-job-item__top-cell c-card-job-item__top-cell--right">4 Nov 2026</p>
    </div>
    <div>
      <p class="c-card-job-item__location">Brownsville, Texas, United States</p>
      <p class="c-card-job-item__title"><a href="https://www.airswift.com/jobs/piping-field-engineer-specialist-1282957">Piping Field Engineer Specialist</a></p>
      <p class="c-card-job-item__summary">We are looking for a Piping Field Engineer Specialist.</p>
    </div>
  </article>
  <article class="c-card-job-item">
    <div class="c-card-job-item__top">
      <p class="c-card-job-item__top-cell c-card-job-item__top-cell--left">Contract</p>
      <p class="c-card-job-item__top-cell c-card-job-item__top-cell--right">27 Oct 2026</p>
    </div>
    <div>
      <p class="c-card-job-item__location">Westlake, United States</p>
      <p class="c-card-job-item__title"><a href="https://www.airswift.com/jobs/field-engineer-iii-1282483">Field Engineer III</a></p>
      <p class="c-card-job-item__summary">Job Title: Field Engineer III Duration: 1-year contract.</p>
    </div>
  </article>
</section></main>
<footer><ul class="c-footer__job-list"><li class="c-footer__job-item"><a href="https://www.airswift.com/jobs">View all jobs</a></li></ul></footer>
</body></html>"""

AIRSWIFT_MWD_EMPTY = """<!doctype html><html><body><main><p>No job results</p></main>
<footer><ul class="c-footer__job-list"><li class="c-footer__job-item"><a href="https://www.airswift.com/jobs">View all jobs</a></li></ul></footer>
</body></html>"""

RIGZONE_MWD = """<!doctype html><html><body><main>
  <article class="update-block">
    <div class="holder"><h3><a href="https://www.rigzone.com/oil/jobs/postings/1298075_MWD_Specialist?s=8">MWD Specialist</a></h3>
      <div>NES Fircroft&nbsp;&nbsp;Featured Employer</div><div>Perth, WA, Australia</div></div>
    <p>Ensure job deliverables are accurate. Measurement-While-Drilling (MWD) / LWD operations.</p>
  </article>
  <article class="update-block">
    <div class="holder"><h3><a href="https://www.rigzone.com/oil/jobs/postings/1287216_Accounting_Specialist_mwd/">Accounting Specialist (m/w/d)</a></h3>
      <div>Eni&nbsp;&nbsp;Featured Employer</div><div>Wurzburg, BY, Germany</div></div>
    <p>Finance and accounting support for the German office.</p>
  </article>
  <article class="update-block">
    <div class="holder"><h3><a href="https://www.rigzone.com/oil/jobs/postings/1298306_Safety_Engineer_mwd/">Safety Engineer (m/w/d)</a></h3>
      <div>Eni&nbsp;&nbsp;Featured Employer</div><div>Oberhausen, NRW, Germany</div></div>
    <p>Safety engineering for the chemicals site.</p>
  </article>
  <article class="update-block">
    <div class="holder"><h3><a href="https://www.rigzone.com/oil/jobs/postings/1296462_Sales_Key_Account_Manager_mwd/">Sales Key Account Manager Industry &amp; Automotive (m/w/d)</a></h3>
      <div>Eni&nbsp;&nbsp;Featured Employer</div><div>Wurzburg, BY, Germany</div></div>
    <p>Featured Employer 1 Stellenbezeichnung: Standort: Wurzburg, Deutschland Stellenreferenznummer: 34169 Vertragsart: Unbefristet Sprachanforderungen: Englisch (Mittelstufe) Fur ... MWD / LWD, Sales Posted:</p>
  </article>
  <article class="update-block">
    <div class="holder"><h3><a href="https://www.rigzone.com/oil/jobs/postings/1294897_Field_Engineer_MLWD/">Field Engineer MLWD - Sperry Drilling Svcs</a></h3>
      <div>Halliburton</div><div>Macae, RJ, Brazil</div></div>
    <p>Field Engineer MLWD role supporting drilling operations and client requirements.</p>
  </article>
  <article class="update-block">
    <div class="holder"><h3><a href="https://www.rigzone.com/oil/jobs/postings/1299001_MWD_Field_Engineer_mwd/">MWD Field Engineer (m/w/d)</a></h3>
      <div>Example Drilling GmbH</div><div>Celle, Germany</div></div>
    <p>MWD/LWD field operations and tool maintenance for drilling projects.</p>
  </article>
</main></body></html>"""

FUGRO_SAVED = """<!doctype html><html><body><main>
  <article class="job-card"><h3><a href="https://fugro.wd3.myworkdayjobs.com/en-US/Careers/job/Houston-Texas/Field-Geologist---Land_R0031974">Field Geologist - Land</a></h3>
    <div>remote type On Site locations 2 Locations R0031974</div></article>
  <article class="job-card"><h3><a href="https://fugro.wd3.myworkdayjobs.com/en-US/Careers/job/Perth-Australia/Graduate-Project-Engineer_R0032270">Graduate Project Engineer</a></h3>
    <div>remote type Hybrid locations Perth, Australia R0032270</div></article>
  <article class="job-card"><h3><a href="https://fugro.wd3.myworkdayjobs.com/en-US/Careers/job/Paramaribo-Suriname/Survey-Engineer_R0032410">Survey Engineer</a></h3>
    <div>locations Paramaribo, Suriname R0032410</div></article>
  <article class="job-card"><h3><a href="https://fugro.wd3.myworkdayjobs.com/en-US/Careers/job/Tuen-Mun-HK/Assistant-Engineer_R0025188">Assistant Engineer</a></h3>
    <div>remote type On Site locations Fugro Technical Services Ltd. Tuen Mun HK R0025188</div></article>
  <article class="job-card"><h3><a href="https://fugro.wd3.myworkdayjobs.com/en-US/Careers/job/Aberdeen-UK/FIFO-Role_R0033001">FIFO Role</a></h3>
    <div>remote type Onshore locations Aberdeen, UK R0033001 FIFO 28/28 rotation</div></article>
  <article class="job-card"><h3><a href="https://fugro.wd3.myworkdayjobs.com/en-US/Careers/job/Cairo-Egypt/Remote-Role_R0033002">Remote Role</a></h3>
    <div>remote type Remote locations Cairo, Egypt R0033002</div></article>
</main></body></html>"""

PAGES = {"/airswift": AIRSWIFT, "/airswift-mwd": AIRSWIFT_MWD_EMPTY,
         "/rigzone-mwd": RIGZONE_MWD, "/fugro-saved": FUGRO_SAVED}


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
    s.db_path = s.data_dir / "v056_extract.db"
    return s


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    return json.loads(raw) if isinstance(raw, str) else raw


async def _extract(tmp_path: Path, url: str) -> dict:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    s = _settings(tmp_path)
    mcp, _ = create_server(s)
    try:
        await mcp.call_tool("browser_open", {"url": base + url})
        return _payload(await mcp.call_tool("browser_extract_cards", {"limit": 25}))
    finally:
        try:
            await mcp.call_tool("browser_close", {})
        except Exception:
            pass
        srv.shutdown()
        srv.server_close()


async def test_airswift_real_cards_extract_location_contract_date_and_id_without_nav(tmp_path: Path) -> None:
    data = await _extract(tmp_path, "/airswift")
    titles = [c["title"] for c in data["cards"]]
    assert titles == ["Piping Field Engineer Specialist", "Field Engineer III"]
    assert "View all jobs" not in titles and "Find Jobs" not in titles
    first = data["cards"][0]
    assert first["company"] is None  # Airswift is the agency; no end employer is invented
    assert first["location"] == "Brownsville, Texas, United States"
    assert first["contract_type"] == "contract"
    assert first["posted_at"] == "4 Nov 2026"
    assert first["source_job_id"] == "1282957"
    assert first["work_mode"] is None  # a job title "Field Engineer" is not a field-based arrangement

    empty = await _extract(tmp_path, "/airswift-mwd")
    assert empty["total"] == 0 and empty["cards"] == [] and empty["warnings"]


async def test_rigzone_german_reference_never_captured_as_source_job_id(tmp_path: Path) -> None:
    data = await _extract(tmp_path, "/rigzone-mwd?sk=MWD")
    cards = {c["title"]: c for c in data["cards"]}
    # German finance/safety/sales ads match only m/w/d (or an unrelated category tail).
    for bad in ("Accounting Specialist (m/w/d)", "Safety Engineer (m/w/d)",
                "Sales Key Account Manager Industry & Automotive (m/w/d)"):
        assert bad not in cards
    assert data["query"] == "MWD" and data["query_relevance_filtered"] == 3
    # Genuine MWD / Measurement-While-Drilling / MLWD cards are kept, including one with m/w/d.
    assert "MWD Specialist" in cards
    assert "MWD Field Engineer (m/w/d)" in cards
    assert "Field Engineer MLWD - Sperry Drilling Svcs" in cards
    assert cards["MWD Specialist"]["source_job_id"] == "1298075"
    assert cards["MWD Field Engineer (m/w/d)"]["source_job_id"] == "1299001"
    # No card has the old regex fragment.
    assert all(c.get("source_job_id") != "erenznummer" for c in data["cards"])

    # Without a page query, the German card remains visible, but its URL ad ID wins
    # over the prose label ("Stellenreferenznummer: 34169" is a requisition, not the ad ID).
    raw = await _extract(tmp_path, "/rigzone-mwd")
    raw_cards = {c["title"]: c for c in raw["cards"]}
    sales = raw_cards["Sales Key Account Manager Industry & Automotive (m/w/d)"]
    assert sales["source_job_id"] == "1296462" and sales["requisition_id"] == "34169"


async def test_fugro_saved_workday_remote_type_values_are_onsite_hybrid_remote_not_label(tmp_path: Path) -> None:
    data = await _extract(tmp_path, "/fugro-saved")
    cards = {c["title"]: c for c in data["cards"]}
    fg = cards["Field Geologist - Land"]
    assert fg["work_mode"] == "onsite" and fg["location"] == "Multiple Locations"
    assert fg["requisition_id"] == "R0031974" and fg["source_job_id"] is None
    grad = cards["Graduate Project Engineer"]
    assert grad["work_mode"] == "hybrid" and grad["location"] == "Perth, Australia"
    survey = cards["Survey Engineer"]
    assert survey["work_mode"] is None and survey["location"] == "Paramaribo, Suriname"
    asst = cards["Assistant Engineer"]
    assert asst["work_mode"] == "onsite" and "Tuen Mun" in asst["location"]
    fifo = cards["FIFO Role"]
    assert fifo["work_mode"] == "field" and fifo["rotation_pattern"] == "fifo"
    assert cards["Remote Role"]["work_mode"] == "remote"
