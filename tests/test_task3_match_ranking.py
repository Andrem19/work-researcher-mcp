"""Task 3: requirement categories, Candidate Match, Opportunity Value, ranking."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from work_researcher import dedup, evaluation, persistence as db
from work_researcher.config import load_settings
from work_researcher.domain import JobCard
from work_researcher.server import create_server

FILLER = (
    " You will work with a supportive team on varied projects and receive structured mentoring "
    "to develop your career in a professional consultancy environment. This is an excellent "
    "opportunity for professional development with a growing team and long-term projects across "
    "the region and beyond, with support for chartership and further training."
)

GEO_CV_1Y = (
    "BSc Geology (UK NARIC RQF Level 6). Full UK driving licence and own vehicle. "
    "Unrestricted right to work in the UK. 1 year ground investigation experience: logging, "
    "trial pits, soil sampling, factual reports. Skills: ground investigation, Excel, basic Python."
)
GEO_CV_8Y = (
    "BSc Geology (UK NARIC RQF Level 6). Full UK driving licence and own vehicle. "
    "Unrestricted right to work in the UK. 8 years ground investigation experience in the "
    "United Kingdom: borehole supervision, trial pits, logging, sampling, groundwater, factual "
    "reports. Skills: ground investigation, site investigation, borehole logging, soil and rock "
    "description, groundwater, reporting, HSE, Excel, Python, GIS."
)


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[general]\ndata_dir = "data"\ncv_dir = "cvs"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n'
        'home_postcode = "FY2 9JF"\nmax_commute_miles = 50\ndaily_commute_miles = 25\n'
        'occasional_commute_miles = 50\n[search]\ndefault_location = "UK"\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir = tmp_path / "data"
    s.cv_dir = tmp_path / "cvs"
    s.db_path = s.data_dir / "test.db"
    return s


async def _seed_job(conn, jid: str, desc: str, *, title: str = "Graduate Geologist",
                    company: str = "Test Geoscience Ltd", salary_raw="£45,000 per year",
                    salary_min=45000.0, url: str | None = None, extra: dict | None = None) -> dict:
    ex = {
        "latitude": 53.8175, "longitude": -3.0357,
        "vacancy_closed": False, "closed_checked_at": "2026-12-24T22:00:00+00:00",
        "salary_source": "employer" if salary_raw else "unknown",
    }
    if extra:
        ex.update(extra)
    now = "2026-12-24T10:00:00+00:00"
    await conn.execute(
        """INSERT INTO jobs (id, content_hash, first_seen, last_seen, source, source_job_id,
               url, apply_url, title, company, location_text, salary_raw, salary_min,
               salary_max, salary_period, work_from_home, description, posted_at, fetched_at,
               latitude, longitude, extra)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            jid, jid[-16:], now, now, "reed", jid, url or f"https://example.test/jobs/{jid}",
            url or f"https://example.test/jobs/{jid}", title, company, "Blackpool",
            salary_raw, salary_min, None, "year", None, desc, now, now,
            ex["latitude"], ex["longitude"], json.dumps(ex),
        ),
    )
    row = await (await conn.execute("SELECT * FROM jobs WHERE id=?", (jid,))).fetchone()
    return dict(row)


async def _eval(conn, settings, job: dict, cv_text: str, constraints: dict | None = None) -> dict:
    ev = await evaluation.evaluate_job(
        conn, settings, job, constraints or {}, cv_text,
        cv_id="cv_geo", cv_filename="Andrew_Remniow_CV_Engineering_Geology.docx",
    )
    return ev["card"]


BASE_DESC = (
    "Entry-level graduate geologist role supporting ground investigation, borehole logging, "
    "trial pits and factual reporting. Essential requirements: BSc in Geology; full UK driving "
    "licence; right to work in the UK. Ground investigation, soil sampling, HSE awareness, Excel. "
)


async def test_match_scenarios_table(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        # 1) ~98%, good conditions -> strong recommendation (Excellent band)
        j1 = await _seed_job(conn, "job_098", BASE_DESC + "Desirable: AutoCAD. Salary £45,000 per year. Training provided and progression opportunities." + FILLER)
        c1 = await _eval(conn, s, j1, GEO_CV_8Y)
        assert c1["candidate_match"] >= 95 and c1["recommended"] is True
        assert c1["opportunity_value"] >= 70

        # 2) v0.5.2 evidence-based scoring: missing desirable group lowers match
        # below Strong (the v0.5.1 heuristic had over-scored this at 92%).
        j2 = await _seed_job(conn, "job_092", BASE_DESC + "Desirable: MSc in Geology, QGIS, ArcGIS, Python, AutoCAD, project management, contaminated land experience. Salary £42,000 per year." + FILLER)
        c2 = await _eval(conn, s, j2, GEO_CV_8Y)
        assert 80 <= c2["candidate_match"] < 90
        assert c2["recommended"] is False  # Opportunity Value below the Strategic threshold

        # 3) 85%, high salary + strong career growth -> Strategic Opportunity
        j3 = await _seed_job(conn, "job_085", (
            "Graduate geologist. Essential requirements: BSc in Geology; full UK driving licence; "
            "right to work in the UK; 4+ years of relevant experience; experience with specialist "
            "CPT equipment is required. Salary £70,000 per year. Offshore rotation, offshore uplift, "
            "paid travel expenses, relocation assistance, structured training and progression, "
            "international projects."
        ) + FILLER, salary_raw="£70,000 per year", salary_min=70000.0)
        c3 = await _eval(conn, s, j3, GEO_CV_1Y)
        assert 80 <= c3["candidate_match"] < 90, c3["match"]
        assert c3["opportunity_value"] >= 85
        assert c3["match_category"] == "strategic" and c3["recommended"] is True
        assert c3["match"]["compensable"]

        # 4) 82%, promising international company -> admitted when opportunity high
        j4 = await _seed_job(conn, "job_082", (
            "Graduate geologist. Essential requirements: BSc in Geology; full UK driving licence; "
            "right to work in the UK; 2+ years of relevant experience; experience with specialist "
            "CPT equipment is required; experience with GIS tools is required. Salary £75,000 per "
            "year. International projects, offshore rotation, offshore uplift, paid travel expenses, "
            "relocation assistance, visa sponsorship, structured training and progression, private "
            "medical insurance, pension."
        ) + FILLER, salary_raw="£75,000 per year", salary_min=75000.0)
        c4 = await _eval(conn, s, j4, GEO_CV_1Y)
        # v0.5.2 evidence-based: missing required GIS skill and partial 2-year
        # experience lower the confirmed match despite high opportunity.
        assert 50 <= c4["candidate_match"] < 90
        assert c4["opportunity_value"] >= 85
        assert c4["match_category"] == "low" and c4["recommended"] is False

        # 5) 85% match but low attractiveness -> not in main ranking
        j5 = await _seed_job(conn, "job_085_low", (
            "Graduate geologist. Essential requirements: BSc in Geology; full UK driving licence; "
            "right to work in the UK; 4+ years of relevant experience; experience with specialist "
            "CPT equipment is required. Salary not published."
        ) + FILLER, salary_raw=None, salary_min=None)
        c5 = await _eval(conn, s, j5, GEO_CV_1Y)
        assert 80 <= c5["candidate_match"] < 90
        assert c5["opportunity_value"] >= 75  # missing salary is neutral, not a penalty
        assert c5["recommended"] is True and c5["match_category"] == "strategic"

        # 6) 75% -> usually excluded from main ranking
        j6 = await _seed_job(conn, "job_075", (
            "Graduate geologist. Essential requirements: BSc in Geology; full UK driving licence; "
            "right to work in the UK; 5+ years of relevant experience; experience with specialist "
            "CPT equipment is required; experience with GIS tools is required; previous UK ground "
            "investigation site experience required. Salary £40,000 per year."
        ) + FILLER, salary_raw="£40,000 per year", salary_min=40000.0)
        c6 = await _eval(conn, s, j6, GEO_CV_1Y)
        assert c6["candidate_match"] < 80
        assert c6["recommended"] is False

        # 7) 95% + incompatible legal requirement -> Hard Block regardless of salary
        j7 = await _seed_job(conn, "job_hb", BASE_DESC + (
            "Must hold existing SC clearance. Salary £80,000 per year. Offshore uplift, training "
            "and progression."
        ) + FILLER, salary_raw="£80,000 per year", salary_min=80000.0)
        c7 = await _eval(conn, s, j7, GEO_CV_8Y)
        assert c7["hard_block"] is True and c7["match_category"] == "hard_block"
        assert c7["recommended"] is False and c7["group"] == "excluded"
        assert c7["match"]["hard_block_reasons"]

        # 8/9) Missing trainable skill / certificate with training provided -> compensable, not Hard Block
        j8 = await _seed_job(conn, "job_train", BASE_DESC + (
            "CSCS card required, full training provided. Salary £38,000 per year."
        ) + FILLER, salary_raw="£38,000 per year", salary_min=38000.0)
        c8 = await _eval(conn, s, j8, GEO_CV_8Y)
        assert c8["hard_block"] is False and c8["group"] != "excluded"
        assert any("CSCS" in x for x in c8["match"]["missing"])
        assert c8["match"]["compensable"]

        j9 = await _seed_job(conn, "job_skill", BASE_DESC + (
            "Experience with specialist CPT equipment is required. Salary £38,000 per year."
        ) + FILLER, salary_raw="£38,000 per year", salary_min=38000.0)
        c9 = await _eval(conn, s, j9, GEO_CV_8Y)
        assert c9["hard_block"] is False and c9["group"] != "excluded"
        cpt_rows = [r for r in c9["match"]["evidence_matrix"] if "CPT" in r.get("requirement", "")]
        assert cpt_rows and cpt_rows[0]["status"] in ("TRANSFERABLE_MATCH", "PARTIAL_MATCH", "LEARNABLE_GAP", "CONFIRMED_GAP", "UNKNOWN")
        assert c9["match"]["compensable"]

        # 10) Salary not published -> Unknown, not invented / inflated
        j10 = await _seed_job(conn, "job_nosal", BASE_DESC + "Salary not published. Ground investigation reporting role." + FILLER,
                              salary_raw=None, salary_min=None)
        c10 = await _eval(conn, s, j10, GEO_CV_8Y)
        # v0.5.14: unknown salary is excluded from confirmed dimensions (neither
        # low nor high), cannot be high-confidence, and adds no advertised-pay factor.
        assert 60 <= c10["opportunity_value"] <= 90
        assert c10["opportunity_confidence"] != "high"
        assert any("salary not stated" in f for f in c10["match"]["opportunity_factors"])
        assert not any("advertised salary" in f for f in c10["match"]["opportunity_factors"])

        # 11) Incomplete description -> low confidence estimate (not excellent)
        j11 = await _seed_job(conn, "job_short", "Graduate geologist role.", salary_raw=None, salary_min=None)
        c11 = await _eval(conn, s, j11, GEO_CV_8Y)
        assert c11["match_confidence"] == "low"
        assert c11["candidate_match"] is None
        assert c11["match_category"] == "insufficient_evidence"
        assert c11["description_loaded"] is False


async def test_ranking_strategic_can_outrank_strong(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        strategic = await _seed_job(conn, "job_strat", (
            "Graduate geologist. Essential requirements: BSc in Geology; full UK driving licence; "
            "right to work in the UK; 4+ years of relevant experience; experience with specialist "
            "CPT equipment is required. Salary £70,000 per year. Offshore rotation, offshore uplift, "
            "paid travel expenses, relocation assistance, structured training and progression, "
            "international projects."
        ) + FILLER, salary_raw="£70,000 per year", salary_min=70000.0)
        strong = await _seed_job(conn, "job_strong", BASE_DESC + (
            "Desirable: AutoCAD. Salary not published. Training provided."
        ) + FILLER, salary_raw=None, salary_min=None)
        evs = [
            await evaluation.evaluate_job(conn, s, strategic, {}, GEO_CV_1Y, cv_id="cv_geo"),
            await evaluation.evaluate_job(conn, s, strong, {}, GEO_CV_8Y, cv_id="cv_geo"),
        ]
        groups = evaluation.rank_and_group(evs)
        recs = evaluation.build_recommendations(groups)
        assert [r["job_id"] for r in recs] == ["job_strong", "job_strat"]
        assert recs[0]["match_category"] in ("excellent", "strong")
        assert recs[1]["match_category"] == "strategic"
        # v0.5.14 unified weights (55% CM + 35% confirmed OV + <=10 potential)
        # let the stronger demonstrated match rank ahead of a higher-OV strategic role.
        assert recs[0]["ranking_score"] > recs[1]["ranking_score"]


async def test_strategic_threshold_is_configurable(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        job = await _seed_job(conn, "job_strat", (
            "Graduate geologist. Essential requirements: BSc in Geology; full UK driving licence; "
            "right to work in the UK; 4+ years of relevant experience; experience with specialist "
            "CPT equipment is required. Salary £70,000 per year. Offshore rotation, offshore uplift, "
            "paid travel expenses, relocation assistance, structured training and progression."
        ) + FILLER, salary_raw="£70,000 per year", salary_min=70000.0)
        normal = await _eval(conn, s, job, GEO_CV_1Y)
        strict = await _eval(conn, s, job, GEO_CV_1Y, {"strategic_min_opportunity": 101})
        assert normal["match_category"] == "strategic" and normal["recommended"] is True
        assert strict["match_category"] == "low" and strict["recommended"] is False


async def test_ernest_gordon_related_reference_not_merged_and_history_intact(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    desc_a = (
        "Geotechnical Field Technician (Offshore). Operate specialist geotechnical equipment, "
        "assist with CPT and soil sampling during offshore seabed investigations. Salary £46,000 - "
        "£52,000 plus offshore uplift, training and progression. Reference: BBBH28462." + FILLER
    )
    desc_b = (
        "Offshore Geotechnical Operator (Seabed Testing). Oversee equipment maintenance, manage "
        "project consumables, mentor junior operators and trainees; approximately 120 offshore days "
        "per year. Salary £46,000 - £52,000 plus offshore uplift, training and progression. "
        "Reference: BBBH28462." + FILLER
    )
    async with db.connect(s.db_path) as conn:
        ja = await _seed_job(conn, "job_eg_a", desc_a, title="Geotechnical Field Technician (Offshore)",
                             company="Ernest Gordon Recruitment Limited", url="https://www.reed.co.uk/jobs/a/57682219")
        jb = await _seed_job(conn, "job_eg_b", desc_b, title="Offshore Geotechnical Operator (Seabed Testing)",
                             company="Ernest Gordon Recruitment Limited", url="https://www.reed.co.uk/jobs/b/57706074")
        # Different titles/responsibilities: existing dedup must keep them separate.
        cards = [
            JobCard(source="reed", source_job_id="57682219", url=ja["url"], title=ja["title"],
                    company=ja["company"], location_text="Norwich", salary_raw=ja["salary_raw"], description=desc_a),
            JobCard(source="reed", source_job_id="57706074", url=jb["url"], title=jb["title"],
                    company=jb["company"], location_text="Norwich", salary_raw=jb["salary_raw"], description=desc_b),
        ]
        decisions, _rmap, merged = dedup.resolution_map_detailed(cards, [])
        assert merged == 0 and decisions[0]["canonical_hash"] != decisions[1]["canonical_hash"]

        ca = await _eval(conn, s, ja, GEO_CV_8Y)
        rel = ca["related_opportunities"]
        assert rel and rel["agency_reference"] == "BBBH28462" and rel["merged"] is False
        assert [x["job_id"] for x in rel["items"]] == ["job_eg_b"]
        # Both applications (if recorded) remain on their own job rows.
        app_a = await db.create_application(conn, "job_eg_a", "cv_geo", None)
        app_b = await db.create_application(conn, "job_eg_b", "cv_geo", None)
        await db.update_application(conn, app_a, status="submitted")
        await db.update_application(conn, app_b, status="submitted")
        await conn.commit()
        rowsa = await (await conn.execute("SELECT job_id,status FROM applications WHERE id IN (?,?)", (app_a, app_b))).fetchall()
        assert len(rowsa) == 2 and {r["status"] for r in rowsa} == {"submitted"}


async def test_same_vacancy_across_boards_merges_to_one_opportunity() -> None:
    desc = (
        "Graduate Engineering Geologist. Essential requirements: BSc Geology, full UK driving licence. "
        "Ground investigation, borehole logging and factual reporting. Salary £36,000 per year."
    )
    a = JobCard(source="reed", source_job_id="57682220", url="https://www.reed.co.uk/jobs/geologist/57682220",
                title="Graduate Engineering Geologist", company="North West Geoscience Ltd",
                location_text="Blackpool", salary_raw="£36,000 per year", description=desc)
    b = JobCard(source="adzuna", source_job_id="6017000001", url="https://www.adzuna.co.uk/jobs/details/6017000001",
                title="Graduate Engineering Geologist", company="North West Geoscience Ltd",
                location_text="Blackpool", salary_raw="£36,000 per year", description=desc)
    decisions, _rmap, merged = dedup.resolution_map_detailed([a, b], [])
    assert merged == 1
    assert decisions[0]["canonical_hash"] == decisions[1]["canonical_hash"]


async def test_evaluate_jobs_mcp_exposes_match_and_recommendations(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_geo", "filename": "Andrew_Remniow_CV_Engineering_Geology.docx",
            "path": str(tmp_path / "cvs" / "Andrew_Remniow_CV_Engineering_Geology.docx"),
            "full_text": GEO_CV_8Y, "doc_type": "cv", "purpose": "engineering_geology",
        })
        await _seed_job(conn, "job_mcp_good", BASE_DESC + "Desirable: AutoCAD. Salary £45,000 per year. Training provided and progression opportunities." + FILLER)
        await _seed_job(conn, "job_mcp_hb", BASE_DESC + "Must hold existing SC clearance. Salary £80,000 per year." + FILLER,
                        salary_raw="£80,000 per year", salary_min=80000.0)
        await conn.commit()
    mcp, _ = create_server(s)
    res = await mcp.call_tool("evaluate_jobs", {
        "job_ids": ["job_mcp_good", "job_mcp_hb"], "cv_id": "cv_geo", "limit": 5,
    })
    out = json.loads(res.content[0].text)
    assert out["evaluated"] == 2
    assert out["recommendations"] and out["recommendations"][0]["job_id"] == "job_mcp_good"
    assert out["recommendations"][0]["candidate_match"] >= 95
    assert out["recommendation_counts"].get("hard_block") == 1
    assert out["match_thresholds"]["strategic_min_opportunity"] == 85
    cards = {c["job_id"]: c for g in out["groups"].values() for c in g}
    assert cards["job_mcp_good"]["match_confidence"] in ("high", "medium")
    assert cards["job_mcp_hb"]["hard_block"] is True
    assert cards["job_mcp_hb"]["recommended"] is False
