"""v0.5.13 regression: completion_check must hash the same merged owner-profile
applicant as evaluate_jobs (otherwise every evaluated shortlist item is stale)."""
from __future__ import annotations

import json
from pathlib import Path

from work_researcher import applicant_profile as profile_mod
from work_researcher import persistence as db
from work_researcher.config import load_settings
from work_researcher.domain import SearchParams
from work_researcher.server import create_server

CV_TEXT = (
    "Test Candidate\nBSc in Geology - Test University (2016)\n"
    "PROFILE\nPython, SQL, Excel, Git. Full UK driving licence. "
    "Unrestricted right to work in the UK.\n"
    "EXPERIENCE | Graduate Data Engineer | Test Data Ltd\n"
    "8 years data engineering, SQL, Python and data validation.\n"
)
JOB_DESC = (
    "Graduate Data Engineer. Join our team to build SQL and Python data pipelines, "
    "validate data and deliver reliable reporting. Requirements: degree or equivalent "
    "experience; SQL and Python; data validation; full UK right to work; good "
    "communication. This is a training and development role with structured mentoring, "
    "career progression and professional support. Salary competitive, permanent contract. "
    "The role sits within a supportive professional team delivering projects across the "
    "region with clear processes, documented records and reliable delivery for clients "
    "and stakeholders. Requirements: relevant technical background, safe working practices "
    "and accurate reporting. Posted 2026-12-20."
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
    s.db_path = s.data_dir / "v0513_completion_profile.db"
    return s


async def _seed(tmp_path: Path):
    s = _settings(tmp_path)
    # Confirm one standing preference in the owner-maintained profile; evaluate_jobs
    # merges it over config, so completion_check must merge the same values.
    profile_mod.update_profile(
        s,
        {"standing_preferences": {"available_night_shifts": False}},
        source="test-suite",
    )
    async with db.connect(s.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_data_test", "filename": "Test_Candidate_CV.docx",
            "path": "cvs/Test_Candidate_CV.docx", "full_text": CV_TEXT,
            "doc_type": "cv", "purpose": "data_engineering",
        })
        now = "2026-12-25T10:00:00+00:00"
        await conn.execute(
            """INSERT OR REPLACE INTO jobs (id, content_hash, first_seen, last_seen, source,
                   source_job_id, url, apply_url, title, company, location_text, salary_raw,
                   salary_min, salary_max, salary_period, work_from_home, description,
                   posted_at, fetched_at, latitude, longitude, extra)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "job_completion_profile", "job_completion_profile", now, now, "reed", "cp1",
                "https://example.test/jobs/cp1", "https://example.test/jobs/cp1",
                "Graduate Data Engineer", "Test Data Ltd", "Blackpool", None, None, None,
                "year", None, JOB_DESC, now, now, 53.8175, -3.0357,
                json.dumps({"vacancy_closed": False, "closed_checked_at": now}),
            ),
        )
        params = SearchParams(query="graduate data engineer", cv_id="cv_data_test",
                              role_domain="data_engineering")
        pin = {"cv_id": "cv_data_test", "role_domain": "data_engineering",
               "filename": "Test_Candidate_CV.docx", "mode": "explicit",
               "pinned_for_search_id": True}
        await db.create_search(conn, "sch_completion_profile", params, {"cv_pinning": pin})
        await db.add_search_results(conn, "sch_completion_profile", [("job_completion_profile", 50.0, 1)])
        await conn.commit()
    return s


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    return json.loads(raw) if isinstance(raw, str) else raw


async def test_completion_gate_matches_owner_profile_merge(tmp_path: Path) -> None:
    s = await _seed(tmp_path)
    mcp, _ = create_server(s)
    evaluated = _payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": "sch_completion_profile",
        "job_ids": ["job_completion_profile"],
        "compact": True,
    }))
    assert evaluated["evaluated"] == 1
    done = _payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": "sch_completion_profile",
        "job_ids": ["job_completion_profile"],
        "completion_check": True,
    }))
    assert done["ok"] is True
    assert done["research_completion"]["status"] == "complete"
    assert done["research_completion"]["evaluated_current"] == 1
    assert done["research_completion"]["stale_or_wrong_cv_total"] == 0
