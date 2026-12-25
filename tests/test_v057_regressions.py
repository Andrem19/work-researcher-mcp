"""v0.5.7 regressions: NES Fircroft low-match practical_group guard, third-person
company prose filtering, compact evaluate_jobs continuation page density,
ObservationIn employer alias, and browser_extract_cards Halliburton/NES/Coveo fixes."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from pydantic import ValidationError

from work_researcher import persistence as db
from work_researcher.config import load_settings
from work_researcher.domain import ObservationIn
from work_researcher.evidence_match import classify_requirement_item
from work_researcher.server import create_server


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
    s.db_path = s.data_dir / "v057_test.db"
    return s


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    if hasattr(raw, "text"):
        raw = raw.text
    return json.loads(raw) if isinstance(raw, str) else raw


def test_observation_in_accepts_employer_alias_and_rejects_conflict() -> None:
    obs1 = ObservationIn(
        source="smartrecruiters.com",
        title="Geotechnical Engineer",
        employer="Gardline (Boskalis)",
    )
    assert obs1.company == "Gardline (Boskalis)"

    obs2 = ObservationIn(
        source="smartrecruiters.com",
        title="Geotechnical Engineer",
        company="Gardline (Boskalis)",
        employer="Gardline (Boskalis)",
    )
    assert obs2.company == "Gardline (Boskalis)"

    with pytest.raises(ValidationError):
        ObservationIn(
            source="smartrecruiters.com",
            title="Geotechnical Engineer",
            company="Gardline",
            employer="Fugro",
        )


def test_third_person_client_prose_excluded_as_company_description() -> None:
    c1 = classify_requirement_item(
        "Their leading technologies and ability to apply them safely and effectively create value for customers.",
        normalized="Their leading technologies and ability to apply them safely and effectively create value for",
        section="body",
    )
    assert c1["requirement_type"] == "company_description"
    assert c1["dimension"] == "excluded"

    c2 = classify_requirement_item(
        "Our client is a leading global energy services company operating in 40 countries.",
        normalized="Our client is a leading global energy services company",
        section="body",
    )
    assert c2["requirement_type"] == "company_description"
    assert c2["dimension"] == "excluded"


@pytest.mark.asyncio
async def test_low_match_full_jd_not_promoted_to_promising_verification_required(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    cv_file = s.cv_dir / "Andrew_Remniow_CV_Engineering_Geology.docx"
    cv_file.write_bytes(b"placeholder")
    await db.init_db(s.db_path)
    async with db.connect(s.db_path) as conn:
        await conn.execute(
            """INSERT INTO cvs(id, filename, path, sha256, size, mtime, full_text, text_preview,
               doc_type, purpose, is_active, indexed_at)
               VALUES('cv_geo', 'Andrew_Remniow_CV_Engineering_Geology.docx', ?, 'sha_geo', 100, 1.0,
               'BSc Geology. Field Geologist in UK. Trial pits, soil logging, pile testing. Full UK driving licence.',
               'BSc Geology', 'cv', 'engineering_geology', 1, '2026-12-25T00:00:00+00:00')""",
            (str(cv_file),),
        )
        await conn.commit()

    mcp, _ = create_server(s)
    full_jd = (
        "MWD Specialist - Perth, Australia. Permanent, AUD 150,000 - 180,000 per annum. "
        "Their leading technologies and ability to apply them safely and effectively create value for clients. "
        "Requirements: Experience in similar MWD/LWD positions 5 or more years is mandatory. "
        "Extensive offshore directional drilling and LWD logging track record required. "
        "Must hold valid BOSIET and current OGUK offshore medical certificate. "
        "Australian working rights preferred. " + ("Detailed offshore drilling operations. " * 20)
    )
    sub = _payload(await mcp.call_tool("submit_job_observations", {
        "search_id": "v057_nes_test",
        "cv_id": "cv_geo",
        "role_domain": "engineering_geology",
        "observations": [{
            "source": "nesfircroft.com",
            "title": "MWD Specialist",
            "employer": "NES Fircroft",
            "location": "Perth, Western Australia, Australia",
            "url": "https://www.nesfircroft.com/job/mwd-specialist-34044/",
            "salary": "AUD 150,000 - 180,000",
            "work_mode": "field",
            "rotation_pattern": "rotation",
            "description": full_jd,
        }],
    }))
    assert sub["stored"] == 1
    jid = sub["items"][0]["job_id"]

    res = _payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": "v057_nes_test",
        "job_ids": [jid],
        "compact": False,
        "assessments": {
            jid: {
                "requirements": [
                    {
                        "original_text": "Experience in similar MWD/LWD positions 5 or more years is mandatory.",
                        "normalized": "5+ years MWD/LWD experience",
                        "category": "B",
                        "status": "CONFIRMED_GAP",
                        "compensable": False,
                        "rationale": "Candidate has no MWD/LWD drilling experience",
                    },
                    {
                        "original_text": "Must hold valid BOSIET and current OGUK offshore medical certificate.",
                        "normalized": "Valid BOSIET and OGUK medical",
                        "category": "C",
                        "status": "UNKNOWN",
                        "compensable": True,
                        "rationale": "Timing before start vs application not specified",
                    },
                ],
            }
        },
    }))
    all_cards = [c for g in res["groups"].values() for c in g]
    assert len(all_cards) == 1
    card = all_cards[0]
    assert card["practical_group"] == "not_recommended"
    assert not any("leading technologies" in u.lower() for u in (card.get("match", {}).get("unknown_conditions") or []))


@pytest.mark.asyncio
async def test_evaluate_jobs_compact_continuation_packs_multiple_records(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    cv_file = s.cv_dir / "Andrew_Remniow_CV_Engineering_Geology.docx"
    cv_file.write_bytes(b"placeholder")
    await db.init_db(s.db_path)
    async with db.connect(s.db_path) as conn:
        await conn.execute(
            """INSERT INTO cvs(id, filename, path, sha256, size, mtime, full_text, text_preview,
               doc_type, purpose, is_active, indexed_at)
               VALUES('cv_geo', 'Andrew_Remniow_CV_Engineering_Geology.docx', ?, 'sha_geo', 100, 1.0,
               'BSc Geology. Field Geologist in UK. Full UK driving licence.',
               'BSc Geology', 'cv', 'engineering_geology', 1, '2026-12-25T00:00:00+00:00')""",
            (str(cv_file),),
        )
        await conn.commit()

    mcp, _ = create_server(s)
    obs = []
    for i in range(10):
        obs.append({
            "source": "rigzone.com",
            "title": f"Field Geologist Role {i}",
            "company": f"EnergyCo {i}",
            "location": "Aberdeen, UK",
            "url": f"https://www.rigzone.com/oil/jobs/postings/{1299000 + i}_Field_Geologist_{i}/",
            "description": f"Requirements: BSc in Geology or Earth Sciences. Role #{i}. " + ("Offshore field work. " * 30),
        })
    sub = _payload(await mcp.call_tool("submit_job_observations", {
        "search_id": "v057_paging",
        "cv_id": "cv_geo",
        "role_domain": "engineering_geology",
        "observations": obs,
        "compact": False,
    }))
    jids = [it["job_id"] for it in sub["items"]]
    assert len(jids) == 10

    page0 = _payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": "v057_paging", "job_ids": jids, "compact": True,
    }))
    assert page0["returned"] >= 2
    assert page0["has_more"] is True
    assert page0["next_cursor"]

    page1 = _payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": "v057_paging", "cursor": page0["next_cursor"],
    }))
    assert page1["returned"] >= 3
    assert "detail_hint" not in page1
    assert "coverage_summary" not in page1
    assert "unique_jobs_by_channel" not in page1


HALLIBURTON_PAGER = """<!doctype html><html><body><main>
  <table class="searchResults"><tbody>
    <tr class="data-row"><td><a href="/job/Nisku-Associate-Field-Prof/1453611200/">Associate Field Professional - MWD</a></td><td>Nisku, AB, CA</td></tr>
  </tbody></table>
  <nav class="pagination" aria-label="Pagination">
    <ul>
      <li><a href="/search/?q=MWD&startrow=0" title="First Page">«</a></li>
      <li><a href="/search/?q=MWD&startrow=0">1</a></li>
      <li><a href="/search/?q=MWD&startrow=25">2</a></li>
      <li><a href="/search/?q=MWD&startrow=50">3</a></li>
      <li><a href="/search/?q=MWD&startrow=375" title="Last Page">»</a></li>
    </ul>
  </nav>
</main></body></html>"""

NES_DELAYED_SPA = """<!doctype html><html><body><main id="app"><p>Loading...</p></main>
<script>
setTimeout(() => {
  document.getElementById('app').innerHTML = `
    <article class="job-card">
      <h3><a href="https://www.nesfircroft.com/job/mwd-specialist-34044/">MWD Specialist</a></h3>
      <div class="location">Perth, Western Australia</div>
    </article>`;
}, 400);
</script></body></html>"""


@pytest.mark.asyncio
async def test_browser_extract_cards_halliburton_next_not_last_and_nes_spa_settle(tmp_path: Path) -> None:
    pages = {
        "/search/": HALLIBURTON_PAGER,
        "/nes": NES_DELAYED_SPA,
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            body = pages.get(path, "<html><body>404</body></html>").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        s = _settings(tmp_path)
        mcp, _ = create_server(s)
        try:
            await mcp.call_tool("browser_open", {"url": f"http://127.0.0.1:{port}/search/?q=MWD"})
            res1 = _payload(await mcp.call_tool("browser_extract_cards", {"limit": 25, "offset": 0}))
            assert res1["pagination"]["found"] is True
            assert "startrow=25" in (res1["pagination"]["next_url"] or "")
            assert "startrow=375" not in (res1["pagination"]["next_url"] or "")

            await mcp.call_tool("browser_open", {"url": f"http://127.0.0.1:{port}/nes"})
            res2 = _payload(await mcp.call_tool("browser_extract_cards", {"limit": 25, "offset": 0}))
            assert res2["total"] == 1
            assert res2["cards"][0]["title"] == "MWD Specialist"
            assert res2["cards"][0]["source_job_id"] == "34044"
        finally:
            await mcp.call_tool("browser_close", {})
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_completion_check_matches_cleaned_description_hash(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    cv_file = s.cv_dir / "Andrew_Remniow_CV_Engineering_Geology.docx"
    cv_file.write_bytes(b"placeholder")
    await db.init_db(s.db_path)
    async with db.connect(s.db_path) as conn:
        await conn.execute(
            """INSERT INTO cvs(id, filename, path, sha256, size, mtime, full_text, text_preview,
               doc_type, purpose, is_active, indexed_at)
               VALUES('cv_geo', 'Andrew_Remniow_CV_Engineering_Geology.docx', ?, 'sha_geo', 100, 1.0,
               'BSc Geology. Field Geologist in UK. Full UK driving licence.',
               'BSc Geology', 'cv', 'engineering_geology', 1, '2026-12-25T00:00:00+00:00')""",
            (str(cv_file),),
        )
        await conn.commit()

    mcp, _ = create_server(s)
    # Adzuna-style raw chrome prefix that clean_description() strips before hashing.
    raw_desc = (
        "What? Where? Search Create alert Sign in Back to search results "
        "Geo-Environmental Engineer - Warrington. "
        "Requirements: BSc in Geology or Earth Sciences, full UK driving licence. "
        + ("Field investigation, trial pits, soil logging and technical reporting. " * 20)
    )
    sub = _payload(await mcp.call_tool("submit_job_observations", {
        "search_id": "v057_clean_hash",
        "cv_id": "cv_geo",
        "role_domain": "engineering_geology",
        "observations": [{
            "source": "adzuna",
            "title": "Geo-Environmental Engineer",
            "company": "Gattaca",
            "location": "Warrington, UK",
            "url": "https://www.adzuna.co.uk/jobs/details/9999999",
            "description": raw_desc,
        }],
    }))
    jid = sub["items"][0]["job_id"]

    await mcp.call_tool("evaluate_jobs", {
        "search_id": "v057_clean_hash",
        "job_ids": [jid],
        "compact": True,
    })
    cc = _payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": "v057_clean_hash",
        "job_ids": [jid],
        "completion_check": True,
    }))
    rc = cc["research_completion"]
    assert rc["status"] == "complete"
    assert rc["stale_or_wrong_cv_total"] == 0
    assert rc["evaluated_current"] == 1


@pytest.mark.asyncio
async def test_fetch_job_description_handles_large_15kb_page_without_persist_error(tmp_path: Path) -> None:
    long_body = (
        "Ground Investigation Engineer - Lancashire, up to £45,000. "
        "Requirements: BSc in Geology or Geotechnical Engineering, full UK driving licence. "
        + ("Site investigation, borehole logging, trial pits, factual geotechnical reporting. " * 220)
    )
    html_page = f"<!doctype html><html><head><title>GI Engineer</title></head><body><main><div class='job-description'>{long_body}</div></main></body></html>"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = html_page.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        s = _settings(tmp_path)
        cv_file = s.cv_dir / "Andrew_Remniow_CV_Engineering_Geology.docx"
        cv_file.write_bytes(b"placeholder")
        await db.init_db(s.db_path)
        async with db.connect(s.db_path) as conn:
            await conn.execute(
                """INSERT INTO cvs(id, filename, path, sha256, size, mtime, full_text, text_preview,
                   doc_type, purpose, is_active, indexed_at)
                   VALUES('cv_geo', 'Andrew_Remniow_CV_Engineering_Geology.docx', ?, 'sha_geo', 100, 1.0,
                   'BSc Geology. Field Geologist in UK. Full UK driving licence.',
                   'BSc Geology', 'cv', 'engineering_geology', 1, '2026-12-25T00:00:00+00:00')""",
                (str(cv_file),),
            )
            await conn.commit()

        mcp, _ = create_server(s)
        sub = _payload(await mcp.call_tool("submit_job_observations", {
            "search_id": "v057_long_jd",
            "cv_id": "cv_geo",
            "role_domain": "engineering_geology",
            "observations": [{
                "source": "central-alliance.current-vacancies.com",
                "title": "Ground Investigation Engineers",
                "company": "Central Alliance (RSK Group)",
                "location": "Lancashire, UK",
                "url": f"http://127.0.0.1:{port}/Jobs/FeedLink/4345442",
                "description": "Short card snippet",
            }],
        }))
        jid = sub["items"][0]["job_id"]
        try:
            res = _payload(await mcp.call_tool("fetch_job_description", {
                "search_id": "v057_long_jd",
                "job_ids": [jid],
            }))
            assert res["succeeded"] == 1
            assert res["failed"] == 0
            item = res["results"][0]
            assert item["ok"] is True
            assert item["status"] == "ok"
            assert item["description_length"] == 8000
        finally:
            await mcp.call_tool("browser_close", {})
    finally:
        server.shutdown()
        server.server_close()
