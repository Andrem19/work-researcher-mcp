"""v0.5.5 Opportunity Value: Confirmed / Potential / Confidence separation,
unknown-condition handling, practical groups and hard-block guardrails."""
from __future__ import annotations

import json
from pathlib import Path

from work_researcher import evaluation
from work_researcher import persistence as db
from work_researcher.config import load_settings
from work_researcher.server import create_server

CV_TEXT = (
    "Test Candidate\nBSc in Geology - Test University (2016)\n"
    "PROFILE\nPython, SQL, PostgreSQL, Excel, Git. Full UK driving licence. "
    "Unrestricted right to work in the UK. English - working proficiency (B2).\n"
    "EXPERIENCE | Geotechnical Data Engineer | Test Data Ltd\n"
    "Built Python/SQL data pipelines, validation and Excel reports. "
    "8 years ground investigation, borehole logging, soil sampling and technical reporting.\n"
)
FILLER = (
    " The role sits within a supportive professional team delivering projects across the region "
    "with clear processes, documented records and reliable delivery for clients and stakeholders. "
    "Requirements: relevant technical background, safe working practices and accurate reporting."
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
    s.db_path = s.data_dir / "v055_opp.db"
    return s


async def _seed_cv(conn) -> None:
    await db.upsert_cv(conn, {
        "id": "cv_geo", "filename": "Test_Candidate_CV.docx",
        "path": "cvs/Test_Candidate_CV.docx", "full_text": CV_TEXT,
        "doc_type": "cv", "purpose": "engineering_geology",
    })
    await conn.commit()


async def _seed_job(conn, jid: str, desc: str, *, title: str = "Graduate Geologist",
                    salary_raw: str | None = None, salary_min: float | None = None,
                    extra: dict | None = None) -> dict:
    ex = {
        "vacancy_closed": False, "closed_checked_at": "2026-12-25T10:00:00+00:00",
        "salary_source": "employer" if salary_min else "unknown",
    }
    if extra:
        ex.update(extra)
    now = "2026-12-25T10:00:00+00:00"
    await conn.execute(
        """INSERT OR REPLACE INTO jobs (id, content_hash, first_seen, last_seen, source, source_job_id,
               url, apply_url, title, company, location_text, salary_raw, salary_min,
               salary_max, salary_period, work_from_home, description, posted_at, fetched_at,
               latitude, longitude, extra)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            jid, jid[-16:], now, now, "reed", jid,
            f"https://example.test/jobs/{jid}", f"https://example.test/jobs/{jid}",
            title, "Test Employer Ltd", "Blackpool", salary_raw, salary_min, None, "year",
            None, desc, now, now, 53.8175, -3.0357, json.dumps(ex),
        ),
    )
    await conn.commit()
    return dict(await (await conn.execute("SELECT * FROM jobs WHERE id=?", (jid,))).fetchone())


async def _eval(s, job, constraints=None):
    async with db.connect(s.db_path) as conn:
        ev = await evaluation.evaluate_job(
            conn, s, job, constraints or {}, CV_TEXT,
            cv_id="cv_geo", cv_filename="Test_Candidate_CV.docx",
        )
    return ev["card"]


async def test_unknown_salary_does_not_automatically_mean_low_or_high(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    desc = (
        "Trainee MWD Field Specialist. Intensive formal technical training provided, "
        "structured career progression and rotational offshore schedule. Private medical "
        "insurance and life insurance. Salary not stated. You will learn the job role and "
        "develop technical skills with a dedicated mentor." + FILLER
    )
    async with db.connect(s.db_path) as conn:
        job = await _seed_job(conn, "job_unknown_training", desc,
                              title="Trainee MWD Field Specialist",
                              extra={"work_mode": "offshore", "work_mode_source": "observed_payload",
                                     "rotation_pattern": "rotation"})
    card = await _eval(s, job)
    m = card["match"]
    assert 60 <= card["opportunity_confirmed"] < 85
    assert card["opportunity_potential"] >= 85
    assert card["opportunity_potential"] >= card["opportunity_confirmed"]
    assert card["opportunity_confidence"] in ("medium", "low")  # pay unknown lowers confidence
    assert any("salary not stated" in f for f in m["opportunity_factors"])
    assert not any("advertised salary" in f for f in m["opportunity_factors"])
    assert m["opportunity_potential_basis"]
    assert m["opportunity_unknowns"]
    assert card["practical_group"] in ("promising_verification_required", "recommended")
    assert card["practical_group_reason"]


async def test_rotation_unknown_flights_are_not_assumed_paid(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    desc = (
        "Offshore Geotechnical Engineer, 28/28 rotation. Structured training and career "
        "progression. Flights and accommodation are not stated. Salary not stated. Seabed "
        "geotechnical investigation and soil logging on survey vessels." + FILLER
    )
    async with db.connect(s.db_path) as conn:
        job = await _seed_job(conn, "job_rot_unknown", desc,
                              title="Offshore Geotechnical Engineer",
                              extra={"work_mode": "offshore", "work_mode_source": "observed_payload",
                                     "rotation_pattern": "rotation"})
    card = await _eval(s, job)
    m = card["match"]
    assert 50 <= card["opportunity_confirmed"] <= 75
    assert card["opportunity_potential"] >= 82
    assert any("rotation/allowance/flights" in u for u in m["opportunity_unknowns"])
    assert not any("confirmed advantage: paid travel" in f for f in m["opportunity_factors"])
    assert not any("offshore uplift/allowance" in f for f in m["opportunity_factors"])
    assert "rotation" in (card.get("rotation_pattern") or "")


async def test_high_salary_weak_career_gap_and_low_salary_guard(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        weak = await _seed_job(
            conn, "job_weak",
            "Data entry clerk. Salary £90,000 per year. On-site role. No training or progression "
            "opportunities. Routine data input and record checking for the regional office with "
            "documented processes and daily reporting." + FILLER,
            title="Data Entry Clerk", salary_raw="£90,000 per year", salary_min=90000,
            extra={"work_mode": "on_site", "work_mode_source": "observed_payload"},
        )
        low = await _seed_job(
            conn, "job_low_salary",
            "Graduate geologist. Salary £22,000 per year. On-site role. Training provided. "
            "Ground investigation, borehole logging and factual reporting for a regional "
            "consultancy with supportive colleagues." + FILLER,
            salary_raw="£22,000 per year", salary_min=22000,
            extra={"work_mode": "on_site", "work_mode_source": "observed_payload"},
        )
    cw = await _eval(s, weak)
    cl = await _eval(s, low)
    assert cw["opportunity_confirmed"] >= 65
    assert cw["opportunity_potential"] - cw["opportunity_confirmed"] <= 10
    assert not any("training" in f.lower() for f in cw["match"]["opportunity_factors"]
                   if f.startswith("confirmed advantage"))
    assert any("advertised salary" in f for f in cw["match"]["opportunity_factors"])
    assert cl["opportunity_confirmed"] < 60
    assert cl["opportunity_potential"] < 80
    assert cl["opportunity_confirmed"] < 85
    assert cl["practical_group"] != "recommended"


async def test_strong_remote_high_confidence_and_stub_is_capped(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        strong = await _seed_job(
            conn, "job_strong_remote",
            "Senior Data Engineer. Remote role with flexible ways of working. Salary £65,000 "
            "per year plus bonus scheme and private medical insurance. Structured training and "
            "career progression with modern AI/cloud technologies and data platforms." + FILLER,
            title="Senior Data Engineer", salary_raw="£65,000 per year", salary_min=65000,
            extra={"work_mode": "remote", "work_mode_source": "observed_payload"},
        )
        stub = await _seed_job(conn, "job_stub", "Graduate geologist role.",
                               salary_raw=None, salary_min=None)
    cs = await _eval(s, strong)
    assert cs["opportunity_confirmed"] >= 85
    assert cs["opportunity_confidence"] == "high"
    assert any("remote" in f for f in cs["match"]["opportunity_factors"])
    assert not any("salary not stated" in f for f in cs["match"]["opportunity_factors"])
    cstub = await _eval(s, stub)
    assert cstub["opportunity_confirmed"] <= 55
    assert cstub["opportunity_potential"] <= 65
    assert cstub["opportunity_confidence"] == "low"
    assert cstub["practical_group"] != "recommended"


async def test_hard_block_and_mandatory_salary_are_never_bypassed(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        hb = await _seed_job(
            conn, "job_hb_high_pay",
            "Must hold active DV security clearance. Salary £120,000 per year. Offshore uplift, "
            "paid travel expenses, structured training and progression. Essential: BSc in Geology. "
            "Ground investigation and reporting role with a supportive team." + FILLER,
            title="Senior Geologist", salary_raw="£120,000 per year", salary_min=120000,
            extra={"work_mode": "offshore", "work_mode_source": "observed_payload"},
        )
        low = await _seed_job(
            conn, "job_low_pay",
            "Graduate geologist. Essential: BSc in Geology. Salary £22,000 per year. Training "
            "provided. Ground investigation and factual reporting role." + FILLER,
            salary_raw="£22,000 per year", salary_min=22000,
        )
    chb = await _eval(s, hb)
    assert chb["hard_block"] is True
    assert chb["recommended"] is False
    assert chb["practical_group"] == "not_recommended"
    assert chb["match_category"] == "hard_block"
    cl = await _eval(s, low, {"min_salary": 30000})
    gate = next(g for g in cl["gates"] if g["gate"] == "salary")
    assert gate["status"] == "verified_fail"
    assert cl["recommended"] is False
    assert cl["practical_group"] == "not_recommended"


async def test_practical_groups_mcp_response_and_explanations(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    desc = (
        "Trainee MWD Field Specialist. Intensive formal technical training provided, structured "
        "career progression and rotational offshore schedule. Salary not stated." + FILLER
    )
    async with db.connect(s.db_path) as conn:
        await _seed_cv(conn)
        await _seed_job(conn, "job_pg", desc, title="Trainee MWD Field Specialist",
                        extra={"work_mode": "offshore", "work_mode_source": "observed_payload",
                               "rotation_pattern": "rotation"})
    mcp, _ = create_server(s)
    res = await mcp.call_tool("evaluate_jobs", {
        "job_ids": ["job_pg"], "cv_id": "cv_geo", "compact": False,
        "assessments": {"job_pg": {"requirements": [
            {"original_text": "Intensive formal technical training provided",
             "normalized": "Employer-provided technical training", "category": "B",
             "requirement_type": "employer_trained_skill", "status": "LEARNABLE_GAP",
             "rationale": "Training provided by employer.", "compensable": True},
            {"original_text": "structured career progression",
             "normalized": "Career progression pathway", "category": "C",
             "requirement_type": "employer_trained_skill", "status": "VERIFIED_MATCH",
             "evidence_quote": "Built Python/SQL data pipelines, validation and Excel reports.",
             "evidence_source": "cv", "rationale": "Transferable growth evidence.", "compensable": True},
        ]}},
    })
    out = json.loads(res.content[0].text)
    cards = [c for g in out["groups"].values() for c in g]
    assert cards and cards[0]["practical_group"] in {
        "recommended", "promising_verification_required", "not_recommended",
    }
    assert cards[0]["practical_group_reason"]
    assert out["practical_group_counts"]
    assert "practical_group" in cards[0]
    # Every card is explained; no contradictory parallel ranking is introduced.
    for group_name in ("suitable_now", "needs_clarification", "excluded"):
        assert group_name in out["groups"]
