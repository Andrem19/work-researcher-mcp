"""v0.5.5 uncertainty & Candidate Match accuracy regressions:
partial descriptions, language levels, HND equivalence, entry-level
certificates, transferable competences and mobility constraints."""
from __future__ import annotations

import json
from pathlib import Path

from work_researcher import evaluation
from work_researcher import evidence_match as em
from work_researcher import persistence as db
from work_researcher.config import load_settings

CV_TEXT = (
    "Test Candidate\nBSc in Geology - Test University (2016)\n"
    "PROFILE\nPython, SQL, PostgreSQL, Excel, Git. Full UK driving licence. "
    "Unrestricted right to work in the UK. English - working proficiency (B2). "
    "Available for UK and international assignments, offshore and rotational work schedules.\n"
    "EXPERIENCE | Geotechnical Data Engineer | Test Data Ltd\n"
    "Built Python/SQL data pipelines, validation and Excel reports. "
    "8 years ground investigation, borehole logging, soil sampling and technical reporting.\n"
    "LANGUAGES\nEnglish - working proficiency (B2) | Polish - native\n"
)
FILLER = (
    " The role sits within a supportive professional team delivering projects across the region "
    "with clear processes, documented records and reliable delivery for clients and stakeholders."
)


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[general]\ndata_dir = "{(tmp_path / "data").as_posix()}"\n'
        f'cv_dir = "{(tmp_path / "cvs").as_posix()}"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n'
        'home_postcode = "FY2 9JF"\nmax_commute_miles = 50\ndaily_commute_miles = 25\n'
        'occasional_commute_miles = 50\nwilling_to_relocate = false\n'
        'right_to_work = "Yes, I have the right to work in the UK"\n'
        '[evaluation]\nexcellent_match = 95\nstrong_match = 90\nstrategic_min_match = 80\n'
        'strategic_min_opportunity = 85\nlow_match_threshold = 80\n'
        '[browser]\nheadless = true\nchannel = "msedge"\ndefault_timeout_ms = 8000\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir.mkdir(parents=True, exist_ok=True)
    s.cv_dir.mkdir(parents=True, exist_ok=True)
    s.db_path = s.data_dir / "v055_unc.db"
    return s


async def _seed_cv(conn) -> None:
    await db.upsert_cv(conn, {
        "id": "cv_test", "filename": "Test_Candidate_CV.docx",
        "path": "cvs/Test_Candidate_CV.docx", "full_text": CV_TEXT,
        "doc_type": "cv", "purpose": "engineering_geology",
    })
    await conn.commit()


async def _seed_job(conn, jid: str, desc: str, *, title: str = "Graduate Geologist",
                    location: str = "Blackpool", salary_raw: str | None = None,
                    salary_min: float | None = None, extra: dict | None = None) -> dict:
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
            title, "Test Employer Ltd", location, salary_raw, salary_min, None, "year",
            None, desc, now, now, 53.8175, -3.0357, json.dumps(ex),
        ),
    )
    await conn.commit()
    return dict(await (await conn.execute("SELECT * FROM jobs WHERE id=?", (jid,))).fetchone())


async def _eval(s, job, constraints=None):
    async with db.connect(s.db_path) as conn:
        ev = await evaluation.evaluate_job(
            conn, s, job, constraints or {}, CV_TEXT,
            cv_id="cv_test", cv_filename="Test_Candidate_CV.docx",
        )
    return ev["card"]


async def test_partial_description_returns_preliminary_range_not_final_score(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    desc = (
        "SLB is seeking a motivated and safety-focused MWD Field Specialist to join our Calgary team. "
        "In this role, you will be responsible for ensuring safe, efficient, and reliable service "
        "delivery of Measurement While Drilling (MWD) operations. You will support field operations, "
        "execute services according to company standards, manage operational risks, and work closely "
        "with customers."
    )
    async with db.connect(s.db_path) as conn:
        job = await _seed_job(conn, "job_partial_mwd", desc, title="MWD Specialist",
                              location="Calgary, Canada")
    card = await _eval(s, job)
    m = card["match"]
    assert m["description_status"] == "partial"
    assert m["match_status"] in ("preliminary_match", "insufficient_evidence")
    assert card["candidate_match"] is None and card["candidate_match_exact"] is None
    assert m["candidate_match"] is None and m["candidate_match_exact"] is None
    assert m["confidence"] == "low"
    if m["match_status"] == "preliminary_match":
        rng = m["preliminary_match_range"]
        assert len(rng) == 2 and 0 <= rng[0] < rng[1] <= 100
    assert m["missing_information"]
    assert card["match_category"] in ("preliminary_match", "insufficient_evidence")
    assert card["recommended"] is False
    assert m.get("verification_required") is True
    checks = {c["step"] for c in m["verification"]["checks"]}
    assert checks == {
        "full_job_description", "official_source", "requirements_not_lost", "cache_freshness",
        "duties_vs_prerequisites", "alternative_qualification", "compensable_deficiency",
    }
    assert card["practical_group"] == "promising_verification_required"

    # Bounded attempts: when already attempted twice, stop retrying.
    async with db.connect(s.db_path) as conn:
        await conn.execute(
            "UPDATE jobs SET extra=json_set(extra, '$.description_fetch_attempts', 2) WHERE id=?",
            ("job_partial_mwd",),
        )
        await conn.commit()
        job2 = dict(await (await conn.execute(
            "SELECT * FROM jobs WHERE id='job_partial_mwd'"
        )).fetchone())
    card2 = await _eval(s, job2)
    assert card2["match"]["verification"]["fetch_attempts"] == 2
    assert "Do not retry" in card2["match"]["verification"]["next_action"]


def test_language_advanced_english_vs_formal_cefr() -> None:
    profile = em.build_competence_profile(
        {"right_to_work": "Yes, I have the right to work in the UK"},
        {"id": "cv1", "filename": "cv.docx"}, CV_TEXT,
    )
    vague = em._match_language_unit("Essential: Advanced English", profile, category="A")
    assert vague and vague[0]["status"] == "UNKNOWN" and vague[0]["compensable"] is True
    assert all(r["status"] != "HARD_BLOCK" for r in vague)
    fluent = em._match_language_unit("Fluent English required", profile, category="A")
    assert fluent and fluent[0]["status"] == "UNKNOWN"
    formal = em._match_language_unit("Essential: English C1 (CEFR)", profile, category="A")
    assert formal and formal[0]["status"] == "HARD_BLOCK" and formal[0]["category"] == "A"
    working = em._match_language_unit("Professional working proficiency in English", profile, category="A")
    assert working and working[0]["status"] == "VERIFIED_MATCH"


def test_hnd_engineering_or_equivalent_stays_conditional(tmp_path: Path) -> None:
    profile = em.build_competence_profile(
        {"right_to_work": "Yes, I have the right to work in the UK"},
        {"id": "cv1", "filename": "cv.docx"}, CV_TEXT,
    )
    rows = em._extract_deterministic_rows(
        "Experiences and Exposures: HND (Higher National Diploma) in engineering or equivalent. "
        "Fresh graduates are welcome to apply." + FILLER,
        "Field Specialist Trainee", CV_TEXT, profile, location_text="Abidjan, Ivory Coast",
    )
    deg_rows = [r for r in rows if "hnd" in r.get("normalized", "").lower()
                or "diploma" in r.get("normalized", "").lower()]
    assert deg_rows
    row = deg_rows[0]
    assert row["status"] == "PARTIAL_MATCH"
    assert row["compensable"] is True
    assert row["status"] != "VERIFIED_MATCH" and row["status"] != "HARD_BLOCK"
    assert "conditional" in row["compensability"].lower() or "confirm" in row["rationale"].lower()
    # A strict Engineering degree (no "or equivalent") remains a Hard Block for A category.
    strict = em._degree_row("Bachelor's or Master's degree in Engineering", profile)
    assert strict["status"] == "HARD_BLOCK" and strict["category"] == "A"


async def test_entry_level_mwd_certificates_and_transferable_limits(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    desc = (
        "Under strict supervision, provides on-site supervision of the Measurement-While-Drilling (MWD) process, "
        "including tool preparations, data acquisition, log generation and Quality Control (QC) and delivery of services. "
        "Responsibilities are to learn the job role for the LWD service line. Serves as third person in a subordinate role. "
        "Performs assignments requiring knowledge and application of basic engineering and measurement while drilling principles. "
        "Maintains equipment inventory, computer database for ongoing jobs, job ticket, daily reporting and end-of-well reports. "
        "Qualifications: high school diploma or equivalent and no previous experience; Bachelor's degree in a STEM discipline preferred; "
        "must possess relevant on and offshore safety certificates; ability to read and interpret formation well logs and directional survey information. "
        "This is the entry level position for the LWD/MWD job family and a field position. Requisition 210390 (experience level entry)."
    )
    async with db.connect(s.db_path) as conn:
        await _seed_cv(conn)
        job = await _seed_job(conn, "job_entry_mwd", desc,
                              title="Associate Field Professional - MWD",
                              location="Nisku, Alberta, Canada",
                              extra={"work_mode": "field", "work_mode_source": "observed_payload"})
    card = await _eval(s, job)
    m = card["match"]
    assert card["hard_block"] is False
    assert m["match_status"] == "evaluated"
    assert 70 <= (card["candidate_match"] or 0) <= 85
    assert not any("hard block" in str(x).lower() for x in (m.get("hard_block_reasons") or []))

    # Semantic over-claim: safety certificate claimed as HARD_BLOCK with unknown/obtainable
    # timing must be downgraded, never a Hard Block.
    assessment = {"requirements": [
        {"original_text": "Bachelor's degree in a STEM discipline preferred",
         "normalized": "STEM degree preferred", "category": "D", "status": "VERIFIED_MATCH",
         "evidence_quote": "BSc in Geology - Test University (2016)", "evidence_source": "cv",
         "rationale": "STEM science degree."},
        {"original_text": "must possess relevant on and offshore safety certificates",
         "normalized": "On and offshore safety certificates", "category": "A", "status": "HARD_BLOCK",
         "rationale": "Candidate does not yet hold the certificates.", "compensable": False},
        {"original_text": "ability to read and interpret formation well logs and directional survey information",
         "normalized": "Interpret formation well logs", "category": "B", "status": "UNKNOWN",
         "rationale": "Not evidenced directly."},
    ]}
    async with db.connect(s.db_path) as conn:
        ev = await evaluation.evaluate_job(
            conn, s, job, {}, CV_TEXT, cv_id="cv_test",
            cv_filename="Test_Candidate_CV.docx", semantic_assessment=assessment,
        )
    m2 = ev["card"]["match"]
    assert m2["hard_block"] is False
    cert_rows = [r for r in m2["evidence_matrix"] if "safety certificate" in (r["requirement"] or "").lower()]
    assert cert_rows and all(r["status"] != "HARD_BLOCK" for r in cert_rows)

    # Explicit MWD experience / mud logging experience must not be marked VERIFIED
    # from unrelated geotechnical/data experience.
    profile = em.build_competence_profile(
        {"right_to_work": "Yes, I have the right to work in the UK"},
        {"id": "cv1", "filename": "cv.docx"}, CV_TEXT,
    )
    for req in (
        "Essential: 3+ years of MWD/LWD operations experience required.",
        "Essential: 2 years mud logging experience required.",
    ):
        rows = em._extract_deterministic_rows(req + FILLER, "MWD Field Specialist", CV_TEXT, profile)
        assert rows
        assert not any(r["status"] == "VERIFIED_MATCH" for r in rows)


async def test_mobility_constraints_rotational_and_international(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        await _seed_cv(conn)
        rot = await _seed_job(
            conn, "job_rot",
            "Offshore Geotechnical Engineer on a 28/28 rotation. Seabed investigation, soil "
            "logging and factual reporting. Essential: BSc in Geology." + FILLER,
            title="Offshore Geotechnical Engineer", location="Aberdeen, UK",
            extra={"work_mode": "offshore", "work_mode_source": "observed_payload",
                   "rotation_pattern": "rotation"},
        )
        intl = await _seed_job(
            conn, "job_intl_onsite",
            "Graduate Project Engineer based in Perth, Australia. Support subsea and ROV "
            "projects, project documentation and offshore readiness. Essential: BSc in Geology." + FILLER,
            title="Graduate Project Engineer", location="Perth, Australia",
            extra={"work_mode": "on_site", "work_mode_source": "observed_payload"},
        )
        aus_rtw = await _seed_job(
            conn, "job_aus_rtw",
            "Graduate Geologist in Perth, Australia. Essential: Right to work in Australia "
            "required; BSc in Geology required." + FILLER,
            title="Graduate Geologist", location="Perth, Australia",
        )
        remote = await _seed_job(
            conn, "job_remote_abroad",
            "Remote Data Analyst. Essential: Python and SQL required." + FILLER,
            title="Remote Data Analyst", location="New York, USA",
            extra={"work_mode": "remote", "work_mode_source": "observed_payload"},
        )
    cons_any = {"mandatory": {"location_policy": "any", "willing_to_relocate": False}}
    c_rot = await _eval(s, rot, cons_any)
    loc_rot = next(g for g in c_rot["gates"] if g["gate"] == "location_commute")
    assert loc_rot["status"] == "verified_match"
    assert "offshore" in loc_rot["reason"].lower() or "rotational" in loc_rot["reason"].lower()

    c_intl = await _eval(s, intl, cons_any)
    loc_intl = next(g for g in c_intl["gates"] if g["gate"] == "location_commute")
    assert loc_intl["status"] == "unknown"  # never a false Blackpool commute mismatch
    assert "relocation" in loc_intl["reason"].lower() or "international" in loc_intl["reason"].lower()
    assert c_intl["group"] != "excluded"

    c_aus = await _eval(s, aus_rtw, cons_any)
    rtw_gate = next((g for g in c_aus["gates"] if g["gate"] == "requirements"), {})
    assert rtw_gate.get("status") != "verified_match"  # UK right to work not valid in Australia
    assert c_aus["hard_block"] is False

    c_rem = await _eval(s, remote, cons_any)
    loc_rem = next(g for g in c_rem["gates"] if g["gate"] == "location_commute")
    assert loc_rem["status"] == "verified_match"
