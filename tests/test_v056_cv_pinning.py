"""v0.5.6 CV/role_domain pinning: deterministic contexts, explicit browser-context
CV selection, inheritance/conflict rejection and separate interdisciplinary CVs."""
from __future__ import annotations

import json
from pathlib import Path

from work_researcher import persistence as db
from work_researcher import server as server_mod
from work_researcher.config import load_settings
from work_researcher.server import create_server

GEO_TEXT = (
    "Test Candidate\nBSc in Geology - Test University (2016)\n"
    "PROFILE\n8 years ground investigation, geotechnical site investigation, borehole "
    "logging, soil sampling and geological reporting. Full UK driving licence. "
    "Unrestricted right to work in the UK. English - working proficiency (B2).\n"
)
DATA_TEXT = (
    "Test Candidate\nMSc Data Engineering - Test University (2024)\n"
    "PROFILE\nPython, SQL, Airflow, dbt, PostgreSQL, Docker, Git. Built ETL data pipelines, "
    "data warehouses and analytics dashboards. Full UK driving licence.\n"
)
DESC = (
    "Geoscience Data Engineer / Digital Drilling Analyst. Build and maintain data pipelines "
    "for drilling and geoscience operations: Python, SQL, ETL, data validation, dashboards "
    "and reporting. Work with geologists, drilling engineers and software teams to integrate "
    "well data, WITSML and geosteering datasets. Requirements: degree in Geosciences, Data "
    "Engineering, Computer Science or related field; Python and SQL experience; data pipeline "
    "or geoscience data experience; strong communication and documentation skills. This is a "
    "permanent role with structured mentoring, training and career progression. The team "
    "delivers reliable projects across the region with documented processes and clear "
    "stakeholders. Posted 2026-12-20."
)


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
    s.db_path = s.data_dir / "v056_pin.db"
    return s


async def _seed_cvs(s) -> None:
    async with db.connect(s.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_geo", "filename": "Test_Candidate_CV_Engineering_Geology.docx",
            "path": "cvs/Test_Candidate_CV_Engineering_Geology.docx", "full_text": GEO_TEXT,
            "doc_type": "cv", "purpose": "engineering_geology",
        })
        await db.upsert_cv(conn, {
            "id": "cv_data", "filename": "Test_Candidate_CV_Data_Engineering.docx",
            "path": "cvs/Test_Candidate_CV_Data_Engineering.docx", "full_text": DATA_TEXT,
            "doc_type": "cv", "purpose": "data_engineering",
        })
        await conn.commit()


async def _seed_job(s, jid: str = "job_interdisc") -> None:
    now = "2026-12-25T10:00:00+00:00"
    async with db.connect(s.db_path) as conn:
        await conn.execute(
            """INSERT OR REPLACE INTO jobs (id, content_hash, first_seen, last_seen, source,
                   source_job_id, url, apply_url, title, company, location_text, salary_raw,
                   salary_min, salary_max, salary_period, work_from_home, description,
                   posted_at, fetched_at, latitude, longitude, extra)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                jid, jid, now, now, "reed", jid,
                f"https://example.test/jobs/{jid}", f"https://example.test/jobs/{jid}",
                "Geoscience Data Engineer", "Test Energy Ltd", "Blackpool", None, None, None,
                "year", None, DESC, now, now, 53.8175, -3.0357,
                json.dumps({"vacancy_closed": False, "closed_checked_at": now}),
            ),
        )
        await conn.commit()


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    return json.loads(raw) if isinstance(raw, str) else raw


def _obs(url: str, title: str = "Geosciences Digital and Data Scientist F/M") -> dict:
    return {
        "source": "jobs.totalenergies.com", "url": url,
        "title": title, "company": "TotalEnergies", "location": "Paramaribo, Suriname",
        "description": DESC,
    }


async def test_new_browser_context_requires_explicit_cv_and_inherits_pin(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    await _seed_cvs(s)
    mcp, _ = create_server(s)
    obs = _obs("https://jobs.totalenergies.com/job/88847")
    refused = _payload(await mcp.call_tool("submit_job_observations", {
        "search_id": "intl_data_20261225", "query": "oilfield geoscience data / drilling software",
        "observations": [obs],
    }))
    assert refused["code"] == "needs_cv_selection"
    assert set(refused["missing_fields"]) == {"cv_id", "role_domain"}
    assert {c["cv_id"] for c in refused["cv_choices"]} == {"cv_geo", "cv_data"}
    async with db.connect(s.db_path) as conn:
        assert (await (await conn.execute(
            "SELECT COUNT(*) FROM searches WHERE id='intl_data_20261225'")).fetchone())[0] == 0
        assert (await (await conn.execute("SELECT COUNT(*) FROM jobs")).fetchone())[0] == 0

    created = _payload(await mcp.call_tool("submit_job_observations", {
        "search_id": "intl_data_20261225", "query": "oilfield geoscience data / drilling software",
        "cv_id": "cv_data", "role_domain": "data_engineering", "observations": [obs],
        "compact": False,
    }))
    assert created["search_id"] == "intl_data_20261225"
    assert created["stored"] == 1
    pin = created["cv_pinning"]
    assert pin["cv_id"] == "cv_data" and pin["role_domain"] == "data_engineering"
    assert pin["mode"] == "explicit" and pin["pinned_for_search_id"] is True
    jid = created["items"][0]["job_id"]
    async with db.connect(s.db_path) as conn:
        row = await (await conn.execute(
            "SELECT params, stats FROM searches WHERE id='intl_data_20261225'")).fetchone()
        params = json.loads(row["params"])
        stats = json.loads(row["stats"])
        assert params["cv_id"] == "cv_data" and params["role_domain"] == "data_engineering"
        assert stats["cv_pinning"]["cv_id"] == "cv_data"
        assert stats["cv_pinning"]["cv_sha256"]

    ev = _payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": "intl_data_20261225", "job_ids": [jid], "compact": False,
    }))
    assert ev["cv"]["cv_id"] == "cv_data" and ev["cv"]["role_domain"] == "data_engineering"
    assert ev.get("research_completion", {}).get("status") == "complete"

    # Conflicting explicit CV/domain on the existing context is refused, nothing stored.
    before = None
    async with db.connect(s.db_path) as conn:
        before = await (await conn.execute("SELECT COUNT(*) FROM jobs")).fetchone()
    bad_cv = _payload(await mcp.call_tool("submit_job_observations", {
        "search_id": "intl_data_20261225", "cv_id": "cv_geo",
        "observations": [_obs("https://jobs.totalenergies.com/job/88848")],
    }))
    assert bad_cv["code"] == "cv_pin_conflict"
    assert bad_cv["pinned_cv_id"] == "cv_data"
    bad_dom = _payload(await mcp.call_tool("submit_job_observations", {
        "search_id": "intl_data_20261225", "role_domain": "engineering_geology",
        "observations": [_obs("https://jobs.totalenergies.com/job/88849")],
    }))
    assert bad_dom["code"] == "domain_pin_conflict"
    assert bad_dom["pinned_role_domain"] == "data_engineering"
    async with db.connect(s.db_path) as conn:
        assert await (await conn.execute("SELECT COUNT(*) FROM jobs")).fetchone() == before

    # Existing context inherits the pinned Data CV when no explicit args are given.
    inherited = _payload(await mcp.call_tool("submit_job_observations", {
        "search_id": "intl_data_20261225",
        "observations": [_obs("https://jobs.totalenergies.com/job/88850")],
        "compact": False,
    }))
    assert inherited["cv_pinning"]["cv_id"] == "cv_data"
    assert inherited["cv_pinning"]["role_domain"] == "data_engineering"
    assert inherited["stored"] == 1


async def test_new_search_custom_id_is_deterministic_and_ambiguous_requires_selection(
    tmp_path: Path, monkeypatch,
) -> None:
    s = _settings(tmp_path)
    await _seed_cvs(s)

    async def fake_run_search(_settings, params, prior_reports=None):
        return {}, []

    monkeypatch.setattr(server_mod, "run_search", fake_run_search)
    mcp, _ = create_server(s)
    ambiguous = _payload(await mcp.call_tool("search_jobs", {
        "query": "oilfield geoscience data / drilling software / geoscience software engineer",
        "search_id": "ambig_new_2026",
    }))
    assert ambiguous["code"] == "needs_cv_selection"
    assert set(ambiguous["inferred_tracks"]) == {"data_engineering", "engineering_geology"}
    async with db.connect(s.db_path) as conn:
        assert (await (await conn.execute(
            "SELECT COUNT(*) FROM searches WHERE id='ambig_new_2026'")).fetchone())[0] == 0

    first = _payload(await mcp.call_tool("search_jobs", {
        "query": "well data engineer OR WITSML OR geosteering",
        "search_id": "data_ctx_2026", "cv_id": "cv_data",
        "role_domain": "data_engineering",
    }))
    assert first["search_id"] == "data_ctx_2026"
    assert first["cv_pinning"]["cv_id"] == "cv_data"
    assert first["cv_pinning"]["role_domain"] == "data_engineering"
    async with db.connect(s.db_path) as conn:
        row = await (await conn.execute(
            "SELECT params FROM searches WHERE id='data_ctx_2026'")).fetchone()
        assert row is not None
        assert json.loads(row["params"])["cv_id"] == "cv_data"

    synonym = _payload(await mcp.call_tool("search_jobs", {
        "search_id": "data_ctx_2026", "query": "geoscience data geology",
    }))
    assert synonym["cv_pinning"]["cv_id"] == "cv_data"
    assert synonym["cv_pinning"]["role_domain"] == "data_engineering"
    conflict = _payload(await mcp.call_tool("search_jobs", {
        "search_id": "data_ctx_2026", "query": "geology", "cv_id": "cv_geo",
    }))
    assert conflict["code"] == "cv_pin_conflict"
    conflict2 = _payload(await mcp.call_tool("search_jobs", {
        "search_id": "data_ctx_2026", "query": "geology", "role_domain": "engineering_geology",
    }))
    assert conflict2["code"] == "domain_pin_conflict"


async def test_start_application_inherits_context_cv_and_requires_choice_for_dual_contexts(
    tmp_path: Path,
) -> None:
    s = _settings(tmp_path)
    await _seed_cvs(s)
    async with db.connect(s.db_path) as conn:
        now = "2026-12-25T10:00:00+00:00"
        for jid in ("job_ctx_single", "job_ctx_dual"):
            await conn.execute(
                """INSERT OR REPLACE INTO jobs (id, content_hash, first_seen, last_seen, source,
                       source_job_id, url, apply_url, title, company, location_text, salary_raw,
                       salary_min, salary_max, salary_period, work_from_home, description,
                       posted_at, fetched_at, latitude, longitude, extra)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (jid, jid, now, now, "reed", jid, f"https://example.test/jobs/{jid}",
                 f"https://example.test/jobs/{jid}", "Data Engineer", "Test Data Ltd",
                 "Blackpool", None, None, None, "year", None, DESC, now, now,
                 53.8175, -3.0357, json.dumps({"vacancy_closed": False, "closed_checked_at": now})),
            )
        await conn.commit()
    mcp, _ = create_server(s)
    obs = lambda jid: {  # noqa: E731
        "source": "example.test", "url": f"https://example.test/jobs/{jid}",
        "title": "Data Engineer", "company": "Test Data Ltd", "location": "Blackpool, UK",
        "description": DESC, "source_job_id": jid,
    }
    single = _payload(await mcp.call_tool("submit_job_observations", {
        "search_id": "ctx_data_single", "cv_id": "cv_data", "role_domain": "data_engineering",
        "query": "data engineer", "observations": [obs("job_ctx_single")],
    }))
    assert single["stored"] == 1
    plan = _payload(await mcp.call_tool("start_application", {
        "job_id": "job_ctx_single", "user_confirmed": True,
    }))
    assert plan.get("ok") is True, plan
    async with db.connect(s.db_path) as conn:
        app = await db.application_for_job(conn, "job_ctx_single")
        assert app and app.get("cv_id") == "cv_data"

    # Same job attached to both a geology-pinned and a data-pinned context:
    # application preparation must ask for an explicit CV, never silently choose.
    await mcp.call_tool("submit_job_observations", {
        "search_id": "ctx_data_dual", "cv_id": "cv_data", "role_domain": "data_engineering",
        "query": "data engineer", "observations": [obs("job_ctx_dual")],
    })
    await mcp.call_tool("submit_job_observations", {
        "search_id": "ctx_geo_dual", "cv_id": "cv_geo", "role_domain": "engineering_geology",
        "query": "geoscience data engineer", "observations": [obs("job_ctx_dual")],
    })
    blocked = _payload(await mcp.call_tool("start_application", {
        "job_id": "job_ctx_dual", "user_confirmed": True,
    }))
    assert blocked.get("code") == "needs_cv_selection"
    assert {c["cv_id"] for c in blocked.get("cv_choices") or []} == {"cv_data", "cv_geo"}
    async with db.connect(s.db_path) as conn:
        assert await db.application_for_job(conn, "job_ctx_dual") is None


async def test_interdisciplinary_job_can_be_evaluated_separately_with_both_cvs(
    tmp_path: Path,
) -> None:
    s = _settings(tmp_path)
    await _seed_cvs(s)
    await _seed_job(s)
    mcp, _ = create_server(s)
    geo = _payload(await mcp.call_tool("evaluate_jobs", {
        "job_ids": ["job_interdisc"], "cv_id": "cv_geo", "compact": False,
    }))
    data = _payload(await mcp.call_tool("evaluate_jobs", {
        "job_ids": ["job_interdisc"], "cv_id": "cv_data", "compact": False,
    }))
    assert geo["cv"]["cv_id"] == "cv_geo"
    assert data["cv"]["cv_id"] == "cv_data"
    async with db.connect(s.db_path) as conn:
        rows = await (await conn.execute(
            "SELECT cv_sha256, payload FROM match_evaluations WHERE job_id='job_interdisc'"
        )).fetchall()
        assert len({r["cv_sha256"] for r in rows}) == 2
        assert (await (await conn.execute("SELECT COUNT(*) FROM jobs")).fetchone())[0] == 1
        assert (await (await conn.execute("SELECT COUNT(*) FROM applications")).fetchone())[0] == 0
