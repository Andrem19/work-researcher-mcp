"""Permanent Applicant Profile — local persistence, resolver, 5 ATS mocks and plan integration.

All candidate values below are synthetic test fixtures; no real owner data.
"""
from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from mock_ats import start_mock_ats  # noqa: E402

from work_researcher import applicant_profile as profile_mod  # noqa: E402
from work_researcher import dedup, persistence as db  # noqa: E402
from work_researcher.config import load_settings  # noqa: E402
from work_researcher.domain import JobCard  # noqa: E402
from work_researcher.server import create_server  # noqa: E402

SYNTHETIC_UPDATES = {
    "permanent_facts": {
        "gender": "Female",
        "sex_at_birth": "Female",
        "gender_identity_matches_sex_at_birth": True,
        "preferred_pronouns": "They/Them",
        "ethnicity": "Asian",
        "sexual_orientation": "Bisexual",
        "religion": "No religion",
        "marital_status": "Single",
        "disability": False,
        "interview_adjustments_required": False,
        "armed_forces_veteran": False,
        "caring_responsibilities": False,
        "first_generation_university_graduate": True,
        "nationality": "Canadian",
        "citizenship": "Canada",
        "country_of_residence": "United Kingdom",
        "uk_residence_start_year": 2021,
        "right_to_work_uk": True,
        "visa_sponsorship_required_now": False,
        "visa_sponsorship_required_future": False,
        "resident_mainland_china": False,
        "resident_uk_or_european": True,
        "unspent_criminal_convictions": False,
        "willing_dbs_check": True,
        "willing_bpss_check": True,
        "willing_sc_clearance": True,
        "willing_dv_clearance": True,
        "currently_holds_security_clearance": False,
        "dismissed_for_disciplinary_misconduct": False,
        "contractual_restrictions_joining_other_employer": False,
        "currently_government_employee": False,
        "relatives_government_employed": True,
        "relatives_government_employment_details": "Sibling works for a local council",
        "full_uk_driving_licence": True,
        "clean_driving_licence": True,
        "penalty_points": "None",
        "own_vehicle": True,
        "access_personal_transport": True,
        "able_drive_manual_transmission": False,
        "willing_drive_company_van": False,
        "highest_completed_qualification": "Bachelor's degree",
        "bachelor_subject": "Environmental Science",
        "uk_qualification_equivalence": "RQF Level 6",
        "masters_status": "In progress, not yet awarded",
        "masters_expected_completion": "Within the next few months; date not confirmed",
        "english_proficiency": "B2 — Upper Intermediate",
        "professional_body_membership": "None",
        "geological_society_member": False,
        "bcs_member": False,
        "chartered_status": False,
        "cgeol_status": False,
        "ceng_status": False,
        "professional_certification": "CSCS Test Card",
        "permission_contact_previous_employers": True,
        "permission_contact_current_employer_before_offer": False,
        "consent_retain_cv": True,
        "consent_talent_pool": True,
        "preferred_contact_method": "Email",
        "how_did_you_hear": "Job sites / Job boards",
    },
    "standing_preferences": {
        "notice_period": "2 weeks",
        "willing_to_travel": True,
        "max_travel_percentage": 75,
        "willing_to_relocate": "Yes, with employer assistance",
        "available_weekends": True,
        "available_night_shifts": False,
        "willing_overtime": True,
        "fixed_term_employment": True,
        "permanent_employment": True,
        "part_time_employment": True,
        "full_time_employment": True,
        "willing_training": True,
        "willing_additional_qualifications": True,
    },
    "employer_specific": {
        "aecom": {
            "previously_employed": False,
            "contact_unlisted_references": "Test reference authorization for AECOM",
            "global_privacy_notice": "Test privacy acceptance",
        },
    },
    "application_specific": {
        "salary_expectation": {"value": None, "ask_user": True},
    },
}


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    return json.loads(raw) if isinstance(raw, str) else raw


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[general]\ndata_dir = "data"\ncv_dir = "cvs"\n'
        '[applicant]\nfull_name = "Test Candidate"\nemail = "test@example.test"\n'
        'phone = "+44 0000000001"\nhome_location = "Blackpool"\nstill_in_education = false\n'
        '[browser]\nheadless = true\nchannel = "msedge"\ndefault_timeout_ms = 8000\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir = tmp_path / "data"
    s.cv_dir = tmp_path / "cvs"
    s.db_path = s.data_dir / "test.db"
    return s


def _two_profile_settings(tmp_path: Path):
    cfg = tmp_path / "profiles.toml"
    cfg.write_text(
        '[general]\nactive_profile = "primary"\n'
        '[applicant]\nfull_name = "Legacy Candidate"\n'
        '[profiles.primary]\ndisplay_name = "Primary"\ninherit_legacy = true\n'
        'data_dir = "data_primary"\ncv_dir = "cvs_primary"\n'
        '[profiles.primary.applicant]\nfull_name = "Primary Candidate"\n'
        '[profiles.partner]\ndisplay_name = "Partner"\ndata_dir = "data_partner"\ncv_dir = "cvs_partner"\n'
        '[profiles.partner.applicant]\nfull_name = "Partner Candidate"\n',
        encoding="utf-8",
    )
    return load_settings(cfg, profile="primary"), load_settings(cfg, profile="partner")


def _isolate_two_profiles(tmp_path: Path):
    primary, partner = _two_profile_settings(tmp_path)
    for settings, name in ((primary, "primary"), (partner, "partner")):
        settings.data_dir = tmp_path / f"data_{name}"
        settings.cv_dir = tmp_path / f"cvs_{name}"
        settings.db_path = settings.data_dir / "test.db"
    return primary, partner


async def test_profile_partial_update_sources_persistence_and_isolation(tmp_path: Path) -> None:
    primary, partner = _isolate_two_profiles(tmp_path)
    mcp, _ = create_server(primary)
    res = _payload(await mcp.call_tool("manage_profiles", {
        "action": "profile_update",
        "source": "test-source",
        "updates": {
            "permanent_facts": {
                "preferred_pronouns": "They/Them",
                "nationality": "Canadian",
            },
            "standing_preferences": {"notice_period": "2 weeks"},
        },
    }))
    assert res["ok"] is True
    assert "permanent_facts.preferred_pronouns" in res["updated_fields"]
    assert primary.data_dir != partner.data_dir
    assert (primary.data_dir / profile_mod.PROFILE_FILENAME).exists()
    assert not (partner.data_dir / profile_mod.PROFILE_FILENAME).exists()

    got = _payload(await mcp.call_tool("manage_profiles", {"action": "profile_get"}))
    assert got["has_profile"] is True
    entry = got["sections"]["permanent_facts"]["preferred_pronouns"]
    assert entry["value"] == "They/Them"
    assert entry["source"] == "test-source"
    assert entry["confirmed_at"]
    assert got["sections"]["standing_preferences"]["notice_period"]["value"] == "2 weeks"

    # Partial update preserves prior fields; explicit older confirmation cannot overwrite newer.
    stale = _payload(await mcp.call_tool("manage_profiles", {
        "action": "profile_update",
        "updates": {"permanent_facts": {"preferred_pronouns": {
            "value": "Old/Stale", "source": "old", "confirmed_at": "2020-01-01T00:00:00+00:00",
        }}},
    }))
    assert stale["ok"] is True and stale["stale_fields"]
    got2 = _payload(await mcp.call_tool("manage_profiles", {"action": "profile_get"}))
    assert got2["sections"]["permanent_facts"]["preferred_pronouns"]["value"] == "They/Them"
    assert got2["sections"]["permanent_facts"]["nationality"]["value"] == "Canadian"

    # Restart: a fresh server on the same candidate data_dir reads the persisted file.
    mcp2, _ = create_server(primary)
    got3 = _payload(await mcp2.call_tool("manage_profiles", {"action": "profile_get"}))
    assert got3["sections"]["permanent_facts"]["nationality"]["value"] == "Canadian"

    # Strict isolation: partner's profile starts empty and is stored separately.
    mp, _ = create_server(partner)
    partner_get = _payload(await mp.call_tool("manage_profiles", {"action": "profile_get"}))
    assert partner_get["has_profile"] is False
    pr = _payload(await mp.call_tool("manage_profiles", {
        "action": "profile_update",
        "updates": {"permanent_facts": {"preferred_pronouns": "She/Her"}},
    }))
    assert pr["ok"] is True
    partner_after = _payload(await mp.call_tool("manage_profiles", {"action": "profile_get"}))
    assert partner_after["sections"]["permanent_facts"]["preferred_pronouns"]["value"] == "She/Her"
    assert "nationality" not in partner_after["sections"]["permanent_facts"]
    primary_after = _payload(await mcp2.call_tool("manage_profiles", {"action": "profile_get"}))
    assert primary_after["sections"]["permanent_facts"]["preferred_pronouns"]["value"] == "They/Them"


async def test_derived_values_conditions_unknown_salary_and_employer_isolation(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    profile_mod.update_profile(s, SYNTHETIC_UPDATES, source="test-suite")
    profile = profile_mod.load_profile(s)
    raw = json.loads((s.data_dir / profile_mod.PROFILE_FILENAME).read_text(encoding="utf-8"))
    assert "uk_residence_years" not in json.dumps(raw["sections"], ensure_ascii=False)
    vals_2026, _ = profile_mod.resolved_values(profile, settings=s, today=date(2026, 12, 24))
    vals_2030, _ = profile_mod.resolved_values(profile, settings=s, today=date(2030, 1, 1))
    assert vals_2026["uk_residence_years"] == 5
    assert vals_2030["uk_residence_years"] == 9
    assert vals_2026["still_in_education"] is True
    assert vals_2026["has_masters_degree"] is False
    assert vals_2026["willing_to_relocate_conditional"]
    assert vals_2026["relocate_without_assistance"] is False

    fields = [
        {"n": 0, "label": "How many years have you lived in the UK?", "type": "text"},
        {"n": 1, "label": "Are you willing to relocate?", "type": "select",
         "options": [{"v": "yes", "t": "Yes"}, {"v": "no", "t": "No"}]},
        {"n": 2, "label": "Are you willing to relocate at your own expense?", "type": "select",
         "options": [{"v": "yes", "t": "Yes"}, {"v": "no", "t": "No"}]},
        {"n": 3, "label": "What percentage of travel are you willing to do?", "type": "text"},
        {"n": 4, "label": "Salary expectations", "type": "text", "required": True},
        {"n": 5, "label": "What is your favourite colour?", "type": "text"},
        {"n": 6, "label": "Do you require visa sponsorship now or in the future?", "type": "select",
         "options": [{"v": "yes", "t": "Yes"}, {"v": "no", "t": "No"}]},
        {"n": 7, "label": "Are you willing to undergo SC clearance?", "type": "text"},
        {"n": 8, "label": "Do you currently hold SC clearance?", "type": "text"},
        {"n": 9, "label": "Highest completed academic qualification", "type": "text"},
        {"n": 10, "label": "Do you hold Chartered Geologist (CGeol) status?", "type": "text"},
        {"n": 11, "label": "Are you able to drive a manual transmission?", "type": "text"},
    ]
    suggestions, questions = profile_mod.resolve_form_fields(
        fields, profile, settings=s, today=date(2026, 12, 24)
    )
    by_n = {x["n"]: x for x in suggestions}
    assert by_n[0]["value"] == "5"
    assert by_n[1]["status"] == "resolved" and by_n[1]["value"] == "yes"
    assert "assistance" in str(by_n[1].get("conditional") or "").lower()
    assert by_n[2]["value"] == "no"
    assert by_n[3]["value"] == "75"
    assert by_n[4]["status"] == "ask_user" and by_n[4]["value"] is None
    assert any("salary" in q.lower() for q in questions)
    assert by_n[5]["status"] == "unknown" and by_n[5]["value"] is None
    assert by_n[6]["value"] == "no"
    assert by_n[7]["value"] == "Yes"
    assert by_n[8]["value"] == "No"
    assert by_n[9]["value"] == "Bachelor's degree"
    assert by_n[10]["value"] == "No"
    assert by_n[11]["value"] == "No"

    # Employer-specific answers apply only to the matching employer.
    acref = [{"n": 0, "label": "I authorize AECOM to contact unlisted references", "type": "text"}]
    ok, _ = profile_mod.resolve_form_fields(acref, profile, settings=s, employer="AECOM")
    assert ok[0]["status"] == "resolved"
    assert ok[0]["value"] == "Test reference authorization for AECOM"
    other_fields = [
        {"n": 0, "label": "Have you previously worked for this employer?", "type": "text"},
        {"n": 1, "label": "I authorize you to contact unlisted references", "type": "text"},
        {"n": 2, "label": "I accept the employer privacy notice", "type": "text"},
    ]
    other, _ = profile_mod.resolve_form_fields(
        other_fields, profile, settings=s, employer="Other Company Ltd"
    )
    assert all(x["status"] == "ask_user" and x["value"] is None for x in other)

    # The profile is not loaded or echoed during search/status.
    mcp, _ = create_server(s)
    status_text = json.dumps(_payload(await mcp.call_tool("get_status", {})), ensure_ascii=False)
    assert "They/Them" not in status_text
    assert "Test reference authorization for AECOM" not in status_text
    assert "Sibling works for a local council" not in status_text


async def test_five_local_ats_mocks_resolve_profile_without_submitting(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    srcv = start_mock_ats()
    mcp, _ = create_server(s)
    try:
        upd = _payload(await mcp.call_tool("manage_profiles", {
            "action": "profile_update", "updates": SYNTHETIC_UPDATES, "source": "test-suite",
        }))
        assert upd["ok"] is True

        async def form_for(path: str, *, employer: str | None = None,
                           job_source: str | None = None) -> dict:
            opened = _payload(await mcp.call_tool("browser_open", {
                "url": srcv.base_url + path, "include_snapshot": True,
            }))
            assert not opened.get("error"), opened
            args: dict = {}
            if employer is not None:
                args["employer"] = employer
            if job_source is not None:
                args["job_source"] = job_source
            form = _payload(await mcp.call_tool("browser_form", args))
            assert form.get("profile_loaded") is True, form
            return form

        def suggestions(form: dict) -> dict[str, dict]:
            return {x["label"]: x for x in form.get("profile_suggestions") or []}

        # 1) Indeed Smart Apply
        f = await form_for("/ats/indeed-smart-apply", employer="Indeed Test Co", job_source="Indeed")
        sg = suggestions(f)
        assert sg["Full name"]["value"] == "Test Candidate"
        assert sg["Email address"]["value"] == "test@example.test"
        assert sg["Phone number"]["value"] == "+44 0000000001"
        assert sg["Do you have the right to work in the UK?"]["value"] == "yes"
        assert sg["Will you require visa sponsorship now or in the future?"]["value"] == "no"
        assert sg["Salary expectations"]["status"] == "ask_user"
        assert sg["Notice period"]["value"] == "2 weeks"
        assert sg["Are you willing to relocate?"]["value"] == "yes"
        assert "assistance" in str(sg["Are you willing to relocate?"].get("conditional") or "").lower()
        assert sg["Are you willing to travel up to 100%?"]["value"] == "yes"
        assert sg["Highest completed qualification"]["value"] == "bachelors"
        assert sg["Do you have a Master's degree?"]["value"] == "no"
        assert sg["Do you have a full UK driving licence?"]["value"] == "yes"
        assert sg["Are you willing to undergo a DBS check?"]["value"] == "yes"
        assert sg["Are you currently employed by a government entity?"]["value"] == "no"
        assert sg["Do you have a relative employed by a government entity?"]["value"] == "yes"
        assert sg["How did you hear about us?"]["value"] == "indeed"
        assert sg["Upload CV"]["status"] == "cv_upload"
        # Actually apply a suggested value through the existing browser_set tool.
        rtw = sg["Do you have the right to work in the UK?"]
        await mcp.call_tool("browser_set", {"n": rtw["n"], "value": rtw["value"]})
        notice = sg["Notice period"]
        await mcp.call_tool("browser_set", {"n": notice["n"], "value": notice["value"]})
        f2 = _payload(await mcp.call_tool("browser_form", {
            "employer": "Indeed Test Co", "job_source": "Indeed",
        }))
        fields2 = {x["label"]: x for x in f2["fields"]}
        assert fields2["Do you have the right to work in the UK?"]["value"] == "yes"
        assert fields2["Notice period"]["value"] == "2 weeks"

        # 2) SmartRecruiters — negations, equality and select options
        f = await form_for("/ats/smartrecruiters", employer="SmartRecruiters Test Co")
        sg = suggestions(f)
        assert sg["First name"]["value"] == "Test"
        assert sg["Last name"]["value"] == "Candidate"
        assert sg["Are you authorised to work in the United Kingdom without sponsorship?"]["value"] == "y"
        assert sg["Do you NOT require visa sponsorship now or in the future?"]["value"] == "y"
        assert sg["Are you able to drive a manual transmission vehicle?"]["value"] == "n"
        assert sg["How many penalty points do you have on your driving licence?"]["value"] == "none"
        assert sg["Do you hold Chartered Geologist (CGeol) status?"]["value"] == "n"
        assert sg["What is your highest completed academic qualification?"]["value"] == "bachelor"
        assert sg["What is your Bachelor's degree subject?"]["value"] == "Environmental Science"
        assert sg["Do you have an unspent criminal conviction?"]["value"] == "n"
        assert sg["Do you currently hold security clearance?"]["value"] == "n"
        assert sg["Are you willing to undergo BPSS checks?"]["value"] == "y"
        assert sg["Do you consent to joining our talent pool?"]["value"] == "y"
        assert sg["How would you describe your ethnicity?"]["value"] == "a"
        assert sg["Gender identity matches sex assigned at birth?"]["value"] == "y"
        assert sg["Preferred pronouns"]["value"] == "they"
        assert sg["Sexual orientation"]["value"] == "bi"
        assert sg["Religion"]["value"] == "none"
        assert sg["Marital status"]["value"] == "single"
        assert sg["Do you have a disability?"]["value"] == "n"
        assert sg["Are you a veteran?"]["value"] == "n"

        # 3) Eploy — residence duration dynamic, availability and permissions
        f = await form_for("/ats/eploy", employer="Eploy Test Co")
        sg = suggestions(f)
        expected_years = str(date.today().year - 2021)
        assert sg["Are you a resident of Mainland China?"]["value"] == "no"
        assert sg["Are you a resident of the UK or a European country?"]["value"] == "yes"
        assert sg["When did your continuous UK residence begin?"]["value"] == "2021"
        assert sg["How many years have you lived in the UK?"]["value"] == expected_years
        assert sg["Nationality"]["value"] == "Canadian"
        assert sg["Country of residence"]["value"] == "United Kingdom"
        assert sg["Are you available to work weekends?"]["value"] == "yes"
        assert sg["Are you available to work night shifts?"]["value"] == "no"
        assert sg["Are you willing to work overtime?"]["value"] == "yes"
        assert sg["Are you willing to work on a fixed-term contract?"]["value"] == "yes"
        assert sg["Are you seeking permanent employment?"]["value"] == "yes"
        assert sg["Are you available for part-time employment?"]["value"] == "yes"
        assert sg["Are you available for full-time employment?"]["value"] == "yes"
        assert sg["Are you willing to undertake training?"]["value"] == "yes"
        assert sg["Willing to obtain additional qualifications?"]["value"] == "yes"
        assert sg["Permission to contact previous employers?"]["value"] == "yes"
        assert sg["Permission to contact current employer before job offer?"]["value"] == "no"
        assert sg["Consent to retain CV for future opportunities?"]["value"] == "yes"
        assert sg["Consent to join talent pool?"]["value"] == "yes"
        assert sg["Preferred contact method"]["value"] == "email"
        assert sg["What is your notice period?"]["value"] == "2 weeks"
        assert sg["Are you willing to relocate?"]["value"] == "yes"
        assert sg["Are you willing to relocate at your own expense?"]["value"] == "no"
        assert sg["Please provide details of your government-employed relative"]["value"] == "Sibling works for a local council"

        # 4) Workday — education, checks, driving, source-aware question
        f = await form_for("/ats/workday", employer="Workday Test Co", job_source="Reed")
        sg = suggestions(f)
        assert sg["Legal Name"]["value"] == "Test Candidate"
        assert sg["Email Address"]["value"] == "test@example.test"
        assert sg["Do you have authorization to work in the country where this job is located?"]["value"] == "yes"
        assert sg["Will you now or in the future require sponsorship for employment visa status?"]["value"] == "no"
        assert sg["What is your notice period?"]["value"] == "2 weeks"
        assert sg["Do you have a Master's degree?"]["value"] == "no"
        assert sg["Expected Master's completion"]["value"] == "Within the next few months; date not confirmed"
        assert sg["What is your highest level of education?"]["value"] == "bachelor"
        assert sg["Bachelor's Degree Subject"]["value"] == "Environmental Science"
        assert sg["UK NARIC / RQF equivalence"]["value"] == "RQF Level 6"
        assert sg["English proficiency level"]["value"] == "b2"
        assert sg["Professional memberships"]["value"] == "None"
        assert sg["Do you have a CSCS card?"]["value"] == "yes"
        assert sg["Do you have a full UK driving licence?"]["value"] == "yes"
        assert sg["Is your driving licence clean?"]["value"] == "yes"
        assert sg["Do you have any penalty points on your licence?"]["value"] == "no"
        assert sg["Do you own a vehicle?"]["value"] == "yes"
        assert sg["Do you have access to personal transport?"]["value"] == "yes"
        assert sg["Are you willing to drive a company van?"]["value"] == "no"
        assert sg["Are you currently employed by a government entity?"]["value"] == "no"
        assert sg["Do you have a relative employed by a government entity?"]["value"] == "yes"
        assert sg["Government-employed relative details"]["value"] == "Sibling works for a local council"
        assert sg["Have you been dismissed for disciplinary misconduct?"]["value"] == "no"
        assert sg["Do contractual restrictions prevent you joining another employer?"]["value"] == "no"
        assert sg["Are you willing to undergo SC clearance?"]["value"] == "yes"
        assert sg["Are you willing to undergo DV clearance?"]["value"] == "yes"
        assert sg["Do you currently hold SC clearance?"]["value"] == "no"
        assert sg["How did you hear about us?"]["value"] == "reed"

        # 5) SAP SuccessFactors — AECOM employer-specific answers
        f = await form_for("/ats/successfactors", employer="AECOM", job_source="Totaljobs")
        sg = suggestions(f)
        assert sg["Have you previously worked for AECOM or its subsidiaries?"]["value"] == "no"
        assert sg["I authorize AECOM to contact unlisted references"]["value"] == "authorize"
        assert sg["I have read and accept the AECOM Global Privacy Notice"]["value"] == "accepted"
        assert sg["Gender identity matches sex assigned at birth?"]["value"] == "yes"
        assert sg["First-generation university graduate?"]["value"] == "yes"
        assert sg["Do you have caring responsibilities?"]["value"] == "no"
        assert sg["Do you require interview adjustments?"]["value"] == "no"
        assert sg["Are you willing to undergo a DBS check?"]["value"] == "yes"
        assert sg["Are you willing to undergo BPSS checks?"]["value"] == "yes"
        assert sg["Are you willing to undergo SC clearance?"]["value"] == "yes"
        assert sg["Are you willing to undergo DV clearance?"]["value"] == "yes"
        assert sg["Do you currently hold security clearance?"]["value"] == "no"
        assert sg["Highest completed qualification"]["value"] == "bachelor"
        assert sg["Do you hold a Master's degree?"]["value"] == "no"
        assert sg["Professional certification"]["value"] == "CSCS Test Card"
        assert sg["Are you comfortable with occasional travel?"]["value"] == "yes"

        assert srcv.state["submissions"] == []
    finally:
        try:
            await mcp.call_tool("browser_close", {})
        except Exception:
            pass
        srcv.close()


async def test_start_application_uses_profile_and_asks_only_salary(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    (tmp_path / "cvs").mkdir(parents=True, exist_ok=True)
    cv_path = tmp_path / "cvs" / "Candidate_CV_Engineering_Geology.docx"
    cv_path.write_bytes(b"PK\x03\x04 synthetic cv for profile plan " * 20)
    async with db.connect(s.db_path) as conn:
        card = JobCard(
            source="reed", source_job_id="profile-1",
            url="https://example.test/jobs/profile-1", apply_url="https://example.test/jobs/profile-1",
            title="Graduate Engineering Geologist", company="AECOM",
            location_text="Blackpool",
            description=("Graduate field role with nationwide travel required; paid travel expenses. "
                         "BSc Geology accepted; full UK driving licence."),
            extra={"vacancy_closed": False, "closed_checked_at": "2026-12-23T22:00:00+00:00"},
        )
        decs, rmap, _ = dedup.resolution_map_detailed([card], [])
        hm = await db.upsert_jobs(conn, [card], rmap, decisions=decs)
        job_id = hm[decs[0]["card_hash"]][0]
        await db.upsert_cv(conn, {
            "id": "cv_geo", "filename": cv_path.name, "path": str(cv_path),
            "full_text": ("BSc Geology. MSc Computer Science (in progress, expected 2027). "
                          "Full UK driving licence. Ground investigation experience."),
            "tags": "['engineering_geology']", "doc_type": "cv", "purpose": "engineering_geology",
        })
        await conn.commit()

    mcp, _ = create_server(s)
    profile_mod.update_profile(s, SYNTHETIC_UPDATES, source="test-suite")
    started = _payload(await mcp.call_tool("start_application", {
        "job_id": job_id, "cv_id": "cv_geo", "user_confirmed": True,
    }))
    assert started["ok"] is True
    plan = started["plan"]
    assert plan["profile_loaded"] is True
    assert plan["applicant_profile"]["values"]["preferred_pronouns"] == "They/Them"
    assert plan["applicant_profile"]["values"]["max_travel_percentage"] == 75
    assert plan["applicant_profile"]["employer_specific"].get("previously_employed") is False
    assert plan["applicant"]["notice_period"] == "2 weeks"
    assert plan["applicant"]["still_in_education"] is True  # derived from in-progress Master's
    assert plan["applicant"]["right_to_work_uk"] is True
    questions = plan["questions_for_user"]
    assert len(questions) == 1, questions
    assert "salary" in questions[0].lower()
    assert any("does not change search" in c.lower() for c in plan.get("cautions") or [])
