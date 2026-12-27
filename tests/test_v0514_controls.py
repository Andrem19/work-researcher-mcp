"""v0.5.14 control-case regressions using representative original adverts."""
from __future__ import annotations

import json

from work_researcher import evaluation, evidence_match as em, selection, geo

CV = (
    "Test Candidate\nBSc in Geology - Test University (2016)\n"
    "PROFILE Python, SQL, PostgreSQL, C#/.NET, Git, CI/CD. Full UK driving licence. "
    "Unrestricted right to work in the UK. English - working proficiency (B2).\n"
    "EXPERIENCE | Geotechnical Data Engineer | Test Data Ltd\n"
    "Built reproducible Python/SQL data pipelines, validation and dashboards. "
    "Geotechnical data engineering, ground investigation logs and factual reports."
)


def test_glued_aggregator_tail_removed_and_equal_salary_is_not_a_conflict() -> None:
    desc = (
        "Apprentice DevOps EngineerCompany:DWP DigitalSalary:£32,700 to £32,700 a year"
        "Hours:Full-timeLocation:Blackpool, FY4 5ES. You'll earn £32,700 a year while working "
        "towards a Level 4 qualification. You'll receive: A salary of £32,700 per year. "
        "Structured training and career progression provided. "
        "Related jobsApprentice DevOps Engineer£32,700 to £32,700 per yearGovernment Recruitment Service"
        "Technical Lead£76,339 to £93,927 per yearDWP DigitalFull timeBrowse more jobs"
    )
    clean = evaluation.clean_description(desc)
    assert "£76,339" not in clean and "Browse more jobs" not in clean
    sal = evaluation._extract_salary(
        {"salary_raw": "£32,700 to £32,700 a year", "salary_min": 32700, "salary_max": 32700,
         "salary_period": "year", "extra": json.dumps({"salary_source": "employer"})},
        clean,
    )
    assert sal["source"] == "advertised" and sal["annual_min"] == 32700
    assert sal["fixed_amount"] is True and sal["base_salary_confirmed"] is True
    assert sal["conflict"] is None


def test_negotiable_salary_widget_tail_is_unknown_not_related_jobs_pay() -> None:
    desc = (
        "Data Analyst. Main duties include SQL reporting, dashboards and supporting operational "
        "colleagues. Essential: degree or equivalent experience; SQL; communication skills. "
        "Salary: Negotiable. Report this jobRelated jobsData Analystfrom £40,000 per year"
        "St John AmbulanceRemotePermanentBusiness Analyst£41,000 to £51,000 per year"
        "Power BI Consultant£500 to £550 per dayHYR GLOBAL LTDBrowse more jobs"
    )
    clean = evaluation.clean_description(desc)
    assert "£40,000" not in clean and "£500 to £550" not in clean
    sal = evaluation._extract_salary(
        {"salary_raw": "Negotiable", "salary_min": 40000, "salary_max": None,
         "salary_period": "year", "extra": json.dumps({"salary_source": "advertised"})},
        clean,
    )
    assert sal["source"] == "unknown" and sal["base_salary_confirmed"] is False
    assert sal["annual_min"] is None and sal["conflict"] is None
    assert sal["compensation_breakdown"]["day_rate"]["present"] is False


def test_real_salary_conflict_is_still_flagged() -> None:
    desc = (
        "Data Engineer. Build Python SQL pipelines. Salary £30,000 to £40,000 per year. "
        "Excellent package; the role is capped at up to £35,000 per year."
    )
    sal = evaluation._extract_salary(
        {"salary_raw": "£30,000 - £40,000 per year", "salary_min": 30000, "salary_max": 40000,
         "salary_period": "year", "extra": json.dumps({"salary_source": "employer"})},
        desc,
    )
    assert sal["conflict"] is not None


def test_atom_style_one_language_requirement_sections_and_no_fake_100() -> None:
    desc = (
        "Full job descriptionWe’re Atom…What will your typical day look like?Technology is the "
        "heartbeat of our business. Junior Software Engineer role: Build workflows on Flowable (Java) "
        "and implement features in Python (Django) and Go microservices. Don't worry if you don't "
        "know all of these languages yet. Work directly with an assigned engineering coach to close "
        "skill gaps and progress through our Engineering personal development matrix. "
        "What do we need from you?An undergraduate degree in a relevant(or equivalent commercial "
        "experience) with a solid grasp of web application fundamentals and the software development "
        "lifecycle.Working knowledge of at least one programming language, alongside software "
        "development best practices and secure computing awareness.A genuine appetite to pick up new "
        "languages and tools. Strong written and verbal communication skills.Basic exposure to Java, "
        "Python/Django, Go, Flowable, API integrations, CI/CD tooling, or Agile environments."
        "What will you get from us?Salary range £35k-£43kHybrid working in NewcastleDiscretionary "
        "cash bonusPensionPrivate Medical Insurance."
    )
    clean = evaluation.clean_description(desc)
    assert geo.classify_work_mode("Junior Software Engineer", clean) == "hybrid"
    profile = em.build_competence_profile({}, {"id": "cv", "filename": "cv.docx"}, CV)
    rows = em._extract_deterministic_rows(clean, "Junior Software Engineer", CV, profile)
    names = " ".join(str(r.get("normalized") or "") for r in rows).lower()
    assert "modern programming language" in names
    working = [r for r in rows if "modern programming language" in str(r.get("normalized", "")).lower()]
    assert working and working[0]["status"] == "VERIFIED_MATCH"
    assert not any(
        "working knowledge of at least one" in str(r.get("normalized", "")).lower()
        and r.get("status") == "UNKNOWN" for r in rows
    )
    # Sparse deterministic evidence never displays 100 as a confirmed match.
    score = em._score_rows(rows, {"is_full": True, "truncated": False, "heading_truncated": False})
    assert score["candidate_match"] < 100 and score["candidate_match_exact"] <= 94.9
    opp = evaluation._opportunity_assessment(
        title="Junior Software Engineer", desc=clean,
        salary={"source": "advertised", "annual_min": 35000, "annual_max": 43000,
                "currency": "GBP", "evidence": "£35k-£43k"},
        work_mode="hybrid", location_status="unknown", is_full=True,
    )
    assert opp["components"]["career"]["known"] is True
    assert opp["components"]["career"]["rating"] >= 45


def test_environmental_data_scientist_is_not_a_classification_contradiction() -> None:
    desc = (
        "Environmental Data Scientist Energy. You will manage environmental data, build SQL and "
        "Python validation workflows, automate EQuIS/AGS reporting, and visualise groundwater and "
        "contaminated land monitoring data in ArcGIS. Degree in Environmental Science, Geoscience, "
        "Data Science or Geology. Optional: Leapfrog modelling experience is a bonus, not essential."
    )
    contradiction, reason = evaluation.classification_contradiction(
        "Environmental Data Scientist Energy", desc,
    )
    assert contradiction is False, reason
    rating, _ev, label = evaluation._opp_direction_rating("Environmental Data Scientist Energy", desc)
    assert rating >= 75


def test_explicit_location_line_extracts_all_offices() -> None:
    desc = (
        "Engineering Geologist. Location: West London (East Acton) / Coventry Type: Full-time "
        "(40.00 Hours per Week) Salary: DOE on Experience. About Us. Site investigation and "
        "geotechnical reporting across the UK."
    )
    opts = evaluation.extract_location_options(desc, "UK")
    assert "East Acton" in opts and "Coventry" in opts


def test_uk_residence_upgrades_from_confirmed_profile_and_clearance_stays_unproven() -> None:
    profile = {
        "profile_facts": [
            {"key": "uk_residence_start_year", "value": 2018, "quote": "2018"},
            {"key": "uk_residence_years", "value": 8, "quote": "8"},
            {"key": "right_to_work", "value": "Yes", "quote": "Yes"},
        ],
        "profile_source_text": (
            "right_to_work: Yes | uk_residence_start_year: 2018 | uk_residence_years: 8"
        ),
        "certificates": [],
    }
    desc = (
        "Apprentice DevOps Engineer. Lived in the UK and/or EEA for at least three years before "
        "the apprenticeship starts. You must have resided continuously in the UK for at least 3 of "
        "the last 5 years. Please note this role requires you to pass Security Check clearance. "
        "You must not hold an existing qualification at the same or higher level in a similar subject."
    )
    rows = em._extract_deterministic_rows(desc, "Apprentice DevOps Engineer", CV, profile)
    assert not any("uk/eea residency".lower() in str(r.get("normalized", "")).lower()
                   and r.get("status") != "VERIFIED_MATCH" for r in rows)
    clearance = [r for r in rows if "clearance" in str(r.get("normalized", "")).lower()]
    assert clearance and all(r.get("status") not in ("VERIFIED_MATCH", "HARD_BLOCK") for r in clearance)
    semantic = em.validate_semantic_assessment(
        {"requirements": [{
            "original_text": "Lived in the UK and/or EEA for at least three years before the apprenticeship starts",
            "normalized": "Lived in UK/EEA at least 3 years", "category": "A", "status": "UNKNOWN",
            "rationale": "Need residence check", "compensable": True,
        }]},
        desc=desc, title="Apprentice DevOps Engineer", cv_text=CV, profile=profile,
    )
    assert semantic["rows"][0]["status"] == "VERIFIED_MATCH"
    assert semantic["rows"][0]["evidence_source"] == "profile"
    assert semantic["rows"][0]["evidence_quote"] == "uk_residence_start_year: 2018"
    # Numeric/shortened window "3 of last 5 years" requires 3 years, not 5.
    three = em._match_uk_residence(
        "SC clearance: UK residence 3 of last 5 years",
        {"profile_facts": [{"key": "uk_residence_years", "value": 3}]},
    )
    assert three and three[0] is True
    assert "at least 3 years" in three[2] and "at least 5 years" not in three[2]
    two = em._match_uk_residence(
        "SC clearance: UK residence 3 of last 5 years",
        {"profile_facts": [{"key": "uk_residence_years", "value": 2}]},
    )
    assert two and two[0] is False


def test_owner_shortlist_collapses_same_publication_but_keeps_independent_role() -> None:
    common = (
        "engineering geologist ground investigation soil rock logging factual reports site "
        "supervision geotechnical desk study contaminated land monitoring clients projects safety "
        "full uk driving licence degree geology chartered support training benefits salary"
    )
    def card(jid, employer, title, text, loc, cm=85.0, ov=75.0, pot=85.0):
        return {
            "job_id": jid, "title": title, "company": employer, "url": f"https://x/{jid}",
            "location_text": loc, "work_mode": "field", "salary_raw": "£37,000",
            "salary_source": "advertised", "candidate_match": int(cm), "candidate_match_exact": cm,
            "opportunity_confirmed": ov, "opportunity_value": ov, "opportunity_potential": pot,
            "recommended": False, "match_confidence": "high", "description_length": 900,
            "description_fingerprint": f"hash-{jid}",
            "description_excerpt": text[:90], "gates": [], "history_status": "none",
            "_description_compare_text": text,
            "match": {"hard_block": False, "match_status": "evaluated", "confidence": "high",
                      "unknown_conditions": []},
        }
    a = card("job_a", "Example Geoscience Ltd", "Engineering Geologist", common, "Coventry")
    b = card("job_b", "Example Geoscience", "Engineering Geologist", common + " coventry office", "Warwickshire")
    independent = card(
        "job_c", "Example Geoscience Ltd", "Engineering Geologist",
        "environmental permitting regulatory compliance waste audits air quality acoustics ecology "
        "habitat surveys biodiversity net gain environmental impact assessments policy reports",
        "Leeds", cm=82.0, ov=72.0, pot=80.0,
    )
    out = selection.build_owner_shortlist([a, b, independent], top_n=10, include_reserve=True)
    ids = [x["job_id"] for x in out["top"]]
    assert sum(1 for j in ids if j in ("job_a", "job_b")) == 1
    assert "job_c" in ids
    assert out["eligible_total"] == 2


def test_advertised_copy_wins_over_aggregator_estimate_duplicate() -> None:
    common = (
        "Engineering Geologist ground investigation soil rock logging factual reports site "
        "supervision geotechnical desk study contaminated land monitoring clients projects safety "
        "full uk driving licence degree geology structured training career progression"
    )
    def copy(jid, loc, confirmed, extra_points, salary_raw, source, base):
        return {
            "job_id": jid, "title": "Engineering Geologist",
            "company": "Bridgewater Consultancy", "url": f"https://x/{jid}",
            "location_text": loc, "work_mode": "field",
            "salary_raw": salary_raw, "salary_source": source,
            "base_salary_confirmed": base, "candidate_match": 87,
            "candidate_match_exact": 87.6, "candidate_match_band": "good",
            "opportunity_confirmed": confirmed, "opportunity_value": confirmed,
            "opportunity_potential": 78.0,
            "opportunity_potential_basis": ["confirmed training and career direction"],
            "additional_potential_points": extra_points,
            "recommended": False, "match_confidence": "high",
            "description_length": 900, "description_fingerprint": "same-role-hash",
            "description_excerpt": common[:90], "gates": [], "history_status": "none",
            "_description_compare_text": common,
            "match": {"hard_block": False, "match_status": "evaluated", "confidence": "high",
                      "unknown_conditions": []},
        }
    advertised = copy(
        "job_d9eb", "Coventry, West Midlands", 65, 3.25, "£37,000 per year",
        "advertised", True,
    )
    estimate = copy(
        "job_9524", "Warwickshire, West Midlands", 62, 4.0,
        "£30,301 per year (Adzuna estimate)", "aggregator_estimate", False,
    )
    # Higher confirmed OV cannot be offset by a larger gap-based bonus:
    # 55%*87.6 + 35%*65 + 3.25 = 74.18 > 55%*87.6 + 35%*62 + 4.0 = 73.88.
    assert selection.owner_rank_score(advertised) > selection.owner_rank_score(estimate)
    out = selection.build_owner_shortlist([advertised, estimate], top_n=10)
    assert [x["job_id"] for x in out["top"]] == ["job_d9eb"]
    assert out["top"][0]["same_role_other_job_ids"] == ["job_9524"]
    assert out["eligible_total"] == 1
    # Even if estimate had a numerically higher score, the same publication is
    # represented by the employer-advertised salary source rather than estimate.
    estimate_high = dict(estimate, opportunity_confirmed=64, opportunity_value=64,
                         additional_potential_points=3.5)
    out2 = selection.build_owner_shortlist([estimate_high, advertised], top_n=10)
    assert [x["job_id"] for x in out2["top"]] == ["job_d9eb"]


def test_summary_only_external_advert_is_partial_and_stub_cannot_take_top_slot() -> None:
    desc = (
        "Geospatial Analyst. The team works on producing population and health data. "
        "Process and validate GPS and geographic data, produce maps and visualisations. "
        "Develop workflows using ArcGIS Pro, QGIS, Python and R. Support survey fieldwork. "
        "Collaborate with survey…Full job description and one-click apply on Keywordise. Apply for this job"
    )
    info = em._description_info(
        desc, "Geospatial Analyst",
        "https://www.adzuna.co.uk/jobs/details/123", "adzuna", True,
    )
    assert info["description_status"] == "partial"
    assert info["has_requirements_section"] is False
    assert info["missing_information"]

    def provisional_card(jid: str, status: str, truncated: bool) -> dict:
        return {
            "job_id": jid, "title": "Data Engineer", "company": "Example Ltd",
            "url": f"https://x/{jid}", "location_text": "Blackpool", "work_mode": "hybrid",
            "salary_raw": "£45,000", "salary_source": "advertised",
            "salary_annual_min": 45000, "salary_annual_max": 45000,
            "candidate_match_exact": None, "opportunity_confirmed": 80,
            "opportunity_value": 80, "opportunity_potential": 82,
            "description_length": 500 if status == "partial" else 900,
            "description_status": status,
            "gates": [], "history_status": "none",
            "questions": ["Confirm full description and requirements"],
            "match": {
                "hard_block": False, "match_status": "insufficient_evidence",
                "semantic_used": False, "unknown_conditions": ["requirements missing"],
                "description_completeness": {
                    "is_full": not truncated, "truncated": truncated,
                    "heading_truncated": False, "complete": status == "full",
                    "description_status": status,
                },
            },
        }
    stub = provisional_card("job_stub", "partial", True)
    substantive = provisional_card("job_prov", "full", False)
    assert selection.view_eligible_card(substantive) is True
    out = selection.build_owner_shortlist([stub, substantive], top_n=10)
    assert [x["job_id"] for x in out["top"]] == ["job_prov"]
    assert out["top"][0]["provisional"] is True
    assert out["top"][0]["owner_rank_score"] is None
    assert stub["job_id"] not in [x["job_id"] for x in out["top"] + out["reserve"]]
