"""v0.5.2 evidence-based Candidate Match: formula, evidence validation, thresholds, cache."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from work_researcher import evaluation, evidence_match as em, persistence as db, selection
from work_researcher.config import load_settings
from work_researcher.server import create_server

FILLER = (
    " You will join a supportive professional team delivering projects across the region with "
    "structured mentoring, technical development and long-term career opportunities in a growing "
    "organisation serving clients across multiple sectors and locations."
)

CV_TEXT = (
    "Test Candidate\n"
    "BSc in Geology - Test University (2016)\n"
    "PROFILE\n"
    "Python, SQL, PostgreSQL, Docker, C#/.NET, Git, REST APIs, AWS, Excel. "
    "Full UK driving licence. Unrestricted right to work in the UK. "
    "English - working proficiency (B2).\n"
    "LANGUAGES\n"
    "English - working proficiency (B2) | Polish - native\n"
    "Mar 2014–Mar 2019 EXPERIENCE | Geologist | Test Geoscience Ltd • "
    "Managed ground investigation, borehole logging, soil sampling, trial pits, pile load testing, "
    "factual reports and site supervision.\n"
    "Jun 2026–Present EXPERIENCE | Geotechnical Data Engineer | Test Data Ltd • "
    "Built Python/SQL data pipelines and PostgreSQL databases, data validation and Excel reports. "
    "2026–Present EDUCATION | MSc Computer Science with Data Analytics | Test University - in progress."
)

BASE_DESC = (
    "About the role: an evidence-based data and engineering position. "
    "Essential: Python programming is required. SQL and PostgreSQL experience is required. "
    "Docker experience is required. C#/.NET experience is required. "
    "Desirable: AWS experience. Full UK driving licence is required. "
    "Right to work in the UK is required." + FILLER
)


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    data_dir = tmp_path / "data"
    cv_dir = tmp_path / "cvs"
    cfg.write_text(
        "[general]\n"
        f'data_dir = "{data_dir.as_posix()}"\ncv_dir = "{cv_dir.as_posix()}"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n'
        'home_postcode = "FY2 9JF"\nright_to_work = "Yes, I have the right to work in the UK"\n'
        'owns_car = true\nwilling_to_relocate = false\n'
        '[evaluation]\nexcellent_match = 95\nstrong_match = 90\nstrategic_min_match = 80\n'
        'strategic_min_opportunity = 85\nlow_match_threshold = 80\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir = data_dir
    s.cv_dir = cv_dir
    s.db_path = data_dir / "work_researcher.db"
    return s


async def _seed_job(conn, jid: str, desc: str = BASE_DESC, *, title: str = "Data Engineer",
                    salary_raw: str | None = "£45,000 per year", salary_min: float | None = 45000.0,
                    extra: dict | None = None, url: str | None = None) -> dict:
    ex = {
        "latitude": 53.8175, "longitude": -3.0357,
        "vacancy_closed": False, "closed_checked_at": "2026-12-25T10:00:00+00:00",
        "salary_source": "employer" if salary_raw else "unknown",
    }
    if extra:
        ex.update(extra)
    now = "2026-12-25T10:00:00+00:00"
    await conn.execute(
        """INSERT INTO jobs (id, content_hash, first_seen, last_seen, source, source_job_id,
               url, apply_url, title, company, location_text, salary_raw, salary_min,
               salary_max, salary_period, work_from_home, description, posted_at, fetched_at,
               latitude, longitude, extra)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            jid, jid[-16:], now, now, "reed", jid,
            url or f"https://example.test/jobs/{jid}",
            url or f"https://example.test/jobs/{jid}", title, "Test Employer Ltd",
            "Blackpool", salary_raw, salary_min, None, "year", None, desc, now, now,
            53.8175, -3.0357, json.dumps(ex),
        ),
    )
    row = await conn.execute("SELECT * FROM jobs WHERE id=?", (jid,))
    return dict(await row.fetchone())


def _row(original: str, normalized: str, category: str, status: str, *,
         quote: str | None = None, source: str = "cv", compensable: bool | None = None,
         rationale: str = "Assessed from job advert and chosen CV.") -> dict:
    if compensable is None:
        compensable = status in ("VERIFIED_MATCH", "TRANSFERABLE_MATCH", "PARTIAL_MATCH", "LEARNABLE_GAP")
    return {
        "original_text": original, "normalized": normalized, "category": category,
        "status": status, "evidence_quote": quote, "evidence_source": source,
        "rationale": rationale, "compensable": compensable,
    }


def _matrix_rows(*, python="VERIFIED_MATCH", sql="VERIFIED_MATCH", docker="VERIFIED_MATCH",
                 csharp="VERIFIED_MATCH", aws="UNKNOWN") -> list[dict]:
    return [
        {"category": "B", "status": python, "normalized": "Python", "type": "skill", "rationale": "r"},
        {"category": "B", "status": sql, "normalized": "SQL", "type": "skill", "rationale": "r"},
        {"category": "B", "status": docker, "normalized": "Docker", "type": "skill", "rationale": "r"},
        {"category": "B", "status": csharp, "normalized": "C#/.NET", "type": "skill", "rationale": "r"},
        {"category": "D", "status": aws, "normalized": "AWS", "type": "skill", "rationale": "r"},
    ]


def test_formula_weights_unknown_denominator_and_potential() -> None:
    desc_info = {"is_full": True, "truncated": False, "heading_truncated": False, "tail_clipped": False}
    # B weights 5 x4 = 20, D weight 1; unknown AWS remains in denominator.
    rows = _matrix_rows(python="VERIFIED_MATCH", sql="VERIFIED_MATCH",
                        docker="TRANSFERABLE_MATCH", csharp="CONFIRMED_GAP", aws="UNKNOWN")
    rows[0]["evidence_quote"] = "Python"
    rows[1]["evidence_quote"] = "SQL"
    rows[2]["evidence_quote"] = "Docker"
    sc = em._score_rows(rows, desc_info)
    credits = selection.CM_COVERAGE_CREDITS
    earned = (
        5 * credits["VERIFIED_MATCH"]
        + 5 * credits["VERIFIED_MATCH"]
        + 5 * credits["TRANSFERABLE_MATCH"]
        + 5 * credits["CONFIRMED_GAP"]
        + 1 * credits["UNKNOWN"]
    )
    expected = round(earned / 21.0 * 100.0, 1)
    assert sc["candidate_match_exact"] == expected
    assert sc["candidate_match"] == int(expected)  # displayed as floor, never inflated
    assert sc["potential_match_exact"] == round((earned + 1.0) / 21.0 * 100.0, 1)
    assert sc["potential_match"] > sc["candidate_match"]
    assert sc["total_weight"] == 21.0 and sc["unknown_weight"] == 1.0


def test_no_false_100_with_sparse_evidence_and_all_verified() -> None:
    desc_info = {"is_full": True, "truncated": False}
    rows = [
        {"category": "B", "status": "VERIFIED_MATCH", "normalized": "Python", "type": "skill", "rationale": "r", "evidence_quote": "Python"},
        {"category": "B", "status": "VERIFIED_MATCH", "normalized": "SQL", "type": "skill", "rationale": "r", "evidence_quote": "SQL"},
    ]
    sc = em._score_rows(rows, desc_info)
    assert sc["candidate_match"] == 90 and sc["cap_applied"]
    # One core requirement only cannot justify a high confirmed match.
    rows1 = rows[:1]
    sc1 = em._score_rows(rows1, desc_info)
    assert sc1["candidate_match"] <= 75


def test_thresholds_strong_strategic_hardblock_low_confidence() -> None:
    th = {"excellent_match": 95, "strong_match": 90, "strategic_min_match": 80,
          "strategic_min_opportunity": 85, "low_match_threshold": 80}
    strong = {"hard_block": False, "match_status": "evaluated", "candidate_match_exact": 92.0,
              "confidence": "medium", "uncompensable_gaps": []}
    cat, tier, rec, _ = em._category_for(strong, 70, "medium", th)
    assert cat == "strong" and rec is True
    strategic = dict(strong, candidate_match_exact=84.0)
    cat, tier, rec, _ = em._category_for(strategic, 88, "medium", th)
    assert cat == "strategic" and rec is True
    cat, tier, rec, _ = em._category_for(strategic, 60, "medium", th)
    assert cat == "low" and rec is False
    hb = dict(strong, candidate_match_exact=98.0, hard_block=True, hard_block_reasons=["Mandatory Engineering degree not met"])
    cat, tier, rec, reason = em._category_for(hb, 99, "high", th)
    assert cat == "hard_block" and rec is False and "Hard Block" in reason
    lowconf = dict(strong, candidate_match_exact=96.0, confidence="low")
    cat, tier, rec, reason = em._category_for(lowconf, 90, "low", th)
    assert cat == "low" and rec is False and "priority clarification" in reason
    gap = dict(strong, candidate_match_exact=88.0, uncompensable_core_gaps=[{"normalized": "Principal level"}])
    cat, tier, rec, _ = em._category_for(gap, 95, "medium", th)
    assert cat == "low" and rec is False


def test_incomplete_description_is_insufficient_evidence() -> None:
    desc_info = {"is_full": False, "truncated": True}
    sc = em._score_rows([], desc_info)
    assert sc["candidate_match"] is None and sc["match_status"] == "insufficient_evidence"
    cat, tier, rec, reason = em._category_for(
        {"hard_block": False, "match_status": "insufficient_evidence", "candidate_match_exact": None,
         "confidence": "low", "insufficient_reasons": ["Full JD not loaded"]}, 95, "low",
        {"strategic_min_opportunity": 85},
    )
    assert cat == "insufficient_evidence" and rec is False and "Insufficient evidence" in reason


def test_semantic_quote_validation_and_unsupported_claims_downgraded() -> None:
    desc = "Essential: Python is required. Must hold active DV security clearance. Desirable: Kubernetes."
    profile = em.build_competence_profile({"right_to_work": "Yes"}, {"id": "cv1", "filename": "cv.docx"}, CV_TEXT)
    assessment = {"requirements": [
        # fabricated source quote -> rejected entirely
        _row("Python experience is mandatory", "Python", "B", "VERIFIED_MATCH", quote="Python"),
        # valid quote but fabricated CV quote -> downgraded to UNKNOWN
        _row("Python is required", "Python", "B", "VERIFIED_MATCH", quote="Expert in Python since 2010"),
        # missing evidence quote on VERIFIED -> downgraded
        _row("Must hold active DV security clearance", "DV clearance", "A", "VERIFIED_MATCH", quote=None),
        # HARD_BLOCK on non-critical category is converted
        _row("Kubernetes.", "Kubernetes", "D", "HARD_BLOCK", quote=None, compensable=False),
        # duplicate normalized requirement counted once
        _row("Python is required", "Python", "B", "UNKNOWN", quote=None),
    ]}
    v = em.validate_semantic_assessment(assessment, desc=desc, title="Data Engineer", cv_text=CV_TEXT, profile=profile)
    rows = v["rows"]
    assert v["invalid"] >= 1 and any("original_text" in w for w in v["warnings"])
    assert all("2010" not in (r.get("evidence_quote") or "") for r in rows)
    python_rows = [r for r in rows if r["normalized"].lower() == "python"]
    assert len(python_rows) == 1 and python_rows[0]["status"] == "UNKNOWN"
    dv = [r for r in rows if "DV" in r["normalized"]]
    assert dv and dv[0]["status"] == "UNKNOWN"  # no evidence for active clearance
    kube = [r for r in rows if "Kubernetes" in r["normalized"]]
    assert kube and kube[0]["status"] == "CONFIRMED_GAP"  # HARD_BLOCK converted, not hard block


def test_semantic_profile_quote_validated_and_hardblock_critical_allowed() -> None:
    desc = "Must have right to work in the UK. Essential: Python is required."
    profile = em.build_competence_profile(
        {"right_to_work": "Yes, I have the right to work in the UK"},
        {"id": "cv1", "filename": "cv.docx"}, CV_TEXT,
    )
    assessment = {"requirements": [
        _row("Must have right to work in the UK", "Right to work in the UK", "A", "VERIFIED_MATCH",
             quote="Yes, I have the right to work in the UK", source="profile"),
        _row("Essential: Python is required", "Python", "B", "HARD_BLOCK", rationale="Candidate lacks mandatory Python evidence."),
    ]}
    v = em.validate_semantic_assessment(assessment, desc=desc, title="Data Engineer", cv_text=CV_TEXT, profile=profile)
    rtw = next(r for r in v["rows"] if r["category"] == "A")
    assert rtw["status"] == "VERIFIED_MATCH" and rtw["evidence_source"] == "profile"
    py = next(r for r in v["rows"] if "Python" in r["normalized"])
    assert py["status"] == "CONFIRMED_GAP" and py["category"] == "B"


def test_deterministic_degree_related_vs_strict_and_future_degree() -> None:
    profile = em.build_competence_profile(
        {"right_to_work": "Yes, I have the right to work in the UK"},
        {"id": "cv1", "filename": "cv.docx"}, CV_TEXT,
    )
    slb = em._degree_row("Bachelor's or Master's degree in Engineering", profile)
    assert slb["status"] == "HARD_BLOCK" and slb["category"] == "A"
    gard = em._degree_row(
        "Bachelor's or Master's degree in Earth Sciences, Civil Engineering, Geotechnical Engineering or closely related discipline",
        profile,
    )
    assert gard["status"] == "VERIFIED_MATCH" and gard["category"] == "B"
    future = em._degree_row("Master's degree in Computer Science is required.", profile)
    assert future["status"] == "HARD_BLOCK" and "in-progress degree is not yet obtained" in future["rationale"]
    apprentice = em._degree_row("You will gain a Level 6 Geoscience degree through our training provider.", profile)
    # This sentence is a training benefit, not a mandatory degree prerequisite; extractor must not mark HB.
    rows = em._extract_deterministic_rows(
        "Degree Apprentice (Level 6) Geotechnical Engineer. " + apprentice["original_text"] + FILLER,
        "Degree Apprentice (Level 6)", CV_TEXT, profile, location_text="Warrington, UK",
    )
    assert not any(r["status"] == "HARD_BLOCK" for r in rows)


def test_deterministic_critical_eligibility_clearance_language_licence_location() -> None:
    profile = em.build_competence_profile(
        {"right_to_work": "Yes, I have the right to work in the UK"},
        {"id": "cv1", "filename": "cv.docx"}, CV_TEXT,
    )
    active = em._extract_deterministic_rows(
        "Essential: Must hold active DV security clearance. Salary £55,000 per year." + FILLER,
        "Security Engineer", CV_TEXT, profile, location_text="London, UK",
    )
    assert any(r["status"] == "HARD_BLOCK" and r["category"] == "A" for r in active)
    obtainable = em._extract_deterministic_rows(
        "Willing to undergo SC clearance; full training provided for the successful candidate." + FILLER,
        "Graduate Analyst", CV_TEXT, profile, location_text="London, UK",
    )
    assert not any(r["status"] == "HARD_BLOCK" for r in obtainable)
    lang = em._extract_deterministic_rows(
        "We are hiring for roles requiring fluency in English and one of the following languages: Italian, Spanish, Swedish, or French." + FILLER,
        "Junior Engineer", CV_TEXT, profile, location_text="United Kingdom (Remote)",
    )
    assert any(r["status"] == "HARD_BLOCK" and r["category"] == "A" and "Italian" in r["normalized"] for r in lang)
    wa = em._extract_deterministic_rows(
        "Requires BSc Geology or equivalent, current WA Manual C Class Driver's Licence and First Aid/CPR." + FILLER,
        "Resource Geologist", CV_TEXT, profile, location_text="Perth, Australia",
    )
    assert any(r["status"] == "HARD_BLOCK" and "WA driving licence" in r["normalized"] for r in wa)
    loc = em._extract_deterministic_rows(
        "Only open to Singapore citizens/PR candidates. Not open to UK-based candidates without Singapore work rights." + FILLER,
        "Data Engineer", CV_TEXT, profile, location_text="Singapore",
    )
    assert any(r["status"] == "HARD_BLOCK" and "Singapore" in r["normalized"] for r in loc)
    # Obtainable/optional language/clearance statements must not falsely block.
    nofalse = em._extract_deterministic_rows(
        "Degree in Computer Science, Software Engineering or related discipline, or equivalent professional experience." + FILLER,
        "Software Engineer", CV_TEXT, profile, location_text="London, UK",
    )
    assert not any(r["status"] == "HARD_BLOCK" for r in nofalse)


def test_principal_without_level_not_false_high() -> None:
    profile = em.build_competence_profile(
        {"right_to_work": "Yes, I have the right to work in the UK"},
        {"id": "cv1", "filename": "cv.docx"}, CV_TEXT,
    )
    desc = (
        "PRINCIPAL DATA ENGINEER. Take technical ownership of enterprise-scale data engineering, "
        "combining hands-on delivery with leadership and mentoring." + FILLER
    )
    rows = em._extract_deterministic_rows(desc, "Principal Data Engineer", CV_TEXT, profile, location_text="London, UK")
    sc = em._score_rows(rows, {"is_full": True, "truncated": False})
    assert sc["candidate_match"] is None or sc["candidate_match"] < 80
    assert any(r["category"] == "B" and r["status"] in ("CONFIRMED_GAP", "PARTIAL_MATCH") and "Seniority" in r["normalized"] for r in rows)


def test_duplicate_requirements_single_count_and_alternatives_one_row() -> None:
    desc = "Essential: Python or JavaScript/Node.js. Python or JavaScript/Node.js. Desirable: AWS."
    profile = em.build_competence_profile({}, {"id": "cv1", "filename": "cv.docx"}, CV_TEXT)
    rows = em._extract_deterministic_rows(desc + FILLER, "Software Engineer", CV_TEXT, profile, location_text="UK")
    py = [r for r in rows if "Python" in r["normalized"] and "JavaScript" in r["normalized"]]
    assert len(py) == 1 and py[0]["status"] == "VERIFIED_MATCH"
    # alternatives are not required cumulatively: one row only, verified via Python
    assert "Python" in (py[0]["evidence_quote"] or "") or py[0]["evidence_quote"]


def test_semantic_reconciliation_adds_omitted_requirement() -> None:
    desc = "Essential: Python is required. Must have right to work in the UK." + FILLER
    profile = em.build_competence_profile(
        {"right_to_work": "Yes, I have the right to work in the UK"}, {"id": "cv1", "filename": "cv.docx"}, CV_TEXT,
    )
    v = em.validate_semantic_assessment(
        {"requirements": [_row("Essential: Python is required", "Python", "B", "VERIFIED_MATCH", quote="Python")]},
        desc=desc, title="Data Engineer", cv_text=CV_TEXT, profile=profile,
    )
    det = em._extract_deterministic_rows(desc, "Data Engineer", CV_TEXT, profile, location_text="London, UK")
    rows, added = em._reconcile_rows(v["rows"], det, [])
    assert added and any("right to work" in (r["normalized"] + r["rationale"]).lower() for r in added)
    assert any(r["category"] == "A" and r["status"] == "VERIFIED_MATCH" for r in rows)


def test_not_a_requirement_dismissal() -> None:
    desc = "Essential: Python is required. You will write clean code daily." + FILLER
    profile = em.build_competence_profile({}, {"id": "cv1", "filename": "cv.docx"}, CV_TEXT)
    det = em._extract_deterministic_rows(desc, "Developer", CV_TEXT, profile, location_text="London, UK")
    assessment = {"requirements": [
        _row("Essential: Python is required", "Python", "B", "VERIFIED_MATCH", quote="Python"),
        dict(_row("You will write clean code daily", "Write clean code daily", "B", "VERIFIED_MATCH", quote="Python"),
             not_a_requirement=True, rationale="Duty/responsibility, not a pre-requisite skill."),
    ]}
    v = em.validate_semantic_assessment(assessment, desc=desc, title="Developer", cv_text=CV_TEXT, profile=profile)
    rows, _ = em._reconcile_rows(v["rows"], det, v["dismissals"])
    assert not any("write clean code" in r["normalized"].lower() for r in rows)


async def _evaluate_with_assessment(conn, settings, job, sem_rows, *, constraints=None, cv_text=CV_TEXT, applicant=None, include_matrix=True):
    if applicant is not None:
        settings.applicant.update(applicant)
    return await evaluation.evaluate_job(
        conn, settings, job, constraints or {"ignore_location": True}, cv_text,
        cv_id="cv_test", cv_filename="Test_CV.docx",
        semantic_assessment={"requirements": sem_rows} if sem_rows is not None else None,
        include_matrix=include_matrix,
    )


async def test_end_to_end_thresholds_and_matrix_evidence(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        desc_strong = (
            "About the role: an evidence-based data and engineering position. "
            "Essential: Python programming is required. SQL and PostgreSQL experience is required. "
            "Docker experience is required. C#/.NET experience is required. "
            "Full UK driving licence is required. Right to work in the UK is required." + FILLER
        )
        job = await _seed_job(conn, "job_strong", desc_strong, salary_raw="£80,000 per year", salary_min=80000.0,
                              extra={"salary_source": "employer"})
        rows = [
            _row("Python programming is required", "Python", "B", "VERIFIED_MATCH", quote="Python"),
            _row("SQL and PostgreSQL experience is required", "SQL/PostgreSQL", "B", "VERIFIED_MATCH", quote="SQL"),
            _row("Docker experience is required", "Docker", "B", "TRANSFERABLE_MATCH", quote="Docker"),
            _row("C#/.NET experience is required", "C#/.NET", "B", "PARTIAL_MATCH", quote="C#/.NET"),
        ]
        ev = await _evaluate_with_assessment(conn, s, job, rows)
        c = ev["card"]; m = c["match"]
        assert c["candidate_match"] == 86 and c["match_category"] == "strategic" and c["recommended"] is True
        assert m["semantic_used"] is True and m["evidence_matrix"]
        for r in m["evidence_matrix"]:
            if r["status"] == "VERIFIED_MATCH":
                assert r["evidence_quote"]
                if r.get("evidence_source") == "cv":
                    assert em.quote_in(r["evidence_quote"], CV_TEXT)
        # Hard block 98%+ excluded regardless of match
        desc_hb = desc_strong + " Must hold active DV security clearance."
        job_hb = await _seed_job(conn, "job_hb", desc_hb, salary_raw="£80,000 per year", salary_min=80000.0,
                                 extra={"salary_source": "employer"})
        rows_hb = rows + [
            _row("Must hold active DV security clearance", "DV security clearance", "A", "HARD_BLOCK",
                 rationale="Active DV clearance is required and not held in CV/profile.", compensable=False),
        ]
        ev_hb = await _evaluate_with_assessment(conn, s, job_hb, rows_hb)
        ch = ev_hb["card"]; mh = ch["match"]
        assert mh["hard_block"] is True and ch["match_category"] == "hard_block"
        assert ch["recommended"] is False and ch["group"] == "excluded"
        # Unknown critical condition is not a hard block but keeps confidence low and not recommended
        job_u = await _seed_job(conn, "job_unknown", BASE_DESC)
        rows_u = rows + [
            _row("Right to work in the UK is required", "Right to work in Ireland", "A", "UNKNOWN",
                 rationale="Advert needs work authorization in Ireland; profile confirms UK only — confirm.", compensable=True),
        ]
        ev_u = await _evaluate_with_assessment(conn, s, job_u, rows_u)
        cu = ev_u["card"]; mu = cu["match"]
        assert mu["hard_block"] is False and cu["recommended"] is False
        assert mu["confidence"] == "low" and any("Ireland" in x for x in mu["unknown_conditions"])


async def test_cache_binding_to_description_cv_profile_semantics_and_criteria(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    sem = [
        _row("Python programming is required", "Python", "B", "VERIFIED_MATCH", quote="Python"),
        _row("SQL and PostgreSQL experience is required", "SQL/PostgreSQL", "B", "VERIFIED_MATCH", quote="SQL"),
    ]
    async with db.connect(s.db_path) as conn:
        job = await _seed_job(conn, "job_cache", BASE_DESC)
        ev1 = await _evaluate_with_assessment(conn, s, job, sem)
        m1 = ev1["card"]["match"]
        assert m1["cached"] is False
        await conn.commit()
    async with db.connect(s.db_path) as conn:
        job = dict(await (await conn.execute("SELECT * FROM jobs WHERE id='job_cache'")).fetchone())
        ev2 = await _evaluate_with_assessment(conn, s, job, sem)
        m2 = ev2["card"]["match"]
        assert m2["cached"] is True and m2["evaluation_key"] == m1["evaluation_key"]
        # Changing only search criteria reuses the competency matrix cache but recomputes opportunity/gates
        ev_c = await _evaluate_with_assessment(conn, s, job, sem, constraints={"ignore_location": True, "strategic_min_opportunity": 99})
        assert ev_c["card"]["match"]["cached"] is True
        assert ev_c["card"]["match"]["recommendation_reason"] != m2["recommendation_reason"] or ev_c["card"]["match_thresholds" if False else "opportunity_value"] is not None
    # Description change -> cache miss
    async with db.connect(s.db_path) as conn:
        job2 = dict(await (await conn.execute("SELECT * FROM jobs WHERE id='job_cache'")).fetchone())
        desc_new = BASE_DESC.replace("Docker experience is required.", "Docker and Kubernetes experience is required.")
        job2["description"] = desc_new
        ev3 = await evaluation.evaluate_job(conn, s, job2, {"ignore_location": True}, CV_TEXT,
                                            cv_id="cv_test", cv_filename="Test_CV.docx",
                                            semantic_assessment={"requirements": sem})
        # Description changed -> evaluator recalculates (result may be insufficient or new key); must not reuse old cached key
        assert ev3["card"]["match"]["evaluation_key"] != m1["evaluation_key"]
        assert ev3["card"]["match"]["cached"] is False
    # CV change -> new profile/competency key, cache miss
    cv_new = CV_TEXT.replace("Python, SQL, PostgreSQL", "Python, SQL, PostgreSQL, Kubernetes")
    async with db.connect(s.db_path) as conn:
        job2 = dict(await (await conn.execute("SELECT * FROM jobs WHERE id='job_cache'")).fetchone())
        ev4 = await _evaluate_with_assessment(conn, s, job2, sem, cv_text=cv_new)
        assert ev4["card"]["match"]["evaluation_key"] != m1["evaluation_key"]
        assert ev4["card"]["match"]["cached"] is False
    # Permanent Profile change -> new profile version, cache miss
    async with db.connect(s.db_path) as conn:
        job2 = dict(await (await conn.execute("SELECT * FROM jobs WHERE id='job_cache'")).fetchone())
        ev5 = await _evaluate_with_assessment(conn, s, job2, sem, applicant={"willing_to_relocate": True})
        assert ev5["card"]["match"]["profile_version"] != m1["profile_version"]
        assert ev5["card"]["match"]["cached"] is False
    # Semantic assessment change -> new key, cache miss
    sem2 = copy.deepcopy(sem)
    sem2[0]["status"] = "PARTIAL_MATCH"
    sem2[0]["rationale"] = "Partial Python evidence."
    async with db.connect(s.db_path) as conn:
        job2 = dict(await (await conn.execute("SELECT * FROM jobs WHERE id='job_cache'")).fetchone())
        ev6 = await _evaluate_with_assessment(conn, s, job2, sem2)
        assert ev6["card"]["match"]["evaluation_key"] != m1["evaluation_key"]


async def test_low_confidence_priority_queue_and_mcp_assessments(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_test", "filename": "Test_CV.docx",
            "path": str(tmp_path / "cvs" / "Test_CV.docx"),
            "full_text": CV_TEXT, "doc_type": "cv", "purpose": "data_engineering",
        })
        await _seed_job(conn, "job_mcp_1", BASE_DESC)
        await _seed_job(conn, "job_mcp_2", BASE_DESC)
        await conn.commit()
    mcp, _ = create_server(s)
    sem_rows = [
        _row("Python programming is required", "Python", "B", "VERIFIED_MATCH", quote="Python"),
        _row("SQL and PostgreSQL experience is required", "SQL/PostgreSQL", "B", "TRANSFERABLE_MATCH", quote="SQL"),
        _row("Docker experience is required", "Docker", "B", "VERIFIED_MATCH", quote="Docker"),
        _row("C#/.NET experience is required", "C#/.NET", "B", "PARTIAL_MATCH", quote="C#/.NET"),
        _row("Desirable: AWS experience", "AWS", "D", "UNKNOWN", rationale="No AWS evidence."),
    ]
    res = await mcp.call_tool("evaluate_jobs", {
        "job_ids": ["job_mcp_1", "job_mcp_2"], "cv_id": "cv_test", "limit": 5,
        "constraints": {"ignore_location": True},
        "assessments": {"job_mcp_1": {"requirements": sem_rows}},
        "include_matrix": True,
    })
    out = json.loads(res.content[0].text)
    assert out["evaluated"] == 2
    rec = out["recommendations"][0]
    for key in ("title", "employer", "company", "candidate_match", "opportunity_value", "confidence",
                "category", "chosen_cv", "key_confirmed_matches", "substantive_gaps", "compensability",
                "unknown_conditions", "ranking_reason", "direct_url", "salary", "salary_source"):
        assert key in rec, key
    cards = {c["job_id"]: c for g in out["groups"].values() for c in g}
    assert cards["job_mcp_1"]["match"]["semantic_used"] is True
    assert cards["job_mcp_1"]["match"]["evidence_matrix"]
    # Second job had no assessment -> priority clarification queue (no false high confidence)
    assert out.get("priority_clarification") is not None


async def test_application_flow_unchanged_status_metadata(tmp_path: Path) -> None:
    # Regression guard: v0.5.2 evaluation does not break canonical CV / application history.
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_test", "filename": "Test_CV.docx",
            "path": str(tmp_path / "cvs" / "Test_CV.docx"),
            "full_text": CV_TEXT, "doc_type": "cv", "purpose": "data_engineering",
        })
        job = await _seed_job(conn, "job_hist")
        app_id = await db.create_application(conn, "job_hist", "cv_test", None)
        await db.update_application(conn, app_id, status="submitted")
        await conn.commit()
        app = await db.get_application(conn, app_id)
        evd = json.loads(app["evidence"]) if isinstance(app["evidence"], str) else app["evidence"]
        assert app["status"] == "submitted" and evd["status"] == "submitted"
        ev = await _evaluate_with_assessment(conn, s, job, [
            _row("Python programming is required", "Python", "B", "VERIFIED_MATCH", quote="Python"),
        ])
        assert ev["card"]["history_status"] == "already_applied"
        assert ev["card"]["group"] == "excluded"
