"""v0.5.6 workflow gates: mandatory evaluate_jobs completion check and
secondary-only user ranking weights."""
from __future__ import annotations

import json
from pathlib import Path

from work_researcher import evaluation
from work_researcher import persistence as db
from work_researcher.config import load_settings
from work_researcher.domain import SearchParams
from work_researcher.server import create_server

CV_TEXT = (
    "Test Candidate\nBSc in Geology - Test University (2016)\n"
    "PROFILE\nPython, SQL, Excel, Git. Full UK driving licence. "
    "Unrestricted right to work in the UK. English - working proficiency (B2).\n"
    "EXPERIENCE | Graduate Geologist | Test Ground Ltd\n"
    "8 years ground investigation, geotechnical site investigation, borehole logging, "
    "soil sampling and technical reporting.\n"
)
JOB_DESC = (
    "Graduate Geologist / Geotechnical Engineer. Join our ground investigation team to "
    "deliver site investigation projects across the UK. You will supervise boreholes, "
    "log soil and rock, collect samples, prepare factual and interpretive reports and "
    "work safely on site. Requirements: BSc in Geology or Geotechnical Engineering; "
    "experience in ground investigation, borehole logging and soil sampling; full UK "
    "driving licence; unrestricted right to work in the UK; good English communication. "
    "This is a training and development role with structured mentoring, career "
    "progression and professional chartership support. Salary competitive, permanent "
    "contract. The role sits within a supportive professional team delivering projects "
    "across the region with clear processes, documented records and reliable delivery "
    "for clients and stakeholders. Requirements: relevant technical background, safe "
    "working practices and accurate reporting. Posted 2026-12-20."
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
    s.db_path = s.data_dir / "v056_workflow.db"
    return s


async def _seed(tmp_path: Path):
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_geo", "filename": "Test_Candidate_CV.docx",
            "path": "cvs/Test_Candidate_CV.docx", "full_text": CV_TEXT,
            "doc_type": "cv", "purpose": "engineering_geology",
        })
        await db.upsert_cv(conn, {
            "id": "cv_data", "filename": "Test_Candidate_Data.docx",
            "path": "cvs/Test_Candidate_Data.docx",
            "full_text": "Data Engineer Python SQL pipelines analytics.",
            "doc_type": "cv", "purpose": "data_engineering",
        })
        now = "2026-12-25T10:00:00+00:00"
        await conn.execute(
            """INSERT OR REPLACE INTO jobs (id, content_hash, first_seen, last_seen, source,
                   source_job_id, url, apply_url, title, company, location_text, salary_raw,
                   salary_min, salary_max, salary_period, work_from_home, description,
                   posted_at, fetched_at, latitude, longitude, extra)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "job_workflow_geo", "job_workflow_geo", now, now, "reed", "wf1",
                "https://example.test/jobs/wf1", "https://example.test/jobs/wf1",
                "Graduate Geologist", "Test Ground Ltd", "Blackpool", None, None, None,
                "year", None, JOB_DESC, now, now, 53.8175, -3.0357,
                json.dumps({"vacancy_closed": False, "closed_checked_at": now}),
            ),
        )
        params = SearchParams(query="graduate geologist", cv_id="cv_geo",
                              role_domain="engineering_geology")
        pin = {"cv_id": "cv_geo", "role_domain": "engineering_geology",
               "filename": "Test_Candidate_CV.docx", "mode": "explicit",
               "pinned_for_search_id": True}
        await db.create_search(conn, "sch_workflow", params, {"cv_pinning": pin})
        await db.add_search_results(conn, "sch_workflow", [("job_workflow_geo", 50.0, 1)])
        await conn.commit()
    return s


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    return json.loads(raw) if isinstance(raw, str) else raw


async def test_completion_check_requires_current_evidence_matrix(tmp_path: Path) -> None:
    s = await _seed(tmp_path)
    mcp, _ = create_server(s)
    pending = _payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": "sch_workflow", "job_ids": ["job_workflow_geo"],
        "completion_check": True,
    }))
    rc = pending["research_completion"]
    assert pending["ok"] is False
    assert rc["status"] == "needs_evaluation"
    assert rc["unevaluated_job_ids"] == ["job_workflow_geo"]
    assert "evaluate_jobs" in rc["next_action"]

    evaluated = _payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": "sch_workflow", "job_ids": ["job_workflow_geo"],
        "compact": True,
    }))
    assert evaluated["evaluated"] == 1
    assert evaluated.get("research_completion", {}).get("status") == "complete"
    done = _payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": "sch_workflow", "job_ids": ["job_workflow_geo"],
        "completion_check": True,
    }))
    assert done["ok"] is True
    assert done["research_completion"]["status"] == "complete"
    assert done["research_completion"]["evaluated_current"] == 1

    # Changing the job description invalidates the cached evaluation.
    async with db.connect(s.db_path) as conn:
        await conn.execute(
            "UPDATE jobs SET description=? WHERE id=?",
            (JOB_DESC + " Updated requirement: immediate start required.", "job_workflow_geo"),
        )
        await conn.commit()
    stale = _payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": "sch_workflow", "job_ids": ["job_workflow_geo"],
        "completion_check": True,
    }))
    assert stale["ok"] is False
    assert stale["research_completion"]["status"] == "needs_evaluation"
    assert stale["research_completion"]["stale_or_wrong_cv_job_ids"] == ["job_workflow_geo"]


async def test_completion_check_accepts_insufficient_evidence_with_reason(tmp_path: Path) -> None:
    s = await _seed(tmp_path)
    async with db.connect(s.db_path) as conn:
        await conn.execute(
            "UPDATE jobs SET description=? WHERE id=?",
            ("Short stub advert.", "job_workflow_geo"),
        )
        await conn.commit()
    mcp, _ = create_server(s)
    ev = _payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": "sch_workflow", "job_ids": ["job_workflow_geo"], "compact": False,
    }))
    cards = [c for g in (ev.get("groups") or {}).values() for c in g]
    assert cards and (cards[0].get("match") or {}).get("match_status") == "insufficient_evidence"
    done = _payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": "sch_workflow", "job_ids": ["job_workflow_geo"], "completion_check": True,
    }))
    assert done["ok"] is True
    assert done["research_completion"]["status"] == "complete"
    assert done["research_completion"]["insufficient_evidence_job_ids"] == ["job_workflow_geo"]


async def test_completion_check_requires_search_id(tmp_path: Path) -> None:
    s = await _seed(tmp_path)
    mcp, _ = create_server(s)
    err = _payload(await mcp.call_tool("evaluate_jobs", {
        "job_ids": ["job_workflow_geo"], "completion_check": True,
    }))
    assert err["code"] == "search_id_required"


def test_user_ranking_weights_are_secondary_and_never_promote_hard_blocks() -> None:
    components = {
        "pay": {"known": True, "rating": 90, "weight": 30},
        "benefits": {"known": True, "rating": 70, "weight": 10},
        "career": {"known": True, "rating": 80, "weight": 25},
        "arrangement": {"known": True, "rating": 60, "weight": 15},
        "location": {"known": True, "rating": 50, "weight": 5},
        "direction": {"known": True, "rating": 70, "weight": 15},
    }
    cards = [
        {
            "job_id": "job_good", "title": "Good", "company": "A", "group": "suitable_now",
            "practical_group": "recommended", "candidate_match": 86,
            "opportunity_confirmed": 80, "opportunity_potential": 88,
            "match": {"hard_block": False, "opportunity_components": components},
        },
        {
            "job_id": "job_blocked", "title": "Blocked", "company": "B", "group": "excluded",
            "practical_group": "not_recommended", "candidate_match": 99,
            "opportunity_confirmed": 99, "opportunity_potential": 99,
            "match": {"hard_block": True, "opportunity_components": components},
        },
        {
            "job_id": "job_promising", "title": "Promising", "company": "C",
            "group": "needs_clarification", "practical_group": "promising_verification_required",
            "candidate_match": 76, "opportunity_confirmed": 70, "opportunity_potential": 88,
            "match": {"hard_block": False, "opportunity_components": components},
        },
    ]
    before = json.dumps(cards, sort_keys=True)
    res = evaluation.compute_user_ranking(cards, {
        "qualification": 25, "financial_attractiveness": 30,
        "career_prospects": 20, "rotation": 15, "visa": 10,
    })
    assert json.dumps(cards, sort_keys=True) == before  # never mutates evidence cards
    assert res["weights"] == {"qualification": 25.0, "financial": 30.0, "career": 20.0,
                              "rotation": 15.0, "visa": 10.0}
    assert res["excluded_hard_blocks"] == ["job_blocked"]
    assert "never changes scores" in res["note"]
    ids = [x["job_id"] for x in res["order"]]
    assert "job_blocked" not in ids
    assert ids[0] == "job_good"
    assert res["order"][0]["secondary_rank"] == 1
    assert res["order"][1]["secondary_rank"] == 2
    assert res["order"][0]["practical_group"] == "recommended"
    assert res["order"][1]["practical_group"] == "promising_verification_required"


async def test_user_ranking_weights_appear_in_evaluate_jobs_snapshot(tmp_path: Path) -> None:
    s = await _seed(tmp_path)
    mcp, _ = create_server(s)
    out = _payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": "sch_workflow", "job_ids": ["job_workflow_geo"],
        "compact": False,
        "constraints": {"preferences": {"user_ranking_weights": {
            "qualification": 25, "financial": 30, "career": 20, "rotation": 15, "visa": 10,
        }}},
    }))
    ur = out["user_ranking"]
    assert ur["weights"]["qualification"] == 25.0
    assert ur["weights"]["financial"] == 30.0
    assert ur["order"][0]["job_id"] == "job_workflow_geo"
    assert "hard" not in json.dumps(ur).lower() or "never changes" in ur["note"]
    assert out["constraints_split"]["preferences"]["user_ranking_weights"]["qualification"] == 25
