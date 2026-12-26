"""v0.5.14 ranking/selection controls: calibrated CM/OV, all-findings triage,
full queue pagination and the independent owner shortlist."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from work_researcher import evaluation, selection
from work_researcher import evidence_match as em
from work_researcher import persistence as db
from work_researcher.config import load_settings
from work_researcher.server import create_server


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
        '[browser]\nheadless = true\nchannel = "msedge"\ntimeout_ms = 8000\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir.mkdir(parents=True, exist_ok=True)
    s.cv_dir.mkdir(parents=True, exist_ok=True)
    s.db_path = s.data_dir / "v0514_selection.db"
    return s


def _payload(result):
    return json.loads(result.content[0].text)


def test_cm_bands_inclusive_and_decide_before_rounding() -> None:
    assert selection.cm_band(90.0)[0] == "excellent"
    assert selection.cm_band(89.999)[0] == "good"
    assert selection.cm_band(80.0)[0] == "good"
    assert selection.cm_band(79.999)[0] == "realistic"
    assert selection.cm_band(70.0)[0] == "realistic"
    assert selection.cm_band(60.0)[0] == "conditional"
    assert selection.cm_band(59.999)[0] == "low_priority"


def test_cm_calibrated_coverage_credits_unknown_zero() -> None:
    desc_info = {"is_full": True, "truncated": False, "heading_truncated": False}
    rows = [
        {"category": "B", "status": "VERIFIED_MATCH", "normalized": "Python", "evidence_quote": "Python"},
        {"category": "B", "status": "TRANSFERABLE_MATCH", "normalized": "SQL", "evidence_quote": "SQL"},
        {"category": "B", "status": "PARTIAL_MATCH", "normalized": "Docker", "evidence_quote": "Docker"},
        {"category": "B", "status": "LEARNABLE_GAP", "normalized": "Azure", "evidence_quote": None},
        {"category": "B", "status": "LEARNABLE_GAP", "normalized": "Java", "requirement_type": "employer_trained_skill"},
        {"category": "B", "status": "LEARNABLE_GAP", "normalized": "C#", "requirement_type": "employer_trained_skill",
         "employer_training_justification": "Employer provides a 12-week paid C# bootcamp with assessed projects"},
        {"category": "D", "status": "UNKNOWN", "normalized": "Kubernetes"},
    ]
    sc = em._score_rows(rows, desc_info)
    earned = 5 * (1.0 + 0.85 + 0.60 + 0.40 + 0.85 + 0.90)
    expected = round(earned / 31.0 * 100.0, 1)
    assert sc["candidate_match_exact"] == expected
    assert sc["unknown_weight"] == 1.0  # UNKNOWN stays in denominator with zero points
    assert sc["coverage_credit_rates"]["PARTIAL_MATCH"] == 0.60
    assert selection.additional_potential_points(
        {"opportunity_confirmed": 70, "opportunity_potential": 90, "match": {}}
    ) == 5.0


def test_opportunity_weights_and_unknown_salary_is_neutral() -> None:
    assert selection.OV_FACTOR_WEIGHTS == {
        "pay": 25.0, "career": 25.0, "direction": 25.0,
        "arrangement": 10.0, "location": 10.0, "benefits": 5.0,
    }
    desc = (
        "Trainee Data Engineer. You will build data pipelines, ETL and SQL reporting. "
        "Structured training, dedicated mentor and clear career progression. Hybrid 2 days in office."
    )
    unknown = evaluation._opportunity_assessment(
        title="Trainee Data Engineer", desc=desc,
        salary={"source": "unknown", "annual_min": None, "annual_max": None, "currency": None, "evidence": None},
        work_mode="hybrid", location_status="ok", is_full=True,
    )
    low_pay = evaluation._opportunity_assessment(
        title="Trainee Data Engineer", desc=desc + " Salary £22,000 per year.",
        salary={"source": "advertised", "annual_min": 22000, "annual_max": 22000, "currency": "GBP", "evidence": "£22,000"},
        work_mode="hybrid", location_status="ok", is_full=True,
    )
    assert unknown["confirmed"] >= low_pay["confirmed"]  # missing salary is not a penalty
    assert not any("compensation" in x or "salary" in x for x in unknown["potential_basis"])
    assert unknown["components"]["pay"]["known"] is False
    assert unknown["components"]["direction"]["weight"] == 25.0


def test_procurement_keywords_do_not_misclassify_geologist() -> None:
    desc = (
        "Engineering Geologist. You will supervise ground investigation, log soil and rock, "
        "work with suppliers and contractors, and hold a full UK driving licence to visit sites. "
        "Prepare factual geotechnical reports and coordinate site sampling."
    )
    rating, _ev, label = evaluation._opp_direction_rating("Engineering Geologist", desc)
    assert rating >= 75 and "procurement" not in label
    contradiction, _ = evaluation.classification_contradiction("Engineering Geologist", desc)
    assert contradiction is False


def test_main_text_and_salary_components_filter_foreign_cards_and_non_base_money() -> None:
    desc = (
        "Graduate Data Engineer. Build Python SQL data pipelines and dashboards. "
        "Salary £35,000 per year. Structured training budget £2,000. "
        "Daily expenses £5,000 project allowance. Company bonus scheme. "
        "\nRelated jobs\nData Engineer at Other Co — Salary £95,000 per year. "
        "Required: Python, SQL. Apply now."
    )
    clean = evaluation.clean_description(desc)
    assert "£95,000" not in clean and "Other Co" not in clean
    sal = evaluation._extract_salary(
        {"salary_raw": "£35,000 per year", "salary_min": 35000, "salary_max": 35000,
         "salary_period": "year", "extra": json.dumps({"salary_source": "employer"})},
        clean,
    )
    assert sal["source"] == "advertised" and sal["annual_min"] == 35000
    assert sal["fixed_amount"] is True and sal["base_salary_confirmed"] is True
    assert sal["conflict"] is None
    assert sal["compensation_breakdown"]["training_budget"]
    assert sal["compensation_breakdown"]["travel_compensation"]

    est = evaluation._extract_salary(
        {"salary_raw": "£36,782 per year (Adzuna estimate)", "salary_min": 36782.6,
         "salary_max": 36782.6, "salary_period": "year", "extra": json.dumps({"salary_source": "aggregator_estimate"})},
        "Engineering Geologist East Acton / Coventry. Salary Estimate: £36,782 per year. "
        "Daily expenses £5,000 project allowance. Base salary DOE.",
    )
    assert est["source"] == "aggregator_estimate" and est["base_salary_confirmed"] is False
    assert est["compensation_breakdown"]["travel_compensation"]
    assert not any("4,000" in x for x in est["compensation_breakdown"]["travel_compensation"])

    day = evaluation._extract_salary(
        {"salary_raw": "£400 per day", "salary_min": 400, "salary_max": 400,
         "salary_period": "day", "extra": json.dumps({"salary_source": "employer"})},
        "Contract Data Engineer. Day rate £400 per day.",
    )
    assert day["is_day_rate"] is True and day["base_annual_min"] is None


def test_multiple_office_options_extracted() -> None:
    opts = evaluation.extract_location_options(
        "Our hubs in Warrington, Exeter, and Bristol support water projects.",
        "North West",
    )
    assert set(["Warrington", "Exeter", "Bristol"]).issubset(set(opts))


def test_every_unique_job_gets_preliminary_decision_and_queue_paginates_all() -> None:
    jobs = []
    for i in range(27):
        jobs.append({
            "id": f"job_q{i:02d}", "title": f"Data Engineer {i}",
            "company": "Region Data Ltd", "source": "reed", "source_job_id": str(i),
            "url": f"https://example.test/{i}", "location_text": "Blackpool",
            "description": "Junior Data Engineer with Python SQL pipelines, structured training provided, local hybrid.",
            "salary_raw": "£36,000 per year", "salary_min": 36000, "salary_max": 36000,
            "salary_period": "year", "extra": json.dumps({"salary_source": "employer", "location_status": "ok", "work_mode": "hybrid"}),
            "search_rank": i + 1, "search_score": 95 - i * 0.1,
        })
    # Duplicate identical publication, already-applied, and clearly low-priority.
    jobs.append({**jobs[0], "id": "job_dup", "source_job_id": "dup", "search_rank": 99,
                 "url": "https://example.test/dup", "source": "adzuna"})
    jobs.append({**jobs[1], "id": "job_applied", "title": "Applied Data Engineer", "source_job_id": "app",
                 "company": "Applied Co", "search_rank": 100})
    jobs.append({
        "id": "job_low", "title": "Regional Sales Director", "company": "Sales Co",
        "source": "reed", "source_job_id": "low", "url": "https://example.test/low",
        "location_text": "London", "description": "Senior sales leadership, 10 years experience.",
        "salary_raw": None, "salary_min": None, "salary_max": None, "salary_period": None,
        "extra": "{}", "search_rank": 101, "search_score": 10,
    })
    state = selection.build_selection_state(
        search_id="sch_sel", jobs=jobs, evaluations_current=set(), evaluation_info={},
        applied_ids={"job_applied"}, query="Data Engineer", role_domain="data_engineering",
    )
    assert state["total_unique"] == 30
    assert all(item["decision"] for item in state["decisions"])
    counts = state["decision_counts"]
    assert counts.get("duplicate") == 1 and counts.get("confirmed_exclusion") == 1
    assert counts.get("needs_review") == 27 and counts.get("low_priority") == 1
    dup = next(x for x in state["decisions"] if x["job_id"] == "job_dup")
    assert dup["primary_job_id"] == "job_q00"
    assert state["queue_total"] == 27
    p1 = selection.paginate_queue(state["queue"], offset=0, limit=20)
    p2 = selection.paginate_queue(state["queue"], offset=20, limit=20)
    assert p1["returned"] == 20 and p1["has_more"] is True and p1["next_offset"] == 20
    assert p2["returned"] == 7 and p2["has_more"] is False and p2["next_offset"] is None
    assert {x["job_id"] for x in p1["items"] + p2["items"]} == {f"job_q{i:02d}" for i in range(27)}
    # Deterministic under input-order shuffle.
    state2 = selection.build_selection_state(
        search_id="sch_sel", jobs=list(reversed(jobs)), evaluations_current=set(), evaluation_info={},
        applied_ids={"job_applied"}, query="Data Engineer", role_domain="data_engineering",
    )
    assert state2["queue_ids"] == state["queue_ids"]


def test_owner_shortlist_separate_from_legacy_filters_dedup_and_formula() -> None:
    def card(jid, title, employer, cm, ov, pot, *, rec=False, practical="not_recommended", conf="low"):
        return {
            "job_id": jid, "title": title, "company": employer, "url": f"https://x/{jid}",
            "location_text": "Blackpool", "work_mode": "hybrid", "salary_raw": "£40,000",
            "salary_source": "advertised", "salary_annual_min": 40000, "salary_annual_max": 40000,
            "candidate_match": int(cm), "candidate_match_exact": cm,
            "candidate_match_band": selection.cm_band(cm)[0],
            "opportunity_confirmed": ov, "opportunity_value": ov, "opportunity_potential": pot,
            "recommended": rec, "practical_group": practical, "match_confidence": conf,
            "cv_id": "cv_data", "cv_filename": "Data.docx", "description_length": 800,
            "description_hash": f"hash-{jid}", "gates": [], "history_status": "none",
            "match": {"hard_block": False, "match_status": "evaluated", "confidence": conf,
                      "unknown_conditions": [], "matches": ["Python", "SQL"]},
        }
    weak_legacy = card("job_a", "Data Engineer", "Alpha Ltd", 85.0, 80.0, 90.0)
    legacy_ok = card("job_b", "Data Engineer", "Beta Ltd", 82.0, 84.0, 88.0, rec=True, practical="recommended", conf="high")
    same_role_a = card("job_c1", "Data Engineer", "Gamma Ltd", 84.0, 82.0, 85.0)
    same_role_b = card("job_c2", "Data Engineer", "Gamma Ltd", 80.0, 80.0, 84.0)
    same_role_a["description_fingerprint"] = same_role_b["description_fingerprint"] = "same-gamma-role"
    blocked = card("job_hb", "Data Engineer", "Blocked Ltd", 99.0, 99.0, 99.0)
    blocked["match"]["hard_block"] = True
    out = selection.build_owner_shortlist(
        [weak_legacy, legacy_ok, same_role_a, same_role_b, blocked], top_n=5, include_reserve=True,
    )
    ids = [x["job_id"] for x in out["top"]]
    assert "job_a" in ids and "job_b" in ids  # legacy recommended=false does not hide
    assert "job_hb" not in ids
    assert sum(1 for j in ids if j in ("job_c1", "job_c2")) == 1  # same role family one slot
    assert out["top"][0]["job_id"] == "job_c1" or out["top"][0]["job_id"] == "job_a"
    # Formula: 55% CM + 35% confirmed OV + additional potential capped at 10.
    a_entry = next(x for x in out["top"] if x["job_id"] == "job_a")
    expected_add = min(10.0, max(0.0, 90.0 - 80.0) * selection.ADDITIONAL_POTENTIAL_GAP_FACTOR)
    assert a_entry["additional_potential"] == expected_add
    assert a_entry["owner_rank_score"] == round(0.55 * 85.0 + 0.35 * 80.0 + expected_add, 1)
    out5 = selection.build_owner_shortlist([weak_legacy, legacy_ok], top_n=5)
    assert out5["top_n"] == 5 and len(out5["top"]) == 2  # actual number, no weak padding
    assert selection.build_owner_shortlist([weak_legacy], top_n=99)["top_n"] == 10
    assert selection.build_owner_shortlist([weak_legacy], top_n=1)["top_n"] == 5


@pytest.mark.asyncio
async def test_completion_queue_exposes_last_five_and_exact_total(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    await db.init_db(s.db_path)
    async with db.connect(s.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_data", "filename": "Data.docx", "path": "cvs/Data.docx",
            "full_text": "Python SQL data pipelines.", "doc_type": "cv", "purpose": "data_engineering",
        })
        await conn.execute(
            "INSERT INTO searches (id,created_at,query,params,stats) VALUES (?,datetime('now'),?,?,?)",
            ("sch_queue", "Data Engineer",
             json.dumps({"query": "Data Engineer", "cv_id": "cv_data", "role_domain": "data_engineering"}),
             json.dumps({"cv_pinning": {"cv_id": "cv_data", "role_domain": "data_engineering"}})),
        )
        for i in range(25):
            jid = f"job_q_{i:02d}"
            await conn.execute(
                """INSERT INTO jobs (id,content_hash,first_seen,last_seen,source,source_job_id,url,
                       title,company,location_text,description,extra)
                   VALUES (?,?,datetime('now'),datetime('now'),'reed',?,?,?,?,?,?,?)""",
                (jid, f"h{i}", str(i), f"https://x/{jid}", f"Graduate Data Engineer {i}",
                 "Queue Employer", "Blackpool",
                 "Data Engineer Python SQL data pipelines. Graduate role with structured training.",
                 json.dumps({"salary_source": "employer", "location_status": "ok"})),
            )
            await conn.execute(
                "INSERT INTO search_results (search_id,job_id,score,rank,is_new,novelty) VALUES (?,?,?,?,1,'new')",
                ("sch_queue", jid, 90 - i * 0.1, i + 1),
            )
        await conn.commit()
    mcp, _ = create_server(s)
    first = _payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": "sch_queue", "completion_check": True, "queue_limit": 20,
    }))
    rc = first["research_completion"]
    assert rc["promising_boundary_unverified_count"] == 25
    q1 = rc["promising_boundary_queue"]
    assert q1["total"] == 25 and q1["returned"] == 20 and q1["has_more"] is True
    assert q1["next_offset"] == 20
    second = _payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": "sch_queue", "completion_check": True,
        "queue_offset": q1["next_offset"], "queue_limit": 20,
    }))
    q2 = second["research_completion"]["promising_boundary_queue"]
    assert q2["returned"] == 5 and q2["has_more"] is False and q2["next_offset"] is None
    all_ids = [x["job_id"] for x in q1["items"] + q2["items"]]
    assert len(all_ids) == len(set(all_ids)) == 25
    assert set(f"job_q_{i:02d}" for i in range(20, 25)).issubset(set(all_ids))
    assert second["research_completion"]["full_search_status"] == "needs_selection_review"
