"""v0.3.0 regression tests covering all audited defects:

1. Unified vacancy identity & dedup (Groundtech vs IGE, Looped Energy,
   Tetra Tech Engineering Geologist vs Graduate 57118/78400001918 vs 57117,
   positive controls).
2. Document classification (cv vs cover_letter vs supporting_statement vs
   certificate), full single-CV reading, draft cv_id update, Reed conflict guard.
3. Unified check_applied (confirmed vs possible, never ALREADY APPLIED on fuzzy).
4. Seller classification (agencies vs geology/engineering consultancies).
5. Requirements matching (cookie stub -> unknown, empty -> unknown, broken
   fragments filtered, ACA context guard).
6. Geo / work_mode (benefits WFH != remote, uk_wide keeps distance metadata,
   unknown work_mode beyond daily commute -> unknown, field salary threshold).
7. Civil Service misclassification guard (Manchester City / Dover != CSJ).
8. Providers (Adzuna params have no work_from_home & distance in km, salary
   estimate tagging; Reed local HTML URL + pagination; Totaljobs challenge
   shell detection; Jooble ProviderSkip not_configured; Work Hub fetch skip).
9. Unified search pipeline (search_jobs cache invalidation on commute_only ->
   uk_wide, is_new persisted across pagination, description_excerpt populated,
   requirements_status persisted, submit_job_observations partial batch error
   handling & per-item source).
10. MCP stdio protocol round-trip (version >= 0.3, 31+ tools) & profile isolation.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from work_researcher import (
    __version__,
    cvmanager,
    dedup,
    geo,
    requirements,
    seller,
    statement,
    tracker,
)
from work_researcher import persistence as db
from work_researcher.config import load_settings
from work_researcher.domain import JobCard, SearchParams
from work_researcher.providers import adzuna, govuk_workhub, jooble, reed, totaljobs
from work_researcher.providers.base import ProviderSkip, SearchQuery
from work_researcher.server import _cache_signature, create_server


@asynccontextmanager
async def _tmp_db(tmp_path: Path):
    path = tmp_path / "test.db"
    async with db.connect(path) as conn:
        yield conn, path


# ------------------------------------------------------------------ 1. dedup ----

def test_groundtech_and_ige_never_merge() -> None:
    gt = JobCard(
        source="indeed",
        url="https://uk.indeed.com/viewjob?jk=265f863fd3502c64",
        title="Graduate Geo-Environmental Engineer",
        company="Groundtech Consulting",
        location_text="Leigh, Greater Manchester",
        description="Phase 1 desk studies in Leigh.",
    )
    ige = JobCard(
        source="indeed",
        url="https://uk.indeed.com/viewjob?jk=b47eeb76b671876c",
        title="Graduate Geo-Environmental Engineer",
        company="IGE Consulting",
        location_text="Manchester",
        description="Geo-environmental role in Manchester.",
    )
    decisions, _, merged = dedup.resolution_map_detailed([gt, ige], [])
    assert merged == 0
    assert decisions[0]["canonical_hash"] != decisions[1]["canonical_hash"]


def test_tetra_tech_roles_and_req_ids_stay_separate() -> None:
    senior_or_general = JobCard(
        source="adzuna",
        source_job_id="5953421678",
        url="https://www.adzuna.co.uk/jobs/details/5953421678",
        title="Engineering Geologist",
        company="Tetra Tech",
        location_text="Manchester",
    )
    grad_57118 = JobCard(
        source="linkedin",
        source_job_id="4472797930",
        url="https://tetratech.referrals.selectminds.com/tetra-tech-europe/jobs/graduate-engineering-geologist-57118",
        title="Graduate Engineering Geologist",
        company="Tetra Tech (Coffey Geotechnics)",
        location_text="Manchester, Harrogate or Reading, UK",
        description="Job Number: 78400001918. Graduate Engineering Geologist start 2027.",
    )
    grad_57117 = JobCard(
        source="linkedin",
        url="https://tetratech.referrals.selectminds.com/tetra-tech-europe/jobs/graduate-geotechnical-engineer-57117",
        title="Graduate Geotechnical Engineer",
        company="Tetra Tech",
        location_text="Manchester",
    )
    decisions, _, merged = dedup.resolution_map_detailed([senior_or_general, grad_57118, grad_57117], [])
    assert merged == 0
    hashes = {d["canonical_hash"] for d in decisions}
    assert len(hashes) == 3


def test_same_title_company_location_salary_distinct_ids_never_collide() -> None:
    a = JobCard(
        source="indeed",
        url="https://uk.indeed.com/viewjob?jk=aaaa1111bbbb2222",
        title="Data Engineer",
        company="Acme Corp",
        location_text="Manchester",
        salary_min=35000.0,
    )
    b = JobCard(
        source="indeed",
        url="https://uk.indeed.com/viewjob?jk=cccc3333dddd4444",
        title="Data Engineer",
        company="Acme Corp",
        location_text="Manchester",
        salary_min=35000.0,
    )
    decisions, _, merged = dedup.resolution_map_detailed([a, b], [])
    assert merged == 0
    assert decisions[0]["canonical_hash"] != decisions[1]["canonical_hash"]


def test_positive_control_same_indeed_jk_vjk_merges() -> None:
    a = JobCard(
        source="indeed",
        url="https://uk.indeed.com/viewjob?jk=e42afb5673c650d4&utm_source=x&from=web",
        title="Junior Digital Systems & Lab Integration Engineer",
        company="Looped Energy Communities",
        location_text="Manchester",
    )
    b = JobCard(
        source="indeed",
        url="https://uk.indeed.com/jobs?q=engineer&vjk=e42afb5673c650d4&fbclid=abc",
        title="Junior Digital Systems & Lab Integration Engineer",
        company="Looped Energy Communities",
        location_text="Manchester (Hybrid)",
    )
    decisions, _, merged = dedup.resolution_map_detailed([a, b], [])
    assert merged == 1
    assert decisions[0]["canonical_hash"] == decisions[1]["canonical_hash"]


async def test_looped_energy_no_false_applied_and_multiple_urls_preserved(tmp_path: Path) -> None:
    async with _tmp_db(tmp_path) as (conn, _):
        gt = JobCard(
            source="indeed",
            url="https://uk.indeed.com/viewjob?jk=265f863fd3502c64",
            title="Graduate Geo-Environmental Engineer",
            company="Groundtech Consulting",
            location_text="Leigh",
            description="Groundtech description.",
        )
        looped = JobCard(
            source="indeed",
            url="https://uk.indeed.com/viewjob?jk=e42afb5673c650d4",
            title="Junior Digital Systems & Lab Integration Engineer",
            company="Looped Energy Communities",
            location_text="Manchester",
            description="Looped Energy description.",
        )
        decs, rmap, _ = dedup.resolution_map_detailed([gt, looped], [])
        hm = await db.upsert_jobs(conn, [gt, looped], rmap, decisions=decs)
        gt_id = hm[decs[0]["card_hash"]][0]
        looped_id = hm[decs[1]["card_hash"]][0]
        app_gt = await db.create_application(conn, gt_id, None, None)
        await db.update_application(conn, app_gt, status="submitted")

        # Before applying to Looped: zero confirmed matches
        cat_before = await db.find_applications_categorized(
            conn, url=looped.url, title=looped.title, company=looped.company, source="indeed"
        )
        assert cat_before["confirmed"] == []

        # Fuzzy-only similarity MUST NOT become confirmed match
        cat_fuzzy = await db.find_applications_categorized(
            conn, url="https://uk.indeed.com/viewjob?jk=9999999999999999",
            title="Graduate Geo-Environmental Engineer",
            company="Groundtech Consulting",
            source="indeed",
        )
        assert cat_fuzzy["confirmed"] == []

        # After applying to Looped: matches only Looped
        app_lp = await db.create_application(conn, looped_id, None, None)
        await db.update_application(conn, app_lp, status="submitted")
        cat_after = await db.find_applications_categorized(
            conn, url=looped.url, title=looped.title, company=looped.company, source="indeed"
        )
        assert [m["id"] for m in cat_after["confirmed"]] == [app_lp]

        # Multiple URLs from same source preserved in job_source_urls
        dup_reed = JobCard(
            source="indeed",
            url="https://uk.indeed.com/jobs?vjk=e42afb5673c650d4",
            title="Junior Digital Systems & Lab Integration Engineer",
            company="Looped Energy Communities",
            location_text="Manchester",
        )
        await db.upsert_jobs(conn, [dup_reed], decisions=[{**decs[1]}])
        srcs = await db.job_sources(conn, decs[1]["canonical_hash"])
        assert len(srcs) >= 2


# ------------------------------------------------------------------ 2. docs & cv ----

def test_document_classification_excludes_letters_and_statements() -> None:
    assert cvmanager.classify_document("Andrew_CV_Data_Engineering.docx", "Work experience\nEducation\nTechnical skills\nPython SQL ETL")[0] == "cv"
    assert cvmanager.classify_document("Andrew_Cover_Letter_Amentum.docx", "Dear Hiring Team, I am writing to apply")[0] == "cover_letter"
    assert cvmanager.classify_document("Brookhouse_DA_Supporting_Statement.docx", "Supporting statement for Data Analyst")[0] == "supporting_statement"
    assert cvmanager.classify_document("NARIC_Certificate.pdf", "Certificate of comparability")[0] == "certificate"


async def test_recommend_cv_excludes_cover_letters_and_draft_swap(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        '[general]\ndata_dir = "data"\ncv_dir = "cvs"\n'
        '[applicant]\nfull_name = "Test Candidate"\nstill_in_education = false\n',
        encoding="utf-8",
    )
    settings = load_settings(cfg_file)
    settings.data_dir = tmp_path / "data"
    settings.cv_dir = tmp_path / "cvs"
    settings.db_path = settings.data_dir / "test.db"

    async with db.connect(settings.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_letter",
            "filename": "Cover_Letter_Amentum.docx",
            "path": str(tmp_path / "Cover_Letter_Amentum.docx"),
            "full_text": "Dear Hiring Team, Python SQL Data Engineering ETL Airflow dbt " * 20,
            "tags": "['data_engineering']",
            "doc_type": "cover_letter",
            "purpose": "cover_letter",
        })
        await db.upsert_cv(conn, {
            "id": "cv_sw",
            "filename": "Candidate_CV_Software_Engineering.docx",
            "path": str(tmp_path / "Candidate_CV_Software_Engineering.docx"),
            "full_text": "MSc Computer Science (2026 - present)\nWork Experience\nEducation\nPython FastAPI QA testing git pytest",
            "tags": "['software_engineering']",
            "doc_type": "cv",
            "purpose": "software_engineering",
        })
        await db.upsert_cv(conn, {
            "id": "cv_geo",
            "filename": "Candidate_CV_Engineering_Geology.docx",
            "path": str(tmp_path / "Candidate_CV_Engineering_Geology.docx"),
            "full_text": "BSc Geology\nWork Experience\nEducation\nBorehole logging site investigation geotechnical",
            "tags": "['engineering_geology', 'geology']",
            "doc_type": "cv",
            "purpose": "engineering_geology",
        })

        recs = await cvmanager.recommend_cv(conn, {"title": "Graduate Software Engineer", "description": "Python QA testing"}, limit=3)
        assert all(r["cv_id"] != "cv_letter" for r in recs)
        assert recs[0]["cv_id"] == "cv_sw"

        recs_geo = await cvmanager.recommend_cv(conn, {"title": "Graduate Engineering Geologist", "description": "Ground investigation borehole logging"}, limit=3)
        assert recs_geo[0]["cv_id"] == "cv_geo"

        # Start draft & detect still_in_education conflict
        card = JobCard(source="reed", url="https://www.reed.co.uk/jobs/test/123456", title="Graduate Software Engineer", company="Dover", location_text="Preston")
        decs, rmap, _ = dedup.resolution_map_detailed([card], [])
        hm = await db.upsert_jobs(conn, [card], rmap, decisions=decs)
        jid = hm[decs[0]["card_hash"]][0]

        res1 = await tracker.start_application(conn, settings, jid, cv_id="cv_geo", user_confirmed=True)
        assert res1["ok"] is True
        app_id = res1["plan"]["application_id"]
        # Updating cv_id on existing draft MUST NOT create a second application
        res2 = await tracker.start_application(conn, settings, jid, cv_id="cv_sw", user_confirmed=True)
        assert res2["ok"] is True and res2["already_exists"] is True and res2["cv_updated"] is True
        assert res2["application_id"] == app_id
        # Reject selecting a cover letter as CV
        res_bad = await tracker.start_application(conn, settings, jid, cv_id="cv_letter", user_confirmed=True)
        assert res_bad["ok"] is False

        # Conflict detection: still_in_education=False vs MSc 2026-present
        card2 = JobCard(source="reed", url="https://www.reed.co.uk/jobs/test/789012", title="Software Engineer", company="Acme", location_text="Preston")
        decs2, rmap2, _ = dedup.resolution_map_detailed([card2], [])
        hm2 = await db.upsert_jobs(conn, [card2], rmap2, decisions=decs2)
        res3 = await tracker.start_application(conn, settings, hm2[decs2[0]["card_hash"]][0], cv_id="cv_sw", user_confirmed=True)
        assert any("still_in_education" in q for q in res3["plan"]["questions_for_user"])


# ------------------------------------------------------------------ 3. seller ----

def test_seller_catches_agencies_and_keeps_consultancies() -> None:
    for agency in (
        "Elevate Technology Group",
        "Candour Solutions",
        "The Talent Acquisition Partnership",
        "PWS Recruitment",
        "PWS",
    ):
        pb, _reason, conf = seller.classify_detailed(agency, "Great role")
        assert pb == "agency" and conf == "confirmed", f"Expected agency for {agency}, got {pb}/{conf}"

    # Description phrase "working with a" / "our client"
    pb, _, _ = seller.classify_detailed("Mystery Ltd", "We are working with a leading fintech client.")
    assert pb == "agency"

    # Engineering consultancies must NOT be flagged as agencies
    for firm in ("Groundtech Consulting", "IGE Consulting", "Arcadis", "Tetra Tech", "RSK Group"):
        pb, _, conf = seller.classify_detailed(firm, "Join our geo-environmental team.")
        assert pb != "agency", f"False agency for {firm}"
        # On a board without direct ATS URL, should be 'unknown'/'unverified', NOT blindly assumed confirmed employer
        assert pb == "unknown" and conf == "unverified"

    # Direct ATS portal URL confirms direct employer
    pb, _, conf = seller.classify_detailed(
        "Arcadis", "Ground investigation role", url="https://ebcs.fa.em2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/46438"
    )
    assert pb == "employer" and conf == "confirmed"


# ------------------------------------------------------------------ 4. requirements ----

def test_requirements_cookie_stub_and_empty_give_unknown() -> None:
    assert requirements.match_requirements(requirements.extract_requirements(""), "BSc Geology")["status"] == "unknown"
    assert requirements.match_requirements(requirements.extract_requirements("We use cookies to improve experience."), "BSc Geology")["status"] == "unknown"
    assert requirements.match_requirements(requirements.extract_requirements("Exciting opportunity joining a friendly team developing innovative things in a collaborative environment across multiple business units."), "BSc Geology")["status"] == "unknown"


def test_requirements_filters_broken_fragments_and_aca_noise() -> None:
    jd = (
        "Essential requirements:\n"
        "- A degree in a relevant discipline\n"
        "- A degree in any subject\n"
        "- Working in an academic environment (ACA not relevant)\n"
        "You will also build SQL pipelines and Python services for our data platform."
    )
    reqs = requirements.extract_requirements(jd)
    vals = [r["value"].lower() for r in reqs["hard"]]
    assert not any(v in ("degree in a", "degree in any") for v in vals)
    assert not any(r["value"] == "ACA" for r in reqs["hard"])


# ------------------------------------------------------------------ 5. geo & statement ----

def test_geo_benefits_wfh_not_remote_and_uk_wide_preserves_distance() -> None:
    desc_benefits = (
        "Office-based role in London, 5 days in office.\n"
        "Benefits: pension, healthcare, occasional work from home, 25 days holiday."
    )
    assert geo.classify_work_mode("Data Analyst", desc_benefits) != "remote"

    # uk_wide still computes straight_line distance and does not force 'ok' on far on-site
    ev = geo.evaluate_location(
        work_mode="on_site",
        job_lat=51.5074, job_lon=-0.1278, job_location="London",
        home_lat=53.8175, home_lon=-3.0357, home_location="Blackpool",
        max_commute_miles=40, willing_to_relocate=False,
        location_policy="uk_wide",
        daily_commute_miles=25, occasional_commute_miles=50,
    )
    assert ev["distance_miles"] is not None and ev["distance_miles"] > 150
    assert ev["distance_type"] == "straight_line"
    assert ev["location_status"] == "mismatch"

    # Unknown work mode beyond daily commute -> unknown (needs clarification)
    ev_unk = geo.evaluate_location(
        work_mode=None,
        job_lat=53.4808, job_lon=-2.2426, job_location="Manchester",
        home_lat=53.8175, home_lon=-3.0357, home_location="Blackpool",
        max_commute_miles=40, willing_to_relocate=False,
        daily_commute_miles=25, occasional_commute_miles=50,
    )
    assert ev_unk["location_status"] == "unknown"

    # Field threshold: aggregator estimate does NOT pass > £35,000 rule
    ev_est = geo.evaluate_location(
        work_mode="field",
        job_lat=52.4862, job_lon=-1.8904, job_location="Birmingham",
        home_lat=53.8175, home_lon=-3.0357, home_location="Blackpool",
        max_commute_miles=40, willing_to_relocate=False,
        salary_min=40000, salary_source="aggregator_estimate",
        expenses_paid=True, field_min_salary=35000, field_requires_expenses=True,
    )
    assert ev_est["location_status"] == "unknown"


def test_manchester_city_and_dover_not_misclassified_as_civil_service() -> None:
    mc = {
        "source": "adzuna",
        "title": "Graduate Software Engineer",
        "company": "Manchester City FC",
        "url": "https://www.adzuna.co.uk/jobs/details/6001475446",
        "description": "Adzuna nav menu: Civil Service jobs | DWP | HMRC. Real JD: build Python APIs.",
    }
    assert statement.is_civil_service(mc) is False
    method, _, _ = tracker._apply_method(mc)
    assert method != "civil_service_form"
    assert method in tracker.PLAYBOOKS


# ------------------------------------------------------------------ 6. providers ----

def test_providers_fixes() -> None:
    # Adzuna: NO work_from_home param, miles converted to km
    p = adzuna.build_params(
        SearchQuery({"query": "Data Engineer", "location": "Preston", "radius_miles": 25, "work_from_home": True, "limit_per_source": 25}),
        "id", "key",
    )
    assert "work_from_home" not in p
    assert p["distance"] == round(25 * 1.60934)

    # Reed: local URL + proximity + page
    u = reed.build_html_url(SearchQuery({"query": "Data Engineer", "location": "Preston", "radius_miles": 25}), page=2)
    assert "data-engineer-jobs-in-preston" in u
    assert "proximity=25" in u
    assert "pageno=2" in u
    assert "hideTrainingJobs=true" in u

    # Totaljobs: detects Akamai challenge shell
    assert totaljobs.is_challenge_page("<!DOCTYPE html><title>Challenge Validation</title><script>cp_clge_done()</script>") is True
    assert totaljobs.is_challenge_page("<html>" + "a" * 10000 + "</html>") is False


async def test_jooble_and_workhub_skip_cleanly() -> None:
    with pytest.raises(ProviderSkip) as exc_j:
        await jooble.fetch(SearchQuery({"query": "Data Engineer"}), {})
    assert exc_j.value.status == "not_configured"

    with pytest.raises(ProviderSkip) as exc_w:
        await govuk_workhub.fetch(SearchQuery({"query": "Data Engineer", "location": "Blackpool"}), {})
    assert exc_w.value.status == "browser_required"


# ------------------------------------------------------------------ 7. cache & pipeline ----

def test_cache_signature_differs_on_location_policy() -> None:
    p1 = SearchParams(query="Field Geologist", location="UK", location_policy="commute_only")
    p2 = SearchParams(query="Field Geologist", location="UK", location_policy="uk_wide")
    assert _cache_signature(p1, "andrew", "1:t1") != _cache_signature(p2, "andrew", "1:t1")
    # Also differs on CV fingerprint change
    assert _cache_signature(p1, "andrew", "1:t1") != _cache_signature(p1, "andrew", "2:t2")


async def test_observations_partial_batch_is_new_and_description_excerpt(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        '[general]\ndata_dir = "data"\ncv_dir = "cvs"\n'
        '[applicant]\nfull_name = "Test"\nhome_location = "Blackpool"\n',
        encoding="utf-8",
    )
    settings = load_settings(cfg_file)
    settings.data_dir = tmp_path / "data"
    settings.cv_dir = tmp_path / "cvs"
    settings.db_path = settings.data_dir / "obs.db"

    mcp, _ = create_server(settings)
    assert __version__ == "0.5.14"
    tools = await mcp.list_tools()
    assert len(tools) >= 31

    # Invoke submit_job_observations with 1 invalid row + 2 valid mixed-source rows
    res = await mcp.call_tool("submit_job_observations", {
        "observations": [
            {"source": "indeed", "title": "Graduate Data Engineer", "company": "TestTech Ltd", "url": "https://uk.indeed.com/viewjob?jk=1111aaaa2222bbbb", "location_text": "Remote UK", "description": "Fully remote Python SQL ETL data engineering pipeline role with great mentorship."},
            {"bad_row": True},  # missing source -> must NOT kill valid rows!
            {"source": "linkedin", "title": "Junior Software Developer", "company": "OtherCo", "url": "https://www.linkedin.com/jobs/view/9988776655", "location_text": "Preston", "description": "Python software developer role in Preston working on web APIs and automated tests."},
        ],
        "query": "Data Engineer",
    })
    payload = json.loads(res.content[0].text) if hasattr(res, "content") else res
    if isinstance(payload, tuple):
        payload = payload[0]
    assert payload["stored"] == 2
    assert payload["invalid"] == 1
    assert payload["by_source"] == {"indeed": 1, "linkedin": 1}
    assert payload["new_jobs"] == 2
    sid = payload["search_id"]

    # Page the stored run: verify is_new=True, description_excerpt populated, requirements_status present
    page_res = await mcp.call_tool("search_jobs", {"search_id": sid})
    page = json.loads(page_res.content[0].text) if hasattr(page_res, "content") else page_res
    if isinstance(page, tuple):
        page = page[0]
    assert page["total"] == 2
    for row in page["results"]:
        assert row["is_new"] is True
        assert row["description_excerpt"] is not None
        assert row["requirements_status"] in ("match", "gap", "unknown")

    # list_stored_jobs by search_id & company without SQL
    ls_res = await mcp.call_tool("list_stored_jobs", {"search_id": sid, "company": "TestTech"})
    ls = json.loads(ls_res.content[0].text) if hasattr(ls_res, "content") else ls_res
    if isinstance(ls, tuple):
        ls = ls[0]
    assert ls["total"] == 1
    assert ls["jobs"][0]["company"] == "TestTech Ltd"
