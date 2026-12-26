"""v0.5.13: end-to-end finding preservation and reconciliation invariants.

Covers the three mandatory loss scenarios on synthetic/anonymised fixtures:
- Stantec: card observed on pages in two directions but absent from import input
  is recovered and linked to both searches without transferring an unrelated app.
- Metal Solutions: truncated import response still maps index/external/internal
  id; unknown internal id is recovered from saved external ID; unresolved refs
  are counted rather than treated as "no prior application".
- Crowder: Software Test Engineer is not merged into Software Engineer via a
  stale alternate URL / similar title; developer application is unchanged; a
  genuine same-role cross-board duplicate still protects against resubmission.
Plus another employer with unknown IDs, interrupted import replay, completion
coverage for 7 of 237, and insufficient_evidence with a non-empty matrix.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from work_researcher import dedup, evidence_match as ev_mod, findings, persistence as db
from work_researcher.config import load_settings
from work_researcher.domain import JobCard, SearchParams
from work_researcher.evaluation import clean_description
from work_researcher.server import create_server
from work_researcher import browser as browser_mod

GEO_CV = (
    "Test Geologist\nBSc in Geology - Test University (2016)\n"
    "PROFILE\n8 years ground investigation, geotechnical site investigation, "
    "borehole logging, soil sampling and geological reporting. Full UK driving licence.\n"
)
DATA_CV = (
    "Test Data Engineer\nMSc Computer Science with Data Analytics (in progress)\n"
    "PROFILE\nPython, SQL, PostgreSQL, ETL pipelines, REST APIs, Docker, AWS, "
    "Power BI, data engineering and software engineering projects.\n"
)


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[general]\ndata_dir = "{(tmp_path / "data").as_posix()}"\n'
        f'cv_dir = "{(tmp_path / "cvs").as_posix()}"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n'
        'home_postcode = "FY2 9JF"\nmax_commute_miles = 50\n'
        'daily_commute_miles = 25\noccasional_commute_miles = 50\n'
        'right_to_work = "Yes, I have the right to work in the UK"\n'
        '[browser]\nheadless = true\nchannel = "msedge"\ndefault_timeout_ms = 8000\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir.mkdir(parents=True, exist_ok=True)
    s.cv_dir.mkdir(parents=True, exist_ok=True)
    s.db_path = s.data_dir / "findings.db"
    return s


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    return json.loads(raw) if isinstance(raw, str) else raw


async def _seed_cvs(s) -> None:
    async with db.connect(s.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_geo", "filename": "Test_CV_Engineering_Geology.docx",
            "path": str(s.cv_dir / "Test_CV_Engineering_Geology.docx"),
            "full_text": GEO_CV, "doc_type": "cv", "purpose": "engineering_geology",
            "sha256": hashlib.sha256(GEO_CV.encode()).hexdigest(),
        })
        await db.upsert_cv(conn, {
            "id": "cv_data", "filename": "Test_CV_Data_Engineering.docx",
            "path": str(s.cv_dir / "Test_CV_Data_Engineering.docx"),
            "full_text": DATA_CV, "doc_type": "cv", "purpose": "data_engineering",
            "sha256": hashlib.sha256(DATA_CV.encode()).hexdigest(),
        })
        await conn.commit()


class _StubBrowser:
    def __init__(self, payload: dict[str, Any] | None = None) -> None:
        self.payload = payload or {}

    async def extract_cards(self, **kwargs):
        return dict(self.payload)

    async def evaluate(self, js: str):  # pragma: no cover - only if called
        return {"result": None, "page_url": ""}


def _browser_card(
    title: str, company: str, *, source: str, source_job_id: str, href: str,
    location: str = "Blackpool", snippet: str = "Job description snippet",
) -> dict[str, Any]:
    return {
        "title": title, "company": company, "location": location,
        "href": href, "source": source, "source_job_id": source_job_id,
        "snippet": snippet, "salary": None, "work_mode": None,
    }


async def _insert_legacy_job_and_app(conn, card: JobCard, *, status: str = "submitted") -> str:
    decs, rmap, _ = dedup.resolution_map_detailed([card], [])
    hm = await db.upsert_jobs(conn, [card], rmap, decisions=decs)
    jid = hm[decs[0]["card_hash"]][0]
    await db.create_application(conn, jid, "cv_data", "draft")
    app = await db.application_for_job(conn, jid)
    await db.update_application(
        conn, app["id"], status=status,
        evidence={
            "confirmation_text": "Application received", "user_confirmed": True,
            "actual_cv_id": "cv_data",
            "actual_cv_filename": "Test_CV_Data_Engineering.docx",
        },
    )
    return jid


@pytest.mark.asyncio
async def test_stantec_lost_before_import_is_recovered_with_both_search_refs(tmp_path, monkeypatch):
    s = _settings(tmp_path)
    await _seed_cvs(s)
    # Existing application belongs ONLY to the different Environmental Geoscientist
    # requisition 108438429; it must never transfer to the Data Scientist 108438427.
    async with db.connect(s.db_path) as conn:
        geoscientist_card = JobCard(
            source="totaljobs", source_job_id="108438429",
            url="https://www.totaljobs.com/job/environmental-geoscientist-energy/stantec-job108438429",
            title="Environmental Geoscientist Energy", company="Stantec",
            location_text="North West", description="Full geoscientist description",
        )
        gs_job = await _insert_legacy_job_and_app(conn, geoscientist_card)
        await conn.commit()

    stantec_bridge = _browser_card(
        "Environmental Data Scientist Energy", "Stantec",
        source="totaljobs", source_job_id="108438427",
        href="https://www.totaljobs.com/job/environmental-data-scientist-energy/stantec-job108438427",
        location="North West",
        snippet="Environmental data science and geoscience role across two adjacent tracks.",
    )
    other_geo = _browser_card(
        "Graduate Engineering Geologist", "Other Ground Ltd",
        source="totaljobs", source_job_id="9000001",
        href="https://www.totaljobs.com/job/graduate-engineering-geologist/other-ground-job9000001",
    )
    page = {
        "ok": True, "url": "https://www.totaljobs.com/jobs/data-engineer/in-blackpool",
        "offset": 0, "limit": 25, "cards": [stantec_bridge, other_geo],
        "pagination": {"found": False},
    }
    monkeypatch.setattr(browser_mod, "get_session", lambda settings: _StubBrowser(page))
    mcp, _ = create_server(s)

    # Both search directions actually read the page and captured the card.
    geo_page = _payload(await mcp.call_tool("browser_extract_cards", {
        "search_id": "geo_stantec_2026",
    }))
    data_page = _payload(await mcp.call_tool("browser_extract_cards", {
        "search_id": "data_stantec_2026",
    }))
    assert geo_page["page_capture_id"] and data_page["page_capture_id"]

    # Import input is deliberately missing the Stantec card in both directions.
    submitted_geo = _payload(await mcp.call_tool("submit_job_observations", {
        "search_id": "geo_stantec_2026", "cv_id": "cv_geo",
        "role_domain": "engineering_geology", "query": "Engineering Geologist",
        "observations": [{
            "source": "totaljobs", "source_job_id": "7000001",
            "url": "https://www.totaljobs.com/job/site-geologist/other-job7000001",
            "title": "Site Geologist", "company": "Other Ground Ltd",
            "location_text": "Blackpool", "description": "Ground investigation role.",
        }],
    }))
    submitted_data = _payload(await mcp.call_tool("submit_job_observations", {
        "search_id": "data_stantec_2026", "cv_id": "cv_data",
        "role_domain": "data_engineering", "query": "Data Engineer",
        "observations": [{
            "source": "totaljobs", "source_job_id": "7000002",
            "url": "https://www.totaljobs.com/job/data-analyst/other-job7000002",
            "title": "Data Analyst", "company": "Other Data Ltd",
            "location_text": "Blackpool", "description": "Data analytics role.",
        }],
    }))
    assert submitted_geo["finding_reconciliation"]["recovered"] >= 1
    assert submitted_data["finding_reconciliation"]["recovered"] >= 1

    stantec_ids_geo = set(submitted_geo["finding_reconciliation"]["recovered_job_ids"])
    stantec_ids_data = set(submitted_data["finding_reconciliation"]["recovered_job_ids"])
    overlap = stantec_ids_geo & stantec_ids_data
    assert overlap, (stantec_ids_geo, stantec_ids_data)

    # Locate the recovered Stantec job and verify both search links + its own history.
    async with db.connect(s.db_path) as conn:
        cur = await conn.execute(
            "SELECT id FROM jobs WHERE source_job_id='108438427' AND company='Stantec'"
        )
        rows = await cur.fetchall()
        assert len(rows) == 1
        sid_job = str(rows[0]["id"])
        assert sid_job in overlap
        assert set(await db.get_job_search_ids(conn, sid_job)) == {
            "geo_stantec_2026", "data_stantec_2026",
        }
        assert sid_job != gs_job
        cur = await conn.execute("SELECT job_id FROM applications WHERE status='submitted'")
        app_jobs = {str(r["job_id"]) for r in await cur.fetchall()}
        assert gs_job in app_jobs and sid_job not in app_jobs
        # Snapshot records outcomes for both searches and preserves the raw link.
        snaps = await findings.list_search_snapshots(conn, "data_stantec_2026")
        raw_entry = next(
            e for sn in snaps for e in (sn["payload"].get("cards") or [])
            if e.get("source_job_id") == "108438427"
        )
        assert raw_entry["outcome"] == "stored"
        assert raw_entry["outcomes"]["data_stantec_2026"]["job_id"] == sid_job
        assert raw_entry["outcomes"]["geo_stantec_2026"]["job_id"] == sid_job
        assert raw_entry["links"][0]["url"].endswith("stantec-job108438427")

    described = _payload(await mcp.call_tool("get_job", {
        "job_ids": [sid_job], "include_description": True,
    }))
    assert "environmental-data-scientist-energy" in (described.get("url") or "")
    assert set(described.get("search_ids") or []) == {
        "geo_stantec_2026", "data_stantec_2026",
    }
    hist_bridge = _payload(await mcp.call_tool("check_applied", {"job_ids": [sid_job]}))
    hist_other = _payload(await mcp.call_tool("check_applied", {"job_ids": [gs_job]}))
    assert hist_bridge["results"][0]["prior_application"] is False
    assert hist_other["results"][0]["prior_application"] is True


@pytest.mark.asyncio
async def test_metal_solutions_truncated_import_and_unknown_id_recovery(tmp_path):
    s = _settings(tmp_path)
    await _seed_cvs(s)
    mcp, _ = create_server(s)

    metal = {
        "source": "indeed", "source_job_id": "ee3effe5363ce445",
        "url": "https://uk.indeed.com/viewjob?jk=ee3effe5363ce445",
        "title": "AI, Data & Automation Developer",
        "company": "Metal Solutions Limited", "location_text": "Bolton BL1 4QG",
        "description": "AI, Data & Automation Developer, Metal Solutions Limited, Bolton BL1 4QG. Easily apply.",
    }
    observations = [metal] + [
        {
            "source": "indeed", "source_job_id": f"batch-{i}",
            "url": f"https://uk.indeed.com/viewjob?jk=batch{i:04d}",
            "title": f"Data Engineer {i}", "company": f"Batch Company {i} Ltd",
            "location_text": "Blackpool", "description": "Python SQL data pipeline role.",
        }
        for i in range(1, 25)
    ]
    # Force response paging: every valid card must map index/external/internal job_id/status.
    collected: dict[int, dict[str, Any]] = {}
    offset = 0
    for _ in range(20):
        page = _payload(await mcp.call_tool("submit_job_observations", {
            "search_id": "metal_2026", "cv_id": "cv_data", "role_domain": "data_engineering",
            "query": "Data Engineer", "observations": observations,
            "compact": True, "limit": 5, "offset": offset,
        }))
        for it in page["items"]:
            assert "external_id" in it and "job_id" in it and "status" in it
            collected[it["index"]] = it
        if not page["has_more"]:
            break
        offset = page["next_offset"]
    assert set(collected) == set(range(25))
    metal_item = collected[0]
    assert metal_item["external_id"] == "ee3effe5363ce445"
    internal_id = metal_item["job_id"]
    assert internal_id and metal_item["status"] == "new"

    # Simulate a lost/incorrect internal ID with the saved external ID still known.
    pre = _payload(await mcp.call_tool("check_applied", {
        "job_id": "job_lost_metal", "source_job_id": "ee3effe5363ce445", "source": "indeed",
    }))
    assert pre["job_id"] == internal_id
    assert pre.get("requested_job_id") == "job_lost_metal"
    assert pre.get("job_id_recovered") is True
    assert pre["history_kind"] in ("none", "possible")

    # Partial errors must show explicitly how many records were not checked.
    partial = _payload(await mcp.call_tool("check_applied", {
        "job_ids": [internal_id, "job_missing_unresolved"],
    }))
    assert partial["errors"] == partial["unresolved_count"] == 1
    assert partial["unchecked"] == 1
    assert partial["all_checked"] is False
    unresolved = next(r for r in partial["results"] if r.get("requested_job_id") == "job_missing_unresolved")
    assert unresolved["status"] == "unresolved" and unresolved["unresolved"] is True

    # Recovery through the public lookup by external ID and canonical URL.
    by_ext = _payload(await mcp.call_tool("get_job", {
        "job_ids": ["ee3effe5363ce445"], "include_description": True,
    }))
    assert by_ext["id"] == internal_id and by_ext["job_id"] == internal_id
    by_url = _payload(await mcp.call_tool("get_job", {
        "job_ids": ["https://uk.indeed.com/viewjob?jk=ee3effe5363ce445&utm_source=x"],
    }))
    assert by_url["id"] == internal_id

    # Full description supplied later; evaluate_jobs recovers the referenced ID
    # and returns a decision under the server's internal ID.
    full_desc = (
        "AI, Data & Automation Developer at Metal Solutions Limited, Bolton BL1 4QG. "
        "You will build Python and SQL automation, data pipelines, Power BI dashboards "
        "and REST API integrations. Requirements: Python, SQL, data analysis, "
        "automation, strong communication and willingness to learn new tools. "
        "This is a full-time permanent role with training and mentoring. "
        "Salary is competitive; apply with CV. The role sits in a supportive team "
        "delivering automation projects for manufacturing customers across the UK."
    )
    async with db.connect(s.db_path) as conn:
        await conn.execute("UPDATE jobs SET description=? WHERE id=?", (full_desc, internal_id))
        await conn.commit()
    evaluated = _payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": "metal_2026", "job_ids": ["ee3effe5363ce445"], "compact": False,
    }))
    assert evaluated["evaluated"] == 1
    assert evaluated["job_id_resolution"]["recovered_count"] == 1
    cards_flat = [
        card for group_cards in (evaluated.get("groups") or {}).values()
        for card in (group_cards or [])
    ]
    assert cards_flat
    card = cards_flat[0]
    assert card["job_id"] == internal_id
    assert card.get("match") is not None


@pytest.mark.asyncio
async def test_crowder_split_function_keeps_developer_application_and_blocks_resubmit(tmp_path):
    s = _settings(tmp_path)
    await _seed_cvs(s)
    mcp, _ = create_server(s)
    engineer_url = "https://www.adzuna.co.uk/jobs/details/6001262191?utm_medium=api&utm_source=41d7a581"
    existing_card = JobCard(
        source="adzuna", source_job_id="6001262191", url=engineer_url,
        title="Software Engineer", company="Crowder Consulting",
        location_text="Lairdside Technology Park, Birkenhead",
        description="Software Engineer role building backend software and APIs.",
        salary_min=28000, salary_raw="£28,000 per year",
    )
    tester_url = "https://uk.indeed.com/viewjob?jk=e49d781cb79aa581"
    engineer_indeed_url = "https://uk.indeed.com/viewjob?jk=d6955ce195c636f9"
    async with db.connect(s.db_path) as conn:
        dev_job = await _insert_legacy_job_and_app(conn, existing_card)
        row = await db.get_job(conn, dev_job)
        ch = row["content_hash"]
        # Reproduce the corrupted legacy state: both Indeed links stored under developer row.
        for url, sid in ((tester_url, "e49d781cb79aa581"), (engineer_indeed_url, "d6955ce195c636f9")):
            await conn.execute(
                """INSERT OR REPLACE INTO job_source_urls
                   (content_hash, source, source_url_key, source_url, source_job_id,
                    discovered_via, first_seen, last_seen)
                   VALUES (?,?,?,?,?,?,datetime('now'),datetime('now'))""",
                (ch, "indeed", dedup._url_key(url), url, sid, "legacy_corruption"),
            )
        await conn.commit()
        before_app = dict(await db.application_for_job(conn, dev_job))

    out = _payload(await mcp.call_tool("submit_job_observations", {
        "search_id": "crowder_2026", "cv_id": "cv_data", "role_domain": "data_engineering",
        "query": "Software Engineer", "compact": False,
        "observations": [
            {
                "source": "indeed", "source_job_id": "e49d781cb79aa581",
                "url": tester_url, "title": "Software Test Engineer",
                "company": "Crowder Consulting",
                "location_text": "Lairdside Technology Park, Birkenhead",
                "description": "Software test engineer role writing automated test plans and QA checks.",
            },
            {
                "source": "indeed", "source_job_id": "d6955ce195c636f9",
                "url": engineer_indeed_url, "title": "Software Engineer",
                "company": "Crowder Consulting",
                "location_text": "Lairdside Technology Park, Birkenhead",
                "description": "Software engineer role building backend software and APIs.",
            },
        ],
    }))
    tester = out["items"][0]
    engineer = out["items"][1]
    assert tester["job_id"] != engineer["job_id"]
    assert tester["match_type"] != "fuzzy_confirmed"
    assert tester["conflict_reason"] in ("same_url_different_function", "distinct_function")
    assert engineer["job_id"] == dev_job

    # A genuine same-role cross-board posting is still merged and protected.
    real_duplicate = _payload(await mcp.call_tool("submit_job_observations", {
        "search_id": "crowder_2026", "cv_id": "cv_data", "role_domain": "data_engineering",
        "query": "Software Engineer", "compact": False,
        "observations": [{
            "source": "reed", "source_job_id": "57799123",
            "url": "https://www.reed.co.uk/jobs/software-engineer/57799123",
            "title": "Software Engineer", "company": "Crowder Consulting",
            "location_text": "Birkenhead", "description": "Software engineer building APIs.",
        }],
    }))
    assert real_duplicate["items"][0]["job_id"] == dev_job
    assert real_duplicate["items"][0]["already_applied"] is True

    async with db.connect(s.db_path) as conn:
        after_app = dict(await db.application_for_job(conn, dev_job))
        assert after_app["id"] == before_app["id"]
        assert after_app["status"] == before_app["status"] == "submitted"
        assert after_app["submitted_at"] == before_app["submitted_at"]
        cur = await conn.execute("SELECT COUNT(*) FROM applications")
        assert (await cur.fetchone())[0] == 1
    tester_hist = _payload(await mcp.call_tool("check_applied", {"job_ids": [tester["job_id"]]}))
    dev_hist = _payload(await mcp.call_tool("check_applied", {"job_ids": [dev_job]}))
    assert tester_hist["results"][0]["prior_application"] is False
    assert dev_hist["results"][0]["prior_application"] is True


@pytest.mark.asyncio
async def test_other_employer_unknown_ids_and_interrupted_import_replay(tmp_path, monkeypatch):
    s = _settings(tmp_path)
    await _seed_cvs(s)
    page = {
        "ok": True, "url": "https://example.test/jobs?q=engineer", "offset": 0,
        "limit": 25, "total": 2, "returned": 2, "cards": [
            _browser_card(
                "Software Engineer", "Northstar Analytics Ltd", source="indeed",
                source_job_id="nx-eng-unknown-1",
                href="https://uk.indeed.com/viewjob?jk=nxengunknown1",
                snippet="Backend software engineering and APIs.",
            ),
            _browser_card(
                "Software Test Engineer", "Northstar Analytics Ltd", source="indeed",
                source_job_id="nx-qa-unknown-2",
                href="https://uk.indeed.com/viewjob?jk=nxqaunknown2",
                snippet="Automated software testing and QA.",
            ),
        ],
        "pagination": {"found": False},
    }
    monkeypatch.setattr(browser_mod, "get_session", lambda settings: _StubBrowser(page))
    mcp, _ = create_server(s)

    # Page captured before import (unlinked, as when browser_extract_cards had no search_id).
    captured = _payload(await mcp.call_tool("browser_extract_cards", {}))
    assert captured["total"] == 2

    # Interruption simulated: only one card is imported, then the process "restarts".
    first = _payload(await mcp.call_tool("submit_job_observations", {
        "search_id": "northstar_replay", "cv_id": "cv_data", "role_domain": "data_engineering",
        "query": "Software Engineer", "compact": False,
        "observations": [{
            "source": "indeed", "source_job_id": "nx-eng-unknown-1",
            "url": "https://uk.indeed.com/viewjob?jk=nxengunknown1",
            "title": "Software Engineer", "company": "Northstar Analytics Ltd",
            "location_text": "Blackpool", "description": "Backend software engineering and APIs.",
        }],
    }))
    assert first["finding_reconciliation"]["recovered"] >= 1
    mcp2, _ = create_server(s)
    status = _payload(await mcp2.call_tool("evaluate_jobs", {
        "search_id": "northstar_replay", "completion_check": True,
    }))
    async with db.connect(s.db_path) as conn:
        cur = await conn.execute(
            "SELECT id, source_job_id, title FROM jobs WHERE source_job_id IN "
            "('nx-eng-unknown-1','nx-qa-unknown-2') ORDER BY source_job_id"
        )
        rows = [dict(r) for r in await cur.fetchall()]
        assert len(rows) == 2
        ids = {r["source_job_id"]: r["id"] for r in rows}
        assert ids["nx-eng-unknown-1"] != ids["nx-qa-unknown-2"]
        # Replay the same import after restart: IDs, links and row counts are stable.
        search_jobs_before = await db.get_search_result_ids(conn, "northstar_replay")
        snap_count_before = (await (await conn.execute(
            "SELECT COUNT(*) FROM response_snapshots WHERE kind=?", (findings.SNAPSHOT_KIND,)
        )).fetchone())[0]
    repeated = _payload(await mcp2.call_tool("submit_job_observations", {
        "search_id": "northstar_replay", "cv_id": "cv_data", "role_domain": "data_engineering",
        "query": "Software Engineer", "compact": False,
        "observations": [{
            "source": "indeed", "source_job_id": "nx-eng-unknown-1",
            "url": "https://uk.indeed.com/viewjob?jk=nxengunknown1",
            "title": "Software Engineer", "company": "Northstar Analytics Ltd",
            "location_text": "Blackpool", "description": "Backend software engineering and APIs.",
        }],
    }))
    assert repeated["items"][0]["job_id"] == ids["nx-eng-unknown-1"]
    async with db.connect(s.db_path) as conn:
        search_jobs_after = await db.get_search_result_ids(conn, "northstar_replay")
        snap_count_after = (await (await conn.execute(
            "SELECT COUNT(*) FROM response_snapshots WHERE kind=?", (findings.SNAPSHOT_KIND,)
        )).fetchone())[0]
        job_count = (await (await conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE source_job_id IN ('nx-eng-unknown-1','nx-qa-unknown-2')"
        )).fetchone())[0]
    assert sorted(search_jobs_after) == sorted(search_jobs_before)
    assert snap_count_after == snap_count_before
    assert job_count == 2
    assert status["research_completion"]["raw_cards_total"] == 2
    assert status["research_completion"]["all_findings_accounted"] is True


@pytest.mark.asyncio
async def test_completion_coverage_7_of_237_and_insufficient_evidence_with_matrix(tmp_path):
    s = _settings(tmp_path)
    s.db_path = s.data_dir / "coverage.db"
    s.db_path.parent.mkdir(parents=True, exist_ok=True)
    await _seed_cvs(s)
    cv_doc = "Test_CV_Engineering_Geology.docx"
    profile = ev_mod.build_competence_profile(
        s.applicant, {"id": "cv_geo", "filename": cv_doc}, GEO_CV,
        profile_id=s.profile_id,
    )
    cv_sha, pv = profile["cv_sha256"], str(profile["profile_version"])
    search_id = "coverage_237"
    async with db.connect(s.db_path) as conn:
        params = SearchParams(query="Engineering Geologist", cv_id="cv_geo",
                              role_domain="engineering_geology")
        await db.create_search(conn, search_id, params, {
            "cv_pinning": {"cv_id": "cv_geo", "role_domain": "engineering_geology"},
            "providers": {}, "coverage": [],
        })
        descriptions = []
        for i in range(237):
            jid = f"job_cov_{i:03d}"
            desc = f"Full job description for role {i:03d}: ground investigation and reporting. " * 4
            if i == 200:
                title = "Environmental Data Scientist Energy"
            elif i == 201:
                title = "Subsurface Data Engineer"
            else:
                title = f"Unrelated Records Role {i:03d}"
            await conn.execute(
                """INSERT INTO jobs
                   (id, content_hash, first_seen, last_seen, source, title, company,
                    location_text, description, url)
                   VALUES (?,?,datetime('now'),datetime('now'),'totaljobs',?,?,?,?,?)""",
                (jid, f"hashcov{i:03d}", title, "Coverage Employer", "Blackpool", desc,
                 f"https://example.test/jobs/{i:03d}"),
            )
            await conn.execute(
                "INSERT INTO search_results (search_id, job_id, score, rank, is_new, novelty) "
                "VALUES (?,?,?,?,1,'new')",
                (search_id, jid, 90.0 - i * 0.1, i + 1),
            )
            descriptions.append((jid, desc))
        # Exactly seven jobs have current Evidence Matrix evaluations.
        focus_ids = [f"job_cov_{i:03d}" for i in range(7)]
        for jid, desc in descriptions[:7]:
            clean = clean_description(desc)
            dsha = ev_mod._sha(ev_mod.norm_text(clean))
            payload = {
                "scoring": {"match_status": "verified_match"},
                "rows": [{"requirement": "Ground investigation", "status": "VERIFIED_MATCH"}],
            }
            await conn.execute(
                """INSERT INTO match_evaluations
                   (evaluation_key, job_id, desc_sha256, cv_sha256, profile_version,
                    engine_version, semantic_hash, payload, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,datetime('now'),datetime('now'))""",
                (f"eval_cov_{jid}", jid, dsha, cv_sha, pv, ev_mod.ENGINE_VERSION,
                 ev_mod._sha("semantic"), json.dumps(payload)),
            )
        await conn.commit()
    mcp, _ = create_server(s)
    done = _payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": search_id, "job_ids": focus_ids, "completion_check": True,
    }))
    rc = done["research_completion"]
    assert done["ok"] is True and rc["status"] == "complete"
    assert rc["scope"] == "focus_job_ids"
    assert rc["evaluated_current"] == 7 and rc["scope_jobs"] == 7
    assert rc["search_stored_jobs"] == 237
    assert rc["search_evaluated_current"] == 7
    assert rc["unreviewed_stored_total"] == 230
    assert rc["raw_capture_available"] is False
    assert rc["all_findings_accounted"] is False
    assert rc["coverage_status"] == "unknown_no_raw_capture"
    assert rc["zero_loss_proven"] is False
    assert rc["promising_boundary_unverified_count"] >= 2
    assert any(
        x.get("job_id") in ("job_cov_200", "job_cov_201")
        for x in rc["promising_boundary_unverified"]
    )

    # NuEPOS-style case: insufficient_evidence with a NON-EMPTY matrix must still
    # be counted as insufficient evidence, not masked by the rows array.
    async with db.connect(s.db_path) as conn:
        jid = "job_cov_007"
        desc = descriptions[7][1]
        dsha = ev_mod._sha(ev_mod.norm_text(clean_description(desc)))
        payload = {
            "scoring": {
                "match_status": "insufficient_evidence",
                "insufficient_reasons": ["short description / missing requirements"],
            },
            "rows": [{"requirement": "placeholder", "status": "UNKNOWN"}],
        }
        await conn.execute(
            """INSERT INTO match_evaluations
               (evaluation_key, job_id, desc_sha256, cv_sha256, profile_version,
                engine_version, semantic_hash, payload, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,datetime('now'),datetime('now'))""",
            ("eval_cov_insufficient", jid, dsha, cv_sha, pv, ev_mod.ENGINE_VERSION,
             ev_mod._sha("semantic2"), json.dumps(payload)),
        )
        await conn.commit()
    nuel = _payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": search_id, "job_ids": ["job_cov_007"], "completion_check": True,
    }))
    nrc = nuel["research_completion"]
    assert nrc["status"] == "complete"
    assert nrc["insufficient_evidence_total"] == 1
    assert nrc["insufficient_evidence_job_ids"] == ["job_cov_007"]
