"""v0.5.13 regression: explicit field duties (soil/rock logging, in-situ
testing, GI supervision) + daily expenses must activate field pay/expense gates."""
from __future__ import annotations

import json
from pathlib import Path

from work_researcher import persistence as db
from work_researcher.config import load_settings
from work_researcher.domain import SearchParams
from work_researcher.server import create_server

CV_TEXT = (
    "Test Candidate\nBSc in Geology - Test University (2016)\n"
    "PROFILE\nGround investigation, geotechnical engineering, logging, sampling and reporting. "
    "Full UK driving licence. Unrestricted right to work in the UK.\n"
    "EXPERIENCE | Geologist / Site Lead | Test Geotechnical Ltd\n"
    "6 years ground investigation, geotechnical site investigation, soil and rock logging, "
    "in-situ testing, borehole logging, sampling, supervision and factual reporting.\n"
)
JDS = {
    "job_field_ok": (
        "Engineering Geologist. Join our dynamic ground investigation team. As an Engineering "
        "Geologist, you'll be responsible for logging soil and rock, performing in-situ testing and "
        "sampling, and assisting with the planning and supervision of ground investigation projects. "
        "Preferred: degree-level qualification in a geotechnical discipline; full UK driving licence. "
        "Benefits: Excellent salary £37,000 per year; company car with fuel card; daily expenses; "
        "£5,000 project allowance; pension; training. Apply now."
    ),
    "job_field_low": (
        "Graduate Engineering Geologist. As a Graduate Engineering Geologist you will undertake "
        "logging soil and rock, performing in-situ testing and sampling, and assisting with field "
        "ground investigation projects. Bachelors degree in Earth Sciences or Civil Engineering. "
        "Salary: £26,600 per year. Full UK driving licence. Apply now."
    ),
    "job_office_data": (
        "Environmental Data Scientist. We are seeking an Environmental Data Scientist to join a team "
        "working across contaminated land, hydrogeology, ground investigation and environmental "
        "monitoring programmes. You will manage electronic data deliverables, support data import, "
        "undertake QA/QC checks, SQL and Python workflows and dashboards. Degree in Geology or "
        "related discipline. Competitive salary. Hybrid working options. Apply now."
    ),
}


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[general]\ndata_dir = "{(tmp_path / "data").as_posix()}"\n'
        f'cv_dir = "{(tmp_path / "cvs").as_posix()}"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n'
        'home_postcode = "FY2 9JF"\nmax_commute_miles = 50\nright_to_work = "Yes, I have the right to work in the UK"\n'
        '[evaluation]\nexcellent_match = 95\nstrong_match = 90\nstrategic_min_match = 80\n'
        'strategic_min_opportunity = 85\nlow_match_threshold = 80\n'
        '[browser]\nheadless = true\nchannel = "msedge"\ndefault_timeout_ms = 8000\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir.mkdir(parents=True, exist_ok=True)
    s.cv_dir.mkdir(parents=True, exist_ok=True)
    s.db_path = s.data_dir / "v0513_field_duties.db"
    return s


async def _seed(tmp_path: Path):
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_geo_test", "filename": "Test_Candidate_CV.docx",
            "path": "cvs/Test_Candidate_CV.docx", "full_text": CV_TEXT,
            "doc_type": "cv", "purpose": "engineering_geology",
        })
        now = "2026-12-25T10:00:00+00:00"
        for jid, desc in JDS.items():
            await conn.execute(
                """INSERT OR REPLACE INTO jobs (id, content_hash, first_seen, last_seen, source,
                       source_job_id, url, apply_url, title, company, location_text, salary_raw,
                       salary_min, salary_max, salary_period, work_from_home, description,
                       posted_at, fetched_at, latitude, longitude, extra)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    jid, jid, now, now, "adzuna", jid,
                    f"https://example.test/jobs/{jid}", f"https://example.test/jobs/{jid}",
                    "Engineering Geologist" if jid != "job_office_data" else "Environmental Data Scientist",
                    "Test Geologist Ltd", "Coventry, West Midlands",
                    "£37,000 per year" if jid == "job_field_ok" else ("£26,600 per year" if jid == "job_field_low" else "Competitive"),
                    None, None, "year", None, desc, now, now, 52.4, -1.5,
                    json.dumps({"vacancy_closed": False, "closed_checked_at": now}),
                ),
            )
        params = SearchParams(query="engineering geologist", cv_id="cv_geo_test",
                              role_domain="engineering_geology")
        pin = {"cv_id": "cv_geo_test", "role_domain": "engineering_geology",
               "filename": "Test_Candidate_CV.docx", "mode": "explicit",
               "pinned_for_search_id": True}
        await db.create_search(conn, "sch_field_duties", params, {"cv_pinning": pin})
        for i, jid in enumerate(JDS):
            await db.add_search_results(conn, "sch_field_duties", [(jid, 50.0 - i, i + 1)])
        await conn.commit()
    return s


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    return json.loads(raw) if isinstance(raw, str) else raw


def _card(payload):
    for grp in ("suitable_now", "needs_clarification", "excluded"):
        for c in payload.get("groups", {}).get(grp, []):
            return c
    return None


CONSTRAINTS = {
    "mandatory": {
        "field_min_salary": 35000, "field_strict_gt": True,
        "field_requires_expenses": True, "home_location": "Blackpool",
        "location_policy": "uk_wide",
    }
}


async def _eval(mcp, jid):
    out = _payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": "sch_field_duties", "job_ids": [jid],
        "constraints": CONSTRAINTS, "compact": False,
    }))
    card = _card(out)
    assert card is not None, out
    return card


async def test_field_duties_activate_salary_and_expenses_gates(tmp_path: Path) -> None:
    s = await _seed(tmp_path)
    mcp, _ = create_server(s)
    ok = await _eval(mcp, "job_field_ok")
    assert ok["work_mode"] == "field"
    gates = {g["gate"]: g for g in ok["gates"]}
    assert gates["field_salary"]["status"] == "verified_match", gates
    assert gates["field_expenses"]["status"] == "verified_match", gates

    low = await _eval(mcp, "job_field_low")
    assert low["work_mode"] == "field"
    low_gates = {g["gate"]: g for g in low["gates"]}
    assert low_gates["field_salary"]["status"] == "verified_fail", low_gates

    office = await _eval(mcp, "job_office_data")
    assert office["work_mode"] != "field"
    assert "field_salary" not in {g["gate"] for g in office["gates"]}
