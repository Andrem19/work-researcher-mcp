"""Stage 2 card 04: generic extracted job cards, Smart Apply upload verification,
honest browser coverage statuses, and typed extract schema."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from mock_ats import start_mock_ats  # noqa: E402

from work_researcher import browser as browser_mod  # noqa: E402
from work_researcher import persistence as db  # noqa: E402
from work_researcher import providers as providers_mod  # noqa: E402
from work_researcher import server as server_mod  # noqa: E402
from work_researcher.config import load_settings  # noqa: E402
from work_researcher.domain import JobCard, ProviderReport  # noqa: E402
from work_researcher.providers.base import ProviderSkip  # noqa: E402
from work_researcher.server import create_server  # noqa: E402

CV_NAME = "Candidate_CV_Engineering_Geology.docx"
CV_BYTES = b"PK\x03\x04 synthetic docx fixture for Smart Apply " * 20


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
    (tmp_path / "cvs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "cvs" / CV_NAME).write_bytes(CV_BYTES)
    return s


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    return json.loads(raw) if isinstance(raw, str) else raw


@pytest.fixture
def env(tmp_path: Path):
    srv = start_mock_ats()
    s = _settings(tmp_path)
    mcp, _ = create_server(s)
    yield s, mcp, tmp_path, srv
    srv.close()


def _find(snap, *, tag=None, name=None, etype=None):
    for e in snap.get("elements") or []:
        if tag and e.get("tag") != tag:
            continue
        if name is not None and e.get("name") != name:
            continue
        if etype and (e.get("type") or "").lower() != etype:
            continue
        return e
    raise AssertionError(f"element not found: {tag} {name} {etype}")


async def _call(mcp, name, args):
    return _payload(await mcp.call_tool(name, args))


async def test_job_extraction_jsonld_and_cards_in_one_call(env) -> None:
    s, mcp, tmp_path, srv = env
    metrics = {"calls_new": 0, "schema_errors": 0}
    try:
        metrics["calls_new"] += 1
        snap = await _call(mcp, "browser_open", {
            "url": srv.base_url + "/jobs-jsonld", "extract": "jobs", "include_snapshot": True,
        })
        assert snap.get("error") is None, snap
        jobs = snap.get("jobs") or []
        assert snap["job_count"] == 2 and snap["extraction_method"] == "jsonld"
        by_title = {j["title"]: j for j in jobs}
        j1 = by_title["Graduate Engineering Geologist"]
        assert j1["url"] == "https://uk.indeed.com/viewjob?jk=aaaa1111bbbb2222"
        assert j1["source"] == "indeed" and j1["source_job_id"] == "aaaa1111bbbb2222"
        assert j1["company"] == "North Geo Ltd"
        assert "Blackpool" in (j1["location_text"] or "")
        assert "36000" in (j1["salary_raw"] or "") and "40000" in (j1["salary_raw"] or "")
        assert j1["work_mode"] == "remote"
        assert "borehole logging" in (j1["text"] or "")
        j2 = by_title["Field Geologist"]
        assert j2["source"] == "glassdoor" and j2["source_job_id"]
        assert j2["company"] == "Field Geo Ltd"
        assert "Preston" in (j2["location_text"] or "")
        assert "35000" in (j2["salary_raw"] or "")
        assert j2["work_mode"] == "hybrid"
        assert "nationwide travel" in (j2["text"] or "")
        assert "Search results" in (snap.get("text") or "")

        metrics["calls_new"] += 1
        cards_snap = await _call(mcp, "browser_open", {
            "url": srv.base_url + "/jobs-cards", "extract": "jobs", "include_snapshot": True,
        })
        assert cards_snap.get("error") is None, cards_snap
        cjobs = cards_snap.get("jobs") or []
        assert cards_snap["job_count"] == 2 and cards_snap["extraction_method"] == "dom_cards"
        cby = {j["title"]: j for j in cjobs}
        c1 = cby["Graduate Geologist"]
        assert c1["url"] == "https://uk.indeed.com/viewjob?jk=1111222233334444"
        assert c1["source"] == "indeed" and c1["source_job_id"] == "1111222233334444"
        assert c1["company"] == "Rock Labs Ltd" and c1["location_text"] == "Blackpool"
        assert "34,000" in (c1["salary_raw"] or "")
        assert c1["work_mode"] == "hybrid"
        assert "ground investigation" in (c1["text"] or "")
        c2 = cby["Field Geologist"]
        assert c2["source"] == "reed" and c2["source_job_id"] == "57712345"
        assert c2["company"] == "Field Geo Ltd" and c2["location_text"] == "Lancaster"
        assert "36,500" in (c2["salary_raw"] or "")
        assert c2["work_mode"] == "field"

        # Snapshot extract reuses the same universal fallback; empty page stays honest.
        metrics["calls_new"] += 1
        again = await _call(mcp, "browser_snapshot", {"extract": "jobs"})
        assert again.get("job_count") == 2
        metrics["calls_new"] += 1
        empty = await _call(mcp, "browser_open", {
            "url": srv.base_url + "/jobs-empty", "extract": "jobs", "include_snapshot": True,
        })
        assert empty.get("jobs") == [] and empty["job_count"] == 0
        assert empty["extraction_method"] == "none"
        assert "No matching jobs" in (empty.get("text") or "")

        # Tool schemas expose the typed enum and still keep broad browser_eval fallback.
        tools = await mcp.list_tools()
        snap_tool = next(t for t in tools if t.name == "browser_snapshot")
        open_tool = next(t for t in tools if t.name == "browser_open")
        for t in (snap_tool, open_tool):
            schema = t.input_schema if hasattr(t, "input_schema") else t.inputSchema
            extract_schema = schema["properties"]["extract"]
            assert "jobs" in json.dumps(extract_schema)
        ev_desc = next(t for t in tools if t.name == "browser_eval").description or ""
        assert "Call this tool directly" in ev_desc
        assert "DeferredToolCall" not in ev_desc
        out = os.environ.get("CARD04_EXTRACT_METRICS_PATH")
        if out:
            Path(out).write_text(json.dumps(metrics, indent=2), encoding="utf-8")
    finally:
        await _call(mcp, "browser_close", {})


async def test_smart_apply_upload_conversion_delay_foreign_old_and_reject(env, monkeypatch) -> None:
    s, mcp, tmp_path, srv = env
    cv_path = str(tmp_path / "cvs" / CV_NAME)
    try:
        # A) Successful DOCX->PDF conversion: input.files is cleared but a NEW
        # preview proves the target PDF; confirmed file is never re-uploaded.
        snap = await _call(mcp, "browser_open", {
            "url": srv.base_url + "/smart-apply?mode=ok&delay=300", "include_snapshot": True,
        })
        file_ref = _find(snap, tag="input", etype="file")["n"]
        up = await _call(mcp, "browser_upload", {"n": file_ref, "file_path": cv_path})
        u = up["upload"]
        assert u["confirmed"] is True and u["status"] == "confirmed"
        assert u["evidence"] == "converted_preview"
        assert u["document_filename"] == "Candidate_CV_Engineering_Geology.pdf"
        assert u["processing_state"] == "done"
        assert u["input_files"] == []
        count = await _call(mcp, "browser_eval", {"js": "() => window.__uploadCount"})
        assert count["result"] == 1
        dup = await _call(mcp, "browser_upload", {"n": file_ref, "file_path": cv_path})
        assert dup["upload"]["confirmed"] is True and dup["upload"]["duplicate_prevented"] is True
        count2 = await _call(mcp, "browser_eval", {"js": "() => window.__uploadCount"})
        assert count2["result"] == 1, "confirmed upload must not be sent again"

        # B) Still converting beyond wait timeout => pending, never confirmed or re-uploaded.
        monkeypatch.setattr(browser_mod, "UPLOAD_SETTLE_TIMEOUT_S", 0.35)
        snap = await _call(mcp, "browser_open", {
            "url": srv.base_url + "/smart-apply?mode=ok&delay=1500", "include_snapshot": True,
        })
        file_ref = _find(snap, tag="input", etype="file")["n"]
        slow = await _call(mcp, "browser_upload", {"n": file_ref, "file_path": cv_path})
        su = slow["upload"]
        assert su["confirmed"] is False and su["status"] == "pending"
        assert su["processing_state"] == "processing" and su["retryable"] is False
        count = await _call(mcp, "browser_eval", {"js": "() => window.__uploadCount"})
        assert count["result"] == 1
        slow2 = await _call(mcp, "browser_upload", {"n": file_ref, "file_path": cv_path})
        assert slow2["upload"]["confirmed"] is False and slow2["upload"]["duplicate_prevented"] is True
        count2 = await _call(mcp, "browser_eval", {"js": "() => window.__uploadCount"})
        assert count2["result"] == 1

        # C) Foreign document in a changed preview -> rejected, not confirmed.
        snap = await _call(mcp, "browser_open", {
            "url": srv.base_url + "/smart-apply?mode=foreign&delay=100", "include_snapshot": True,
        })
        file_ref = _find(snap, tag="input", etype="file")["n"]
        foreign = await _call(mcp, "browser_upload", {"n": file_ref, "file_path": cv_path})
        fu = foreign["upload"]
        assert fu["confirmed"] is False and fu["status"] == "rejected"
        assert fu["evidence"] == "foreign_document" and "Existing_CV_Other.pdf" in fu["error"]

        # D) Old preview that already shows the target name is NOT new evidence.
        monkeypatch.setattr(browser_mod, "UPLOAD_SETTLE_TIMEOUT_S", 0.35)
        snap = await _call(mcp, "browser_open", {
            "url": srv.base_url + "/smart-apply?mode=old", "include_snapshot": True,
        })
        file_ref = _find(snap, tag="input", etype="file")["n"]
        old = await _call(mcp, "browser_upload", {"n": file_ref, "file_path": cv_path})
        ou = old["upload"]
        assert ou["confirmed"] is False and ou["status"] in ("unknown", "pending")
        assert ou["retryable"] is False

        # E) Extension-only target stem (.txt) does not confirm.
        snap = await _call(mcp, "browser_open", {
            "url": srv.base_url + "/smart-apply?mode=extension&delay=100", "include_snapshot": True,
        })
        file_ref = _find(snap, tag="input", etype="file")["n"]
        ext = await _call(mcp, "browser_upload", {"n": file_ref, "file_path": cv_path})
        eu = ext["upload"]
        assert eu["confirmed"] is False and eu["status"] == "rejected"
        assert eu["evidence"] == "foreign_document"

        # F) Explicit portal refusal is rejected immediately, never confirmed.
        snap = await _call(mcp, "browser_open", {
            "url": srv.base_url + "/smart-apply?mode=reject", "include_snapshot": True,
        })
        file_ref = _find(snap, tag="input", etype="file")["n"]
        rej = await _call(mcp, "browser_upload", {"n": file_ref, "file_path": cv_path})
        ru = rej["upload"]
        assert ru["confirmed"] is False and ru["status"] == "rejected"
        assert ru["evidence"] == "explicit_error" and "unsupported" in ru["error"].lower()
    finally:
        await _call(mcp, "browser_close", {})


def test_earthworks_skipped_by_domain_is_not_reused_across_unrelated_queries(tmp_path: Path, monkeypatch) -> None:
    s = _settings(tmp_path)
    calls = {"earthworks": 0}

    class EarthworksFake:
        async def fetch(self, query, cfg):
            calls["earthworks"] += 1
            if "geolog" not in str(query).lower():
                raise ProviderSkip("geoscience queries only", status="skipped_by_domain")
            return [JobCard(source="earthworks", url="https://www.earthworks-jobs.com/jobs/field-geologist",
                            title="Field Geologist", company="Direct Geo Ltd",
                            description="Ground investigation field geologist role " * 8)]

    monkeypatch.setattr(providers_mod, "provider_modules", lambda _s: {"earthworks": EarthworksFake()})
    params = {"query": "Data Engineer", "location": "UK", "limit_per_source": 5}
    import asyncio

    cards1, reports1 = asyncio.run(providers_mod.run_search(s, params))
    assert cards1.get("earthworks", []) == [] and reports1[0].status == "skipped_by_domain"
    prior = {"earthworks": reports1[0].model_dump()}
    cards2, reports2 = asyncio.run(providers_mod.run_search(
        s, {**params, "query": "Geologist", "search_id": "unused"}, prior_reports=prior,
    ))
    assert calls["earthworks"] == 2, "Earthworks must be checked for the related query, not served a cached skip"
    assert cards2["earthworks"] and reports2[0].status == "ok" and reports2[0].reused is False


async def test_browser_pass_empty_and_partial_coverage_statuses(tmp_path: Path, monkeypatch) -> None:
    s = _settings(tmp_path)
    api_job = JobCard(
        source="reed", source_job_id="57722222",
        url="https://www.reed.co.uk/jobs/graduate-geologist/57722222",
        title="Graduate Geologist", company="Direct Geo Ltd",
        location_text="Blackpool", description="Ground investigation graduate role " * 8,
    )
    reports = [
        ProviderReport(provider="reed", ok=True, status="ok", jobs=1, method="html", query="Geologist"),
        ProviderReport(provider="cv-library", ok=True, status="browser_required", jobs=0,
                       method="browser", query="Geologist", browser_required=True,
                       browser_fallback="open CV-Library"),
        ProviderReport(provider="glassdoor", ok=True, status="browser_required", jobs=0,
                       method="browser", query="Geologist", browser_required=True,
                       browser_fallback="open Glassdoor UK"),
    ]

    async def fake_run_search(_settings, params, prior_reports=None):
        return {"reed": [api_job]}, reports

    monkeypatch.setattr(server_mod, "run_search", fake_run_search)
    mcp, _ = create_server(s)
    first = _payload(await mcp.call_tool("search_jobs", {
        "query": "Geologist", "location": "Blackpool", "limit_per_source": 5,
        "context_window": 1000000,
    }))
    sid = first["search_id"]
    cov0 = {e["source"]: e for e in first["source_coverage"]}
    assert cov0["cv-library"]["status"] == "browser_required"
    assert cov0["glassdoor"]["status"] == "browser_required"

    # Browser pass completed with no CV-Library findings and only partial Glassdoor access.
    res = _payload(await mcp.call_tool("submit_job_observations", {
        "observations": [], "search_id": sid, "query": "Geologist",
        "source_statuses": {"cv-library": "empty", "glassdoor": "partial"},
    }))
    assert res["stored"] == 0 and res["search_id"] == sid
    assert res["source_statuses"] == {"cv-library": "empty", "glassdoor": "partial"}
    cov = {e["source"]: e for e in res["source_coverage"]}
    assert cov["cv-library"]["status"] == "empty" and cov["cv-library"]["method"] == "browser"
    assert cov["cv-library"]["browser_required"] is False
    assert cov["glassdoor"]["status"] == "partial" and cov["glassdoor"]["method"] == "browser"
    assert "gap" not in json.dumps(cov["glassdoor"])  # no invented results/findings
    summary = res["coverage_summary"]
    assert "cv-library" in summary["empty_sources"]
    assert "glassdoor" in summary["partial_sources"]
    assert "cv-library" not in summary["browser_required_sources"]

    page = _payload(await mcp.call_tool("search_jobs", {"search_id": sid}))
    cov2 = {e["source"]: e for e in page["source_coverage"]}
    assert cov2["cv-library"]["status"] == "empty"
    assert cov2["glassdoor"]["status"] == "partial"


async def test_travel_percentage_is_not_inferred_from_willing_to_travel(tmp_path: Path) -> None:
    from work_researcher import tracker

    s = _settings(tmp_path)
    card = JobCard(
        source="reed", source_job_id="57733333",
        url="https://www.reed.co.uk/jobs/field-geologist/57733333",
        title="Field Geologist", company="Direct Geo Ltd", location_text="Blackpool",
        description="Field based role; willing to travel is required. Ground investigation and logging.",
    )
    async with db.connect(s.db_path) as conn:
        from work_researcher import dedup

        decs, rmap, _ = dedup.resolution_map_detailed([card], [])
        hm = await db.upsert_jobs(conn, [card], rmap, decisions=decs)
        job_id = hm[decs[0]["card_hash"]][0]
        await db.upsert_cv(conn, {
            "id": "cv_geo", "filename": "Candidate_CV_Engineering_Geology.docx",
            "path": str(tmp_path / "cvs" / CV_NAME),
            "full_text": "BSc Geology. Ground investigation.", "tags": "['engineering_geology']",
            "doc_type": "cv", "purpose": "engineering_geology",
        })
        await conn.commit()
        plan = await tracker.start_application(conn, s, job_id, cv_id="cv_geo", user_confirmed=True)
        await conn.commit()
    assert plan["ok"] is True
    questions = plan["plan"]["questions_for_user"]
    assert any("travel" in q.lower() and "percentage" in q.lower() for q in questions)
    assert "75%" not in json.dumps(plan, ensure_ascii=False)
