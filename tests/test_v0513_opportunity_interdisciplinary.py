"""v0.5.13 Opportunity Value duties/transition and separate interdisciplinary CV evaluations."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from work_researcher import evaluation, persistence as db
from work_researcher.config import load_settings

FILLER = (
    " You will join a supportive professional team with documented processes, structured mentoring "
    "and reliable delivery for internal customers and external stakeholders across the region."
)


def _opp(title: str, desc: str, *, salary_raw: str | None, salary_min: float | None,
         salary_max: float | None, work_mode: str | None = None) -> dict:
    job = {
        "title": title, "description": desc, "salary_raw": salary_raw,
        "salary_min": salary_min, "salary_max": salary_max, "salary_period": "year",
        "extra": "{}", "location_text": "Preston",
    }
    salary = evaluation._extract_salary(job, desc)
    return evaluation._opportunity_assessment(
        title=title, desc=desc, salary=salary, work_mode=work_mode,
        location_status="ok", is_full=True,
        desc_info={"is_full": True, "complete": True, "truncated": False},
    )


def test_opportunity_uses_duties_and_profession_transition_not_incidental_it_words() -> None:
    procurement_desc = (
        "As an IT Procurement Apprentice, you'll join our Technology team in a Junior Vendor & "
        "Commercial Administrator role. You'll manage technology suppliers, review software licences "
        "and contracts, monitor technology costs and maintain contract records. You'll also analyse "
        "spending, compare supplier information and support commercial decisions. "
        "Entry Requirements: 2 A Levels or equivalent; familiarity with Power BI is desirable. "
        "Training Programme: structured learning and career progression on a Level 4 Procurement "
        "and Supply Chain apprenticeship." + FILLER
    )
    insight_desc = (
        "Your key responsibilities will include: Turning data into insights: analyse commercial and "
        "operational information to identify trends and support business decisions. Prepare engaging "
        "reports and management information packs with KPIs for revenue and service performance. "
        "Maintain accurate data quality in the CRM and reporting systems. "
        "Requirements: good Microsoft Excel; familiarity with Power BI is desirable. "
        "Training and career progression are provided." + FILLER
    )
    strategy_desc = (
        "The successful candidate is responsible for data analysis and improvement of strategies. "
        "So, what will your day-to-day look like? You will work as part of the Analytics team: "
        "Data Analysis and Insight: Use SQL to query databases and turn data into actionable insights. "
        "MI and Reporting: Use SQL and Power BI to build reports and dashboards. "
        "Strategy Changes: analyse current processes and put recommendations forward. "
        "Process Improvements: leverage automation to improve reporting efficiency. "
        "Essential requirements: SQL, Microsoft Excel and data visualisation skills." + FILLER
    )
    # Incidental desirable-tool mentions in requirements must not enter duty evidence.
    assert "power bi" not in evaluation._duty_evidence_text(procurement_desc).lower()
    assert evaluation._opp_direction_rating(
        "IT Procurement Apprentice (Level 4)", procurement_desc
    )[0] <= 40

    procurement = _opp(
        "IT Procurement Apprentice (Level 4)", procurement_desc,
        salary_raw=None, salary_min=None, salary_max=None,
    )
    insight = _opp(
        "Junior Insight Analyst", insight_desc,
        salary_raw="£30,000 - £37,000 per year", salary_min=30000, salary_max=37000,
    )
    strategy = _opp(
        "Strategy Analyst", strategy_desc,
        salary_raw="£38,000 - £45,000 per year", salary_min=38000, salary_max=45000,
        work_mode="hybrid",
    )

    assert any("day-to-day duties" in f and "procurement" in f
               for f in procurement["factors"])
    assert any("day-to-day duties" in f and ("insight" in f or "reporting" in f)
               for f in insight["factors"])
    assert any("day-to-day duties" in f and ("SQL" in f or "BI" in f)
               for f in strategy["factors"])
    # Generic apprenticeship perks do not make the procurement/admin role the
    # best data-engineering opportunity; scores stay evidence-derived.
    assert procurement["confirmed"] <= 55
    assert procurement["potential"] < insight["potential"]
    assert insight["potential"] < strategy["potential"]
    assert strategy["potential"] > procurement["potential"]


async def _seed_settings(tmp_path: Path):
    data = tmp_path / "data"
    cv_dir = tmp_path / "cvs"
    data.mkdir(parents=True, exist_ok=True)
    cv_dir.mkdir(parents=True, exist_ok=True)
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "[general]\n"
        f'data_dir = "{data.as_posix()}"\ncv_dir = "{cv_dir.as_posix()}"\n'
        "[applicant]\nfull_name = \"Test Candidate\"\nhome_location = \"Blackpool\"\n"
        "home_postcode = \"FY2 9JF\"\nhome_lat = 53.850923\nhome_lon = -3.048292\n"
        "max_commute_miles = 50\ndaily_commute_miles = 25\noccasional_commute_miles = 50\n"
        "right_to_work = \"Yes\"\nowns_car = true\n"
        "[evaluation]\nexcellent_match = 95\nstrong_match = 90\nstrategic_min_match = 80\n"
        "strategic_min_opportunity = 85\nlow_match_threshold = 80\n",
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir = data
    s.cv_dir = cv_dir
    s.db_path = data / "wr.db"
    await db.init_db(s.db_path)
    return s


@pytest.mark.asyncio
async def test_interdisciplinary_job_evaluated_separately_per_cv_without_mixing(
    tmp_path: Path,
) -> None:
    s = await _seed_settings(tmp_path)
    geo_text = (
        "Test Candidate\nBSc in Geology - Test University.\n"
        "Ground investigation, borehole logging, soil and rock description, factual reporting."
    )
    data_text = (
        "Test Candidate\nBSc in Computer Science - Test University.\n"
        "Python, SQL, PostgreSQL; built ETL pipelines, automated tests and reporting dashboards."
    )
    desc = (
        "Interdisciplinary geospatial data role. Essential requirements: BSc in Geology; Python. "
        "You will support ground investigation reporting and build data pipelines with SQL."
        + FILLER + FILLER
    )
    sem = {"requirements": [
        {
            "original_text": "BSc in Geology", "normalized": "BSc in Geology",
            "category": "B", "status": "VERIFIED_MATCH", "evidence_quote": "BSc in Geology",
            "evidence_source": "cv", "rationale": "Degree line in CV.", "compensable": True,
        },
        {
            "original_text": "Python", "normalized": "Python",
            "category": "B", "status": "VERIFIED_MATCH", "evidence_quote": "Python",
            "evidence_source": "cv", "rationale": "Skill line in CV.", "compensable": True,
        },
    ]}
    async with db.connect(s.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_geo", "filename": "Engineering_Geology.docx", "path": "cvs/geo.docx",
            "full_text": geo_text, "doc_type": "cv", "purpose": "engineering_geology",
            "is_active": 1,
        })
        await db.upsert_cv(conn, {
            "id": "cv_data", "filename": "Data_Engineering.docx", "path": "cvs/data.docx",
            "full_text": data_text, "doc_type": "cv", "purpose": "data_engineering",
            "is_active": 1,
        })
        now = "2026-12-26T10:00:00+00:00"
        await conn.execute(
            """INSERT INTO jobs (id, content_hash, first_seen, last_seen, source, source_job_id,
                   url, apply_url, title, company, location_text, salary_raw, salary_min,
                   salary_max, salary_period, work_from_home, description, posted_at, fetched_at,
                   latitude, longitude, extra)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "job_interdisciplinary", "hash_inter", now, now, "reed", "inter1",
                "https://example.test/jobs/inter", "https://example.test/jobs/inter",
                "Geospatial Data Geologist", "Test Employer Ltd", "Preston", "£38,000 per year",
                38000.0, None, "year", None, desc, now, now, 53.7605, -2.6985,
                json.dumps({"vacancy_closed": False, "closed_checked_at": now,
                            "salary_source": "employer"}),
            ),
        )
        await conn.commit()
        job = dict(await (await conn.execute(
            "SELECT * FROM jobs WHERE id='job_interdisciplinary'"
        )).fetchone())
        ev_geo = await evaluation.evaluate_job(
            conn, s, job, {"ignore_location": True}, geo_text,
            cv_id="cv_geo", cv_filename="Engineering_Geology.docx",
            semantic_assessment=sem, include_matrix=True,
        )
        ev_data = await evaluation.evaluate_job(
            conn, s, job, {"ignore_location": True}, data_text,
            cv_id="cv_data", cv_filename="Data_Engineering.docx",
            semantic_assessment=sem, include_matrix=True,
        )
        cur = await conn.execute(
            "SELECT evaluation_key, cv_sha256, payload FROM match_evaluations WHERE job_id=?",
            ("job_interdisciplinary",),
        )
        rows = [dict(r) for r in await cur.fetchall()]
    assert len(rows) == 2
    assert len({r["evaluation_key"] for r in rows}) == 2
    assert len({r["cv_sha256"] for r in rows}) == 2
    # Each evaluation only validates quotes against its own CV: Python is
    # verified for cv_data but not cv_geo; Geology is verified for cv_geo but not cv_data.
    geo_card = ev_geo["card"]
    data_card = ev_data["card"]
    geo_rows = ((geo_card.get("requirements") or {}).get("evidence_matrix")
                or (geo_card.get("match") or {}).get("evidence_matrix") or [])
    data_rows = ((data_card.get("requirements") or {}).get("evidence_matrix")
                 or (data_card.get("match") or {}).get("evidence_matrix") or [])
    def _status(rs, text):
        for r in rs:
            blob = f"{r.get('requirement') or r.get('normalized') or ''} {r.get('original_text') or ''}".lower()
            if text.lower() in blob:
                return r.get("status")
        return None
    assert _status(geo_rows, "Python") != "VERIFIED_MATCH"
    assert _status(data_rows, "Python") == "VERIFIED_MATCH"
    assert _status(geo_rows, "BSc in Geology") == "VERIFIED_MATCH"
    assert _status(data_rows, "BSc in Geology") != "VERIFIED_MATCH"
    assert geo_card["cv_id"] == "cv_geo" and data_card["cv_id"] == "cv_data"
