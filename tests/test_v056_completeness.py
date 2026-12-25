"""v0.5.6 completeness: read ALL card pages, save structured verification/
attractiveness metadata, and resume saved research/evaluations without rework."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from work_researcher import persistence as db
from work_researcher.config import load_settings
from work_researcher.server import create_server

CV_TEXT = (
    "Test Candidate\nBSc in Geology - Test University (2016)\n"
    "PROFILE\n8 years ground investigation, geotechnical site investigation, borehole "
    "logging, soil sampling and geological reporting. Full UK driving licence. "
    "Unrestricted right to work in the UK. English - working proficiency (B2).\n"
)
DESC = (
    "Graduate Geologist / Geotechnical Engineer. Join our ground investigation team to "
    "deliver site investigation projects across the UK. You will supervise boreholes, log "
    "soil and rock, collect samples, prepare factual and interpretive reports and work "
    "safely on site. Requirements: BSc in Geology or Geotechnical Engineering; experience "
    "in ground investigation, borehole logging and soil sampling; full UK driving licence; "
    "unrestricted right to work in the UK; good English communication. This is a training "
    "and development role with structured mentoring, career progression and professional "
    "chartership support. Salary competitive, permanent contract. The role sits within a "
    "supportive professional team delivering projects across the region with clear "
    "processes, documented records and reliable delivery for clients and stakeholders. "
    "Posted 2026-12-20."
)


def _cards_html() -> str:
    cards = []
    for i in range(1, 24):
        cards.append(
            f'<article class="job-card" data-job-id="C{i:02d}">'
            f'<a href="https://example.test/jobs/geologist-{i:02d}">Graduate Geologist {i:02d}</a>'
            f'<p>Ground investigation role {i:02d}. Requirements: BSc Geology.</p>'
            f'<p>Example Ground Ltd</p><p>Blackpool, UK</p></article>'
        )
    return '<!doctype html><html><body><main>' + ''.join(cards) + '</main></body></html>'


PAGES = {
    "/many": _cards_html(),
    "/paged": (
        '<!doctype html><html><body><main>'
        '<article class="job-card"><a href="https://example.test/jobs/geologist-01">'
        'Graduate Geologist 01</a><p>Ground investigation role.</p></article>'
        '</main><nav><a rel="next" href="/many">Next</a></nav></body></html>'
    ),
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


def _server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[general]\ndata_dir = "{(tmp_path / "data").as_posix()}"\n'
        f'cv_dir = "{(tmp_path / "cvs").as_posix()}"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n'
        'home_postcode = "FY2 9JF"\nmax_commute_miles = 50\ndaily_commute_miles = 25\n'
        'occasional_commute_miles = 50\nright_to_work = "Yes, I have the right to work in the UK"\n'
        '[evaluation]\nexcellent_match = 95\nstrong_match = 90\nstrategic_min_match = 80\n'
        'strategic_min_opportunity = 85\nlow_match_threshold = 80\n'
        '[browser]\nheadless = true\nchannel = "msedge"\ndefault_timeout_ms = 8000\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir.mkdir(parents=True, exist_ok=True)
    s.cv_dir.mkdir(parents=True, exist_ok=True)
    s.db_path = s.data_dir / "v056_complete.db"
    return s


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    return json.loads(raw) if isinstance(raw, str) else raw


async def test_reads_all_23_cards_without_loss_or_duplicates_and_exposes_next_action(tmp_path: Path) -> None:
    srv = _server()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    s = _settings(tmp_path)
    mcp, _ = create_server(s)
    try:
        opened = _payload(await mcp.call_tool("browser_open", {"url": base + "/many"}))
        assert opened["ok"] is True
        offset = 0
        seen: list[str] = []
        pages = 0
        last = None
        while pages < 20:
            page = _payload(await mcp.call_tool("browser_extract_cards", {"offset": offset, "limit": 25}))
            pages += 1
            last = page
            assert page["total"] == 23
            seen.extend(c["href"] for c in page["cards"])
            if page["has_more"]:
                assert page["next_offset"] == offset + page["returned"]
                assert page["next_action"]["tool"] == "browser_extract_cards"
                assert page["next_action"]["arguments"]["offset"] == page["next_offset"]
                offset = page["next_offset"]
            else:
                assert page["next_offset"] is None
                assert page["next_action"] is None
                break
        assert pages > 1
        assert len(seen) == 23 and len(set(seen)) == 23
        assert last["returned"] == 23 - offset
    finally:
        await mcp.call_tool("browser_close", {})
        srv.shutdown()
        srv.server_close()


async def test_next_action_switches_to_site_page_only_after_card_page_exhausted(tmp_path: Path) -> None:
    srv = _server()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    s = _settings(tmp_path)
    mcp, _ = create_server(s)
    try:
        await mcp.call_tool("browser_open", {"url": base + "/paged"})
        page = _payload(await mcp.call_tool("browser_extract_cards", {"offset": 0, "limit": 25}))
        assert page["has_more"] is False and page["returned"] == 1
        assert page["pagination"]["found"] is True
        assert page["next_action"]["tool"] == "browser_open"
        assert page["next_action"]["arguments"]["url"].endswith("/many")
    finally:
        await mcp.call_tool("browser_close", {})
        srv.shutdown()
        srv.server_close()


async def test_observation_persists_verification_status_and_reasons(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_geo", "filename": "Test_Candidate_CV_Engineering_Geology.docx",
            "path": "cvs/Test_Candidate_CV_Engineering_Geology.docx", "full_text": CV_TEXT,
            "doc_type": "cv", "purpose": "engineering_geology",
        })
        await conn.commit()
    mcp, _ = create_server(s)
    out = _payload(await mcp.call_tool("submit_job_observations", {
        "search_id": "geo_intl_2026", "cv_id": "cv_geo", "role_domain": "engineering_geology",
        "query": "graduate geologist", "compact": False,
        "observations": [{
            "source": "example.test", "url": "https://example.test/jobs/geo-1",
            "title": "Graduate Geologist", "company": "Example Ground Ltd",
            "location": "Blackpool, UK", "description": DESC,
            "source_job_id": "geo-1",
            "verification_status": "needs_full_jd",
            "attractiveness_reasons": ["offshore rotation", "sponsorship unknown"],
        }],
    }))
    jid = out["items"][0]["job_id"]
    job = _payload(await mcp.call_tool("get_job", {"job_ids": [jid], "include_description": True}))
    assert job["verification_status"] == "needs_full_jd"
    assert job["attractiveness_reasons"] == ["offshore rotation", "sponsorship unknown"]


async def test_resume_saved_context_and_reuse_evidence_without_duplicate_evaluation(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_geo", "filename": "Test_Candidate_CV_Engineering_Geology.docx",
            "path": "cvs/Test_Candidate_CV_Engineering_Geology.docx", "full_text": CV_TEXT,
            "doc_type": "cv", "purpose": "engineering_geology",
        })
        await conn.commit()
    mcp1, _ = create_server(s)
    created = _payload(await mcp1.call_tool("submit_job_observations", {
        "search_id": "geo_resume_2026", "cv_id": "cv_geo", "role_domain": "engineering_geology",
        "query": "graduate geologist", "compact": False,
        "observations": [{
            "source": "example.test", "url": "https://example.test/jobs/geo-resume",
            "title": "Graduate Geologist", "company": "Example Ground Ltd",
            "location": "Blackpool, UK", "description": DESC, "source_job_id": "geo-resume",
        }],
    }))
    jid = created["items"][0]["job_id"]
    first = _payload(await mcp1.call_tool("evaluate_jobs", {
        "search_id": "geo_resume_2026", "job_ids": [jid], "compact": False,
    }))
    assert first["evaluated"] == 1
    assert first["research_completion"]["status"] == "complete"

    # New MCP process: saved search, job description and evidence are reusable.
    mcp2, _ = create_server(s)
    stored = _payload(await mcp2.call_tool("list_stored_jobs", {
        "search_id": "geo_resume_2026", "limit": 10,
    }))
    assert stored["total"] == 1 and stored["jobs"][0]["job_id"] == jid
    done = _payload(await mcp2.call_tool("evaluate_jobs", {
        "search_id": "geo_resume_2026", "job_ids": [jid], "completion_check": True,
    }))
    assert done["ok"] is True and done["research_completion"]["status"] == "complete"
    again = _payload(await mcp2.call_tool("evaluate_jobs", {
        "search_id": "geo_resume_2026", "job_ids": [jid], "compact": False,
    }))
    assert again["evaluated"] == 1
    assert again["research_completion"]["status"] == "complete"
    async with db.connect(s.db_path) as conn:
        n = (await (await conn.execute(
            "SELECT COUNT(*) FROM match_evaluations WHERE job_id=?", (jid,))).fetchone())[0]
        assert n == 1
