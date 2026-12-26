"""v0.5.13 Candidate Match controls: owner conditions, gates, evidence hygiene.

These tests use synthetic minimal adverts that reproduce the exact control
wording from the stabilization goal (worker names are deliberately generic;
all scenarios are deterministic and isolated in temporary databases).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from work_researcher import evaluation, evidence_match as em, geo, persistence as db
from work_researcher.config import load_settings
from work_researcher.textutils import now_iso

FILLER = (
    " You will join a supportive professional team delivering projects across the region with "
    "structured mentoring, technical development and long-term career opportunities in a growing "
    "organisation serving clients across multiple sectors and locations."
)

GEO_CV = (
    "Test Candidate\n"
    "2016 EDUCATION | BSc in Geology | Test University (Ecctis UK Bachelor Honours Level 6).\n"
    "Jun 2026–Present EXPERIENCE | Geologist / Site Lead | DYL Geotechnical, United Kingdom • "
    "Lead ground investigation site operations including boreholes, trial pits, groundwater monitoring, "
    "logging to BS 5930, sampling and factual reports. Full UK driving licence. Right to work in the UK.\n"
    "Mar 2014–Mar 2019 EXPERIENCE | Geological Engineer | GRI, Kyiv • "
    "Ground investigation, trial pits, contaminated land, slope stability and factual reporting.\n"
    "Python, SQL, Excel, ground investigation, borehole logging, soil and rock description."
)

DATA_CV = (
    "Test Candidate\n"
    "2026–Present EDUCATION | MSc Computer Science with Data Analytics | Test University - in progress.\n"
    "2016 EDUCATION | BSc Geological Survey & Exploration of Mineral Deposits | Test University.\n"
    "Jun 2026–Present EXPERIENCE | Geotechnical Data Engineer | DYL Geotechnical • "
    "Built reproducible Python/SQL workflows, data validation and dashboards in Excel and Power BI.\n"
    "2023–2025 EXPERIENCE | Data Research & Software Engineer | CharBT • "
    "Built backend/data services, REST APIs, automation and data-backed applications.\n"
    "2019–2023 EXPERIENCE | Freelance Software Engineer | Independent Projects • "
    "Python APIs, SQL databases and automated tests.\n"
    "Skills: Python, SQL, PostgreSQL, Excel, Power BI, Git, REST APIs. Full UK right to work."
)


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    data_dir = tmp_path / "data"
    cv_dir = tmp_path / "cvs"
    cfg.write_text(
        "[general]\n"
        f'data_dir = "{data_dir.as_posix()}"\ncv_dir = "{cv_dir.as_posix()}"\n'
        "[applicant]\n"
        'full_name = "Test Candidate"\nhome_location = "Blackpool"\nhome_postcode = "FY2 9JF"\n'
        "home_lat = 53.8175\nhome_lon = -3.0357\n"
        "max_commute_miles = 50\ndaily_commute_miles = 25\noccasional_commute_miles = 50\n"
        "right_to_work = \"Yes, I have the right to work in the UK\"\nowns_car = true\n"
        "willing_to_relocate = false\nfield_min_salary = 35000\nfield_requires_expenses = true\n"
        "available_night_shifts = false\navailable_weekends = true\nwilling_to_travel = true\n"
        "[evaluation]\nexcellent_match = 95\nstrong_match = 90\nstrategic_min_match = 80\n"
        "strategic_min_opportunity = 85\nlow_match_threshold = 80\n",
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir = data_dir
    s.cv_dir = cv_dir
    s.db_path = data_dir / "work_researcher.db"
    s.applicant["available_night_shifts"] = False
    s.applicant["available_weekends"] = True
    s.applicant["willing_to_travel"] = True
    return s


async def _seed_job(
    conn, jid: str, desc: str, *, title: str = "Graduate Analyst",
    company: str = "Test Employer Ltd", location: str = "Blackpool",
    salary_raw: str | None = "£36,000 per year", salary_min: float | None = 36000.0,
    salary_max: float | None = None, salary_period: str | None = "year",
    lat: float = 53.8175, lon: float = -3.0357, extra: dict | None = None,
) -> dict:
    now = now_iso()
    ex = {
        "latitude": lat, "longitude": lon,
        "vacancy_closed": False, "closed_checked_at": now,
        "salary_source": "employer" if salary_raw else "unknown",
    }
    if extra:
        ex.update(extra)
    await conn.execute(
        """INSERT OR REPLACE INTO jobs (id, content_hash, first_seen, last_seen, source, source_job_id,
               url, apply_url, title, company, location_text, salary_raw, salary_min,
               salary_max, salary_period, work_from_home, description, posted_at, fetched_at,
               latitude, longitude, extra)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            jid, jid[-16:], now, now, "reed", jid,
            f"https://example.test/jobs/{jid}", f"https://example.test/jobs/{jid}",
            title, company, location, salary_raw, salary_min, salary_max,
            salary_period, None, desc + FILLER, now, now, lat, lon, json.dumps(ex),
        ),
    )
    row = await conn.execute("SELECT * FROM jobs WHERE id=?", (jid,))
    return dict(await row.fetchone())


def _row(original: str, normalized: str, category: str, status: str, *,
         quote: str | None = None, source: str = "cv", rationale: str = "Assessed from advert and CV.",
         compensable: bool | None = None) -> dict:
    if compensable is None:
        compensable = status in ("VERIFIED_MATCH", "TRANSFERABLE_MATCH", "PARTIAL_MATCH", "LEARNABLE_GAP")
    return {
        "original_text": original, "normalized": normalized, "category": category,
        "status": status, "evidence_quote": quote, "evidence_source": source,
        "rationale": rationale, "compensable": compensable,
    }


async def _eval(conn, settings, job, *, constraints=None, cv_text=GEO_CV, sem=None, include_matrix=True):
    return await evaluation.evaluate_job(
        conn, settings, job, constraints if constraints is not None else {"ignore_location": True},
        cv_text, cv_id="cv_test", cv_filename="Test_CV.docx",
        semantic_assessment=sem, include_matrix=include_matrix,
    )


@pytest.mark.asyncio
async def test_aecom_night_shift_refusal_hard_blocks_despite_rotation_cv(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    rotation_cv = (
        "Test Candidate\nBSc in Geology\n"
        "Available for UK and international assignments, offshore and onshore fieldwork, "
        "and rotational work schedules. Willing to work weekends. Ground investigation reporting.\n"
    )
    desc_trainee = (
        "Trainee Engineering Geologist. A significant element of the works will be associated with "
        "UK infrastructure projects and will require frequent travel throughout the UK with regular periods "
        "away from home, often working night shifts both during the week and at weekends in all weathers. "
        "Willingness to work unsociable hours including night shifts and weekends. "
        "Essential: BSc in Geology. Full UK driving licence. Ground investigation reporting experience. "
        "Salary £30,000 per year."
    )
    desc_grad = (
        "Trainee/Graduate Engineering Geologist. Have willingness to work away from home, including "
        "night/weekend working, and in all weathers to support project requirements. "
        "Flexible and willing to travel throughout the UK and, where required, overseas. "
        "Essential: Bachelor's or Master's degree in Geology. Full UK driving licence. "
        "Salary £30,000 per year."
    )
    async with db.connect(s.db_path) as conn:
        j1 = await _seed_job(conn, "job_night_trainee", desc_trainee, title="Trainee Engineering Geologist")
        j2 = await _seed_job(conn, "job_night_grad", desc_grad, title="Graduate Engineering Geologist")
        sem = {"requirements": [
            _row("Willingness to work unsociable hours including night shifts and weekends",
                 "Willingness to work unsociable hours including night shifts and weekends",
                 "A", "VERIFIED_MATCH",
                 quote="Available for UK and international assignments, offshore and onshore fieldwork, and rotational work schedules.",
                 rationale="CV says rotational schedules are accepted."),
            _row("Essential: BSc in Geology", "BSc in Geology", "A", "VERIFIED_MATCH", quote="BSc in Geology"),
            _row("Ground investigation reporting experience", "Ground investigation reporting", "B", "VERIFIED_MATCH",
                 quote="Ground investigation reporting"),
        ]}
        ev1 = await _eval(conn, s, j1, cv_text=rotation_cv, sem=sem)
        ev2 = await _eval(conn, s, j2, cv_text=rotation_cv, sem={"requirements": [
            _row("Have willingness to work away from home, including night/weekend working, and in all weathers to support project requirements.",
                 "Willingness to work away from home including night/weekend working",
                 "A", "VERIFIED_MATCH",
                 quote="Available for UK and international assignments, offshore and onshore fieldwork, and rotational work schedules.",
                 rationale="CV says rotational schedules are accepted."),
            _row("Flexible and willing to travel throughout the UK and, where required, overseas.",
                 "Willingness to travel throughout the UK and overseas", "A", "VERIFIED_MATCH",
                 quote="Available for UK and international assignments, offshore and onshore fieldwork, and rotational work schedules."),
            _row("Essential: Bachelor's or Master's degree in Geology", "Bachelor's or Master's degree in Geology",
                 "A", "VERIFIED_MATCH", quote="BSc in Geology"),
        ]})
        # Deterministic-only path must also capture the explicit night condition.
        ev1_det = await _eval(conn, s, j1, cv_text=rotation_cv, sem=None)
        for ev in (ev1, ev2, ev1_det):
            c = ev["card"]
            assert c["hard_block"] is True, c["gates"]
            assert c["match_status"] == "hard_block" and c["recommended"] is False
            assert c["group"] == "excluded"
            assert any("night" in str(x).lower() for x in c["match"]["hard_block_reasons"])
        night_rows = [r for r in ev1["card"]["match"]["evidence_matrix"]
                      if "night" in str(r.get("requirement", "")).lower()]
        # Trainee has two night mentions in the advert; they must collapse to one condition.
        assert len(night_rows) == 1
        assert all(r["status"] != "VERIFIED_MATCH" for r in night_rows)
        night_cond = next(c for c in ev1["card"]["match"]["conditions"] if "night" in c["requirement"].lower())
        assert night_cond["status"] == "HARD_BLOCK"
        assert "owner-confirmed" in night_cond["reason"].lower()
        assert "refus" in night_cond["reason"].lower()


@pytest.mark.asyncio
async def test_jba_three_office_days_in_skipton_exceeds_far_limit(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    desc = (
        "Natural Hazards Analyst. We support hybrid working which provides greater flexibility. "
        "You will need to be in the Skipton office a minimum of 3 days a week. "
        "Essential attributes: Degree in a relevant scientific discipline with a strong numerical component; "
        "Experience with Python is required; strong analytical skills. Salary £38,000 per year."
    )
    async with db.connect(s.db_path) as conn:
        job = await _seed_job(
            conn, "job_jba_three_days", desc, title="Natural Hazards Analyst",
            location="Skipton BD23 3FD (hybrid)", company="Risk Analytics Ltd",
            lat=53.9614, lon=-2.0189, salary_raw="£38,000 per year", salary_min=38000.0,
        )
        ev = await _eval(
            conn, s, job, cv_text=GEO_CV,
            constraints={
                "mandatory": {
                    "home_location": "Blackpool", "home_lat": 53.8175, "home_lon": -3.0357,
                },
                "preferences": {"max_office_days_far": 2},
            },
        )
        c = ev["card"]
        assert c["office_days_per_week"] == 3
        loc = next(g for g in c["gates"] if g["gate"] == "location_commute")
        assert loc["status"] == "verified_fail"
        assert "exceeding the accepted 2 office days" in loc["reason"]
        assert c["group"] == "excluded" and c["recommended"] is False
        assert "exceeding" in " ".join(c["excluded_reasons"]).lower()


@pytest.mark.asyncio
async def test_central_alliance_salary_conflict_and_expenses_are_not_proven(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    desc = (
        "Ground Investigation Engineers - direct employer. This role is largely a site based, outdoors "
        "role and will involve frequent overnight stays away. Travel throughout the UK (with working away "
        "from home required ~80% of time), remainder of time working out of the Wakefield Office "
        "(20% of role). Essential requirements: BSc in Geology or Civil Engineering; previous UK ground "
        "investigation site experience is essential; 3+ years of relevant experience; full UK driving licence. "
        "Your new benefits will include: Salary Up to £35,000 depending on experience Overtime Contributory "
        "Private Pension Scheme Company van provided for site work. Pay: £30,000.00-£40,000.00 per year."
    )
    desc_cap_only = desc.replace(" Pay: £30,000.00-£40,000.00 per year.", "")
    cons = {
        "ignore_location": True,
        "field_min_salary": 35000, "field_strict_gt": True, "field_requires_expenses": True,
    }
    async with db.connect(s.db_path) as conn:
        j1 = await _seed_job(
            conn, "job_central_conflict", desc, title="Ground Investigation Engineers",
            location="Normanton", company="Ground Investigation Group",
            salary_raw="£30,000 - £40,000 per year", salary_min=30000.0, salary_max=40000.0,
        )
        j2 = await _seed_job(
            conn, "job_central_cap", desc_cap_only, title="Ground Investigation Engineers",
            location="Normanton", company="Ground Investigation Group",
            salary_raw="£30,000 - £40,000 per year", salary_min=30000.0, salary_max=40000.0,
        )
        ev1 = await _eval(conn, s, j1, constraints=cons)
        ev2 = await _eval(conn, s, j2, constraints=cons)
        for ev in (ev1, ev2):
            c = ev["card"]
            assert c["salary_conflict"] is not None
            assert c["salary_conflict"]["kind"] in ("salary_description", "salary_description_cap")
            assert c["recommended"] is False and c["group"] != "suitable_now"
            assert c["expenses_paid"] is not True
            fs = next(g for g in c["gates"] if g["gate"] == "field_salary")
            fe = next(g for g in c["gates"] if g["gate"] == "field_expenses")
            assert fs["status"] == "unknown"
            assert fe["status"] == "unknown"
        assert ev1["card"]["salary_conflict"]["kind"] == "salary_description"
        assert ev2["card"]["salary_conflict"]["kind"] == "salary_description_cap"
        # Company van and overtime never count as paid travel expenses.
        assert evaluation._expenses_status(desc)["status"] is not True
        assert evaluation._expenses_status(
            "Salary £40,000. Overtime. Company van provided for site work, no expenses paid."
        )["status"] is False


@pytest.mark.asyncio
async def test_hugh_baird_enhanced_dbs_check_is_not_an_active_clearance_hard_block(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    desc = (
        "Business Intelligence & Systems Developer. Hugh Baird College Main Campus, Bootle. "
        "Full-Time, Permanent. Please be aware that this role requires full-time attendance on site at "
        "Hugh Baird College, with no remote working arrangements available. "
        "Essential: Degree-level qualification or equivalent in an IT-related discipline, or relevant "
        "professional experience. Experience in SQL querying, data extraction and report development. "
        "Experience using SQL Server Reporting Services (SSRS) and Power BI. "
        "This role requires an Enhanced DBS check, and applicants must disclose any convictions, cautions, "
        "reprimands, or final warnings in accordance with current guidelines."
    )
    sem = {"requirements": [
        _row("Please be aware that this role requires full-time attendance on site at Hugh Baird College, with no remote working arrangements available",
             "Full-time on-site attendance (no remote)", "A", "CONFIRMED_GAP",
             rationale="Candidate cannot attend full time on site; no remote working is available.", compensable=False),
        _row("Essential: Degree-level qualification or equivalent in an IT-related discipline, or relevant professional experience",
             "Degree in IT-related discipline OR relevant professional experience", "A", "VERIFIED_MATCH",
             quote="BSc Geological Survey & Exploration of Mineral Deposits"),
        _row("Experience in SQL querying, data extraction and report development",
             "SQL querying and report development", "B", "VERIFIED_MATCH", quote="SQL"),
    ]}
    async with db.connect(s.db_path) as conn:
        job = await _seed_job(
            conn, "job_hugh_dbs", desc, title="Business Intelligence & Systems Developer",
            location="Liverpool L20 7EW", company="College Employer",
            salary_raw="£35,020 a year", salary_min=35020.0, lat=53.45, lon=-2.99,
        )
        ev = await _eval(conn, s, job, cv_text=DATA_CV, sem=sem)
        c = ev["card"]
        assert c["hard_block"] is True and c["recommended"] is False and c["group"] == "excluded"
        reasons = " ".join(c["match"]["hard_block_reasons"]).lower()
        assert "full-time" in reasons or "on-site" in reasons
        assert "dbs" not in reasons and "security clearance" not in reasons
        dbs_rows = [r for r in c["match"]["evidence_matrix"] if "dbs" in r["requirement"].lower()]
        assert dbs_rows and all(r["status"] != "HARD_BLOCK" for r in dbs_rows)
        # Deterministic-only path must not invent an active-clearance Hard Block either.
        ev_det = await _eval(conn, s, job, cv_text=DATA_CV, sem=None)
        assert not any("dbs" in str(x).lower() for x in ev_det["card"]["match"]["hard_block_reasons"])

        # Reverse control: explicitly mandatory, already-held active DBS IS a Hard Block.
        reverse_desc = (
            "Business Intelligence Developer. Essential: Must hold an active Enhanced DBS certificate "
            "before applying. Experience in SQL and Python is required. Salary £35,000 per year."
        )
        job2 = await _seed_job(conn, "job_hugh_dbs_active", reverse_desc,
                               title="Business Intelligence Developer", location="Liverpool")
        prof = em.build_competence_profile(s.applicant, {"id": "cv_test", "filename": "cv.docx"}, DATA_CV)
        rows = em._extract_deterministic_rows(
            evaluation.clean_description(job2["description"]), job2["title"], DATA_CV, prof,
            location_text=job2["location_text"],
        )
        active = [r for r in rows if "dbs" in (r.get("normalized") or "").lower()]
        assert active and active[0]["category"] == "A" and active[0]["status"] == "HARD_BLOCK"
        sc = em._score_rows(rows, em._description_info(job2["description"], job2["title"], "", "reed", True))
        assert sc["hard_block"] is True
        ev_rev = await _eval(conn, s, job2, cv_text=DATA_CV, sem=None)
        assert ev_rev["card"]["recommended"] is False
        assert any("dbs" in str(x).lower() for x in ev_rev["card"]["match"]["hard_block_reasons"])


@pytest.mark.asyncio
async def test_tradebe_fragment_negative_years_and_desirable_classification(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    desc = (
        "Junior Insight Analyst. What will you do? Turn data into insights, prepare reports and maintain "
        "data quality in our CRM and reporting systems. You don't need years of experience to succeed in "
        "this role. We're looking for someone who can demonstrate: A degree, or be working towards a degree, "
        "in Business, Data Analytics, Operations, Environmental Science or a related subject. Good working "
        "knowledge of Microsoft Excel, with confidence handling and analysing data. Strong numerical skills "
        "and the ability to interpret information, identify trends and draw meaningful conclusions. Excellent "
        "attention to detail. Good organisational skills and the ability to manage multiple tasks. Strong "
        "communication skills. The ability to handle confidential business information responsibly. "
        "It would also be great if you have: Some experience in an analytical, reporting, administrative or "
        "business support role, although this isn't essential. Familiarity with Power BI, CRM systems such "
        "as SAP Cloud, or other reporting tools. Experience gained through internships, placements or "
        "relevant professional certifications."
    )
    sem = {"requirements": [
        _row("A degree, or be working towards a degree, in Business, Data Analytics, Operations, Environmental Science or a related subject",
             "Degree (or working towards) in Business/Data Analytics/Operations/Environmental Science or related",
             "A", "VERIFIED_MATCH", quote="Postgraduate MSc Computer Science with Data Analytics student"),
        _row("Good working knowledge of Microsoft Excel, with confidence handling and analysing data",
             "MS Excel and data analysis", "B", "VERIFIED_MATCH", quote="Excel"),
        _row("Strong numerical skills and the ability to interpret information, identify trends and draw meaningful conclusions",
             "Numerical skills and trend interpretation", "B", "VERIFIED_MATCH", quote="SQL"),
        _row("It would also be great if you have: Some experience in an analytical, reporting, administrative or business support role, although this isn't essential",
             "Some experience in analytical/reporting/admin/business support role (not essential)",
             "D", "VERIFIED_MATCH", quote="data validation"),
        _row("Familiarity with Power BI, CRM systems such as SAP Cloud, or other reporting tools",
             "Power BI / CRM / reporting tools (desirable)", "D", "LEARNABLE_GAP"),
        _row("You don't need years of experience to succeed in this role",
             "No years of experience needed (entry-level)", "D", "UNKNOWN"),
        _row("Familiarity with", "Familiarity", "B", "UNKNOWN", rationale="bad fragment from model"),
    ]}
    async with db.connect(s.db_path) as conn:
        job = await _seed_job(
            conn, "job_tradebe", desc, title="Junior Insight Analyst",
            location="Warrington, Cheshire", company="Environmental Services Group",
            salary_raw="£30,000 - £37,000 per year", salary_min=30000.0, salary_max=37000.0,
            lat=53.39, lon=-2.59,
        )
        ev = await _eval(conn, s, job, cv_text=DATA_CV, sem=sem, include_matrix=True)
        c = ev["card"]
        m = c["match"]
        rows = m["evidence_matrix"]
        assert m["semantic_assessment"]["invalid"] >= 1
        assert not any(str(r["requirement"]).strip().lower() in ("familiarity", "familiarity with") for r in rows)
        assert not any("no years of experience" in str(r["requirement"]).lower() for r in rows)
        assert not any(r["category"] == "B" and "familiarity" in str(r["requirement"]).lower() for r in rows)
        assert any(r["category"] == "D" and ("power bi" in str(r["requirement"]).lower()
                                             or "crm" in str(r["requirement"]).lower()) for r in rows)
        assert c["candidate_match"] is not None
        # Same input, fresh cache: identical confirmed/potential scores.
        first = (c["candidate_match_exact"], m["potential_match_exact"])
        await conn.execute("DELETE FROM match_evaluations WHERE job_id=?", (job["id"],))
        await conn.commit()
        ev_again = await _eval(conn, s, job, cv_text=DATA_CV, sem=sem, include_matrix=True)
        assert (ev_again["card"]["candidate_match_exact"],
                ev_again["card"]["match"]["potential_match_exact"]) == first


def test_eventtroop_alternative_degree_routes_and_in_progress_masters() -> None:
    text = (
        "A PhD, or an MSc with at least three years of relevant professional experience, or a BSc "
        "with at least five years of relevant professional experience, in Computer Science, Computer "
        "Engineering, Artificial Intelligence, Software Engineering or a closely related discipline."
    )
    routes = em._parse_degree_routes(text)
    assert [(r["level"], r["min_years"]) for r in routes] == [
        ("doctorate", None), ("master", 3), ("bachelor", 5)
    ]
    inprog_cv = (
        "Test Candidate\n"
        "2026–Present EDUCATION | MSc Computer Science with Data Analytics | Test University - in progress.\n"
        "2016 EDUCATION | BSc Geological Survey & Exploration of Mineral Deposits | Test University.\n"
        "2019–2023 EXPERIENCE | Freelance Software Engineer | Independent Projects • "
        "Built Python APIs and SQL databases.\n"
        "Jun 2023–Dec 2025 EXPERIENCE | Data Research & Software Engineer | CharBT • "
        "Built backend/data services, REST APIs, automation and data-backed applications.\n"
    )
    prof = em.build_competence_profile(
        {"available_night_shifts": False, "right_to_work": "Yes"},
        {"id": "cv_test", "filename": "cv.docx"}, inprog_cv,
    )
    res = em._match_degree(text, prof, category="A")
    assert res["status"] == "HARD_BLOCK" and res.get("route_block") is True
    assert "in progress" in res["rationale"].lower() and "not yet awarded" in res["rationale"].lower()
    assert "below 5" in res["rationale"].lower() or "below 5" in res["rationale"]
    row = em._degree_row(text, prof)
    assert row["category"] == "A" and row["status"] == "HARD_BLOCK"

    # Positive alternative route: awarded MSc CS + 3+ years salaried software experience.
    msc_cv = (
        "Test Candidate\n"
        "2020 EDUCATION | MSc Computer Science | Test University.\n"
        "2016 EDUCATION | BSc Geology | Test University.\n"
        "Jan 2020–Jun 2025 EXPERIENCE | Software Engineer | Test Ltd • "
        "Built Python REST APIs and SQL databases.\n"
    )
    prof2 = em.build_competence_profile({}, {"id": "cv_test", "filename": "cv.docx"}, msc_cv)
    res2 = em._match_degree(text, prof2, category="A")
    assert res2["status"] == "VERIFIED_MATCH" and res2.get("route_block") is False
    assert res2["evidence_quote"]


@pytest.mark.asyncio
async def test_eventtroop_evaluation_overrides_semantic_partial_claim(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    desc = (
        "AI and Software Engineer. Essential Qualifications and Experience: A PhD, or an MSc with at "
        "least three years of relevant professional experience, or a BSc with at least five years of "
        "relevant professional experience, in Computer Science, Computer Engineering, Artificial "
        "Intelligence, Software Engineering or a closely related discipline. Experience in programming, "
        "databases, API development and system integration. Work Location: Hybrid remote in Preston. "
        "Pay: £26,000.00-£32,000.00 per year."
    )
    sem = {"requirements": [
        _row("A PhD, or an MSc with at least three years of relevant professional experience, or a BSc with at least five years of relevant professional experience, in Computer Science, Computer Engineering, Artificial Intelligence, Software Engineering or a closely related discipline.",
             "PhD, or MSc + 3 years, or BSc + 5 years experience in CS/CE/AI/SE or closely related discipline",
             "A", "PARTIAL_MATCH",
             quote="MSc Computer Science with Data Analytics student",
             rationale="Candidate is studying a relevant MSc with software experience."),
        _row("Experience in programming, databases, API development and system integration.",
             "Programming, databases, APIs", "B", "VERIFIED_MATCH",
             quote="Built backend/data services, REST APIs, automation and data-backed applications"),
    ]}
    async with db.connect(s.db_path) as conn:
        job = await _seed_job(
            conn, "job_eventtroop", desc, title="AI and Software Engineer",
            location="Preston (hybrid remote, Lancashire)", company="Event Tech Ltd",
            salary_raw="£26,000 - £32,000 a year", salary_min=26000.0, salary_max=32000.0,
            lat=53.76, lon=-2.70,
        )
        ev = await _eval(conn, s, job, cv_text=DATA_CV, sem=sem)
        c = ev["card"]
        m = c["match"]
        assert c["hard_block"] is True and c["recommended"] is False and c["group"] == "excluded"
        route_row = next(r for r in m["evidence_matrix"] if "phd" in r["requirement"].lower())
        assert route_row["category"] == "A" and route_row["status"] == "HARD_BLOCK"
        assert "in progress" in route_row["rationale"].lower() and "not yet awarded" in route_row["rationale"].lower()
        # Location metadata row must not become a critical eligibility requirement.
        assert not any("work location" in str(r.get("requirement", "")).lower() for r in m["evidence_matrix"])


def test_flattened_qualifications_heading_and_onsite_daily_commute_limit(tmp_path: Path) -> None:
    desc = (
        "Job Overview Example employer is seeking an AI and Software Engineer. "
        "Key Responsibilities Design, develop and maintain software applications and data services. "
        "Essential Qualifications and Experience A PhD, or an MSc with at least three years of relevant "
        "professional experience, or a BSc with at least five years of relevant professional experience, "
        "in Computer Science, Computer Engineering, Artificial Intelligence, Software Engineering or a "
        "closely related discipline. Experience in programming, databases and APIs."
    )
    units = em._iter_units_with_sections(desc)
    req_units = [u for u, sec in units if sec == "requirements" and "phd" in u.lower()]
    assert req_units, units
    prof = em.build_competence_profile(
        {"available_night_shifts": False, "right_to_work": "Yes"},
        {"id": "cv_test", "filename": "cv.docx"}, DATA_CV,
    )
    row = em._degree_row(req_units[0], prof)
    assert row["category"] == "A" and row["status"] == "HARD_BLOCK"
    assert "in progress" in row["rationale"].lower() and "not yet awarded" in row["rationale"].lower()
    assert "work location" not in row["normalized"].lower()


def test_commute_thresholds_use_explicit_daily_limit(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    # A search that explicitly sets the 25-mile daily commute limit must make
    # a full-time on-site role ~28 mi away fail, despite legacy max fallback 50.
    assert s.daily_commute_miles == 25 and s.occasional_commute_miles == 50
    ev = geo.evaluate_location(
        work_mode="on_site", job_lat=53.44, job_lon=-2.99, job_location="Bootle",
        home_lat=53.8175, home_lon=-3.0357, home_location="Blackpool",
        max_commute_miles=50, willing_to_relocate=False,
        daily_commute_miles=25,
        occasional_commute_miles=50,
    )
    assert ev["distance_miles"] > 25
    assert ev["location_status"] == "mismatch"


@pytest.mark.asyncio
async def test_onsite_full_time_beyond_daily_commute_is_independent_conflict(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    desc = (
        "Business Intelligence & Systems Developer. This role requires full-time attendance on site "
        "at the Bootle campus, with no remote working arrangements available. Essential: SQL reporting "
        "and Power BI experience. This role requires an Enhanced DBS check. Salary £35,020 per year."
    )
    async with db.connect(s.db_path) as conn:
        job = await _seed_job(
            conn, "job_onsite_far", desc, title="Business Intelligence & Systems Developer",
            location="Liverpool L20 7EW", company="College Employer",
            salary_raw="£35,020 per year", salary_min=35020.0, lat=53.44, lon=-2.99,
        )
        ev = await _eval(
            conn, s, job, cv_text=DATA_CV,
            constraints={"home_location": "Blackpool", "home_lat": 53.8175, "home_lon": -3.0357,
                         "max_office_days_far": 2, "daily_commute_miles": 25,
                         "occasional_commute_miles": 50},
        )
        c = ev["card"]
        loc = next(g for g in c["gates"] if g["gate"] == "location_commute")
        assert loc["status"] == "verified_fail"
        assert "exceeds daily commute 25 mi" in loc["reason"]
        assert c["group"] == "excluded" and c["recommended"] is False
        assert not any("dbs" in str(x).lower() for x in c["match"]["hard_block_reasons"])


@pytest.mark.asyncio
async def test_real_apprenticeship_bootcamp_is_not_paid_course_ad(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    apprentice_desc = (
        "Apprentice DevOps Engineer. You'll begin with a 16-week online bootcamp, learning "
        "the foundations of DevOps engineering before joining an agile engineering team. "
        "Salary £32,700 per year. This is a permanent full-time apprenticeship."
    )
    course_desc = (
        "Data Analyst Training Course. Course fee £3,000. Pay for your training and get a "
        "guaranteed job after the programme. No experience needed."
    )
    async with db.connect(s.db_path) as conn:
        j1 = await _seed_job(conn, "job_real_apprentice", apprentice_desc,
                             title="Apprentice DevOps Engineer", company="Public Sector Employer",
                             salary_raw="£32,700 per year", salary_min=32700.0)
        ev1 = await _eval(conn, s, j1, cv_text=DATA_CV,
                          constraints={"ignore_location": True, "location_policy": "uk_wide"})
        gates1 = {g["gate"]: g["status"] for g in ev1["card"]["gates"]}
        assert "not_training_ad" not in gates1, gates1

        j2 = await _seed_job(conn, "job_paid_course", course_desc,
                             title="Data Analyst Training Course", company="Course Provider Ltd")
        ev2 = await _eval(conn, s, j2, cv_text=DATA_CV, constraints={"ignore_location": True})
        gates2 = {g["gate"]: g["status"] for g in ev2["card"]["gates"]}
        assert gates2.get("not_training_ad") == "verified_fail", gates2


def test_evidence_quote_must_support_the_named_skill_claim() -> None:
    desc = "Essential: Power BI dashboards are required. SQL is required."
    prof = em.build_competence_profile(
        {}, {"id": "cv_test", "filename": "cv.docx"}, DATA_CV,
    )
    v = em.validate_semantic_assessment(
        {"requirements": [
            _row("Essential: Power BI dashboards are required", "Power BI dashboards",
                 "B", "VERIFIED_MATCH", quote="Excel"),
            _row("SQL is required", "SQL", "B", "VERIFIED_MATCH", quote="SQL"),
        ]},
        desc=desc, title="Data Analyst", cv_text=DATA_CV, profile=prof,
    )
    by_norm = {r["normalized"].lower(): r for r in v["rows"]}
    assert by_norm["power bi dashboards"]["status"] == "UNKNOWN"
    assert by_norm["power bi dashboards"]["evidence_quote"] is None
    assert by_norm["sql"]["status"] == "VERIFIED_MATCH"
    assert v["downgraded"] >= 1


@pytest.mark.asyncio
async def test_candidate_match_three_independent_runs_and_evaluation_history(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    desc = (
        "Data Engineer. Essential: Python programming is required. SQL and PostgreSQL experience is "
        "required. Docker experience is required. Git experience is required. Desirable: AWS experience. "
        "Salary £45,000 per year."
    )
    cv = DATA_CV
    sem = {"requirements": [
        _row("Python programming is required", "Python", "B", "VERIFIED_MATCH", quote="Python"),
        _row("SQL and PostgreSQL experience is required", "SQL/PostgreSQL", "B", "VERIFIED_MATCH", quote="SQL"),
        _row("Docker experience is required", "Docker", "B", "PARTIAL_MATCH", quote="Git"),
        _row("Git experience is required", "Git", "B", "VERIFIED_MATCH", quote="Git"),
    ]}
    async with db.connect(s.db_path) as conn:
        job = await _seed_job(conn, "job_stability", desc, title="Data Engineer",
                              salary_raw="£45,000 per year", salary_min=45000.0)
        scores = []
        for _ in range(3):
            await conn.execute("DELETE FROM match_evaluations WHERE job_id=?", (job["id"],))
            await conn.execute("DELETE FROM competency_profiles")
            await conn.commit()
            ev = await evaluation.evaluate_job(
                conn, s, job, {"ignore_location": True}, cv,
                cv_id="cv_test", cv_filename="Test_CV.docx", semantic_assessment=sem,
            )
            c = ev["card"]
            assert c["candidate_match_exact"] is not None
            scores.append(c["candidate_match_exact"])
        assert max(scores) - min(scores) <= 3.0
        assert len(set(scores)) == 1
        hist0 = await (await conn.execute(
            "SELECT evaluation_key FROM match_evaluations WHERE job_id=?", (job["id"],)
        )).fetchall()
        assert len(hist0) == 1
        first_key = hist0[0]["evaluation_key"]

        # Description/CV/profile/engine changes alter the cache key; old evaluations stay in history.
        prof_before = em.build_competence_profile(s.applicant, {"id": "cv_test", "filename": "cv.docx"}, cv)
        s.applicant["available_night_shifts"] = True
        prof_changed = em.build_competence_profile(s.applicant, {"id": "cv_test", "filename": "cv.docx"}, cv)
        assert em.match_cache_key(job["id"], desc + FILLER, cv, prof_changed)[0] != \
               em.match_cache_key(job["id"], desc + FILLER, cv, prof_before)[0]
        s.applicant["available_night_shifts"] = False

        job2_desc = desc + " Terraform experience is required."
        await conn.execute("UPDATE jobs SET description=?, content_hash=? WHERE id=?",
                           (job2_desc + FILLER, "changedhash000001", job["id"]))
        await conn.commit()
        row_new = dict(await (await conn.execute("SELECT * FROM jobs WHERE id=?", (job["id"],))).fetchone())
        await evaluation.evaluate_job(conn, s, row_new, {"ignore_location": True}, cv,
                                      cv_id="cv_test", cv_filename="Test_CV.docx")
        cur = await conn.execute("SELECT evaluation_key, payload FROM match_evaluations WHERE job_id=?",
                                 (job["id"],))
        history = await cur.fetchall()
        assert len(history) >= 2
        assert first_key in {h["evaluation_key"] for h in history}
