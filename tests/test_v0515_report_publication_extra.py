"""Additional v0.5.15 Job Review publication tests: contexts, permutations,
incomplete text, 20+ requirements, partial updates, retry/restart and errors."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_v0515_report_publication import (  # noqa: E402
    CV_DATA, CV_GEO, _desc_data, _desc_geo, _enrich_draft, _payload, _seed_search, _settings,
)

from work_researcher import job_report as jr  # noqa: E402
from work_researcher import persistence as db  # noqa: E402
from work_researcher.server import create_server  # noqa: E402


@pytest.mark.asyncio
async def test_constraints_context_and_input_permutation_deterministic(tmp_path: Path) -> None:
    s = _settings(tmp_path, profile_id="andrew_remniow")
    good = {
        "job_id": "job_direct", "title": "Graduate Data Engineer", "rank": 1,
        "description": _desc_data("Graduate Data Engineer"), "url": "https://example.test/jobs/direct",
    }
    agency = {
        "job_id": "job_agency", "title": "Data Analyst", "rank": 2,
        "company": "Mystery Recruiter",
        "description": _desc_data("Data Analyst").replace(
            "This is a direct employer vacancy.", "We are recruiting on behalf of our client."),
        "url": "https://example.test/jobs/agency",
    }
    mcp = await _seed_search(
        s, search_id="sch_ctx", cv_id="cv_data", cv_text=CV_DATA,
        role_domain="data_engineering", query="Data Engineer",
        jobs=[good, agency], constraints={},
    )
    target = {"mandatory": {"direct_employer_only": True, "exclude_agencies": True}}
    prep = _payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": ["sch_ctx"], "top_n": 5, "constraints": target,
    }))
    assert prep["ok"], prep
    assert prep["order"] == ["job_direct"]
    conn = sqlite3.connect(s.db_path)
    draft = json.loads(conn.execute(
        "SELECT payload FROM job_report_drafts WHERE draft_id=?", (prep["draft_id"],),
    ).fetchone()[0])
    eff, _meta = jr._normalize_target_constraints(target, s)
    thash = jr._constraints_hash(eff)
    assert draft["jobs"]["job_direct"]["provenance"]["constraints_hash"] == thash
    # A snapshot exists under the target hash; contexts are never mixed.
    rows = conn.execute(
        "SELECT id, payload FROM response_snapshots WHERE kind='search_evaluated_card' AND id LIKE ?",
        ("evc_sch_ctx_cv_data_%",),
    ).fetchall()
    hashes = {json.loads(r[1])["constraints_hash"][:10] for r in rows}
    assert thash[:10] in hashes
    reg = next(r for r in draft["registry"] if r["job_id"] == "job_agency")
    assert reg["disposition"] in ("excluded", "excluded_from_final")
    assert "direct_employer" in reg["reason"]

    # Input-order permutation (search_ids / constraint key order) is deterministic
    # and reuses the same draft context.
    prep_rev = _payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": ["sch_ctx"], "top_n": 5,
        "constraints": {"exclude_agencies": True, "direct_employer_only": True},
    }))
    assert prep_rev["ok"] and prep_rev["order"] == prep["order"]
    assert prep_rev["draft_id"] == prep["draft_id"]
    # Two-track input order independence.
    geo_job = {"job_id": "job_g2", "title": "Graduate Engineering Geologist", "rank": 1,
               "description": _desc_geo("Graduate Engineering Geologist"),
               "url": "https://example.test/jobs/g2"}
    await _seed_search(s, search_id="sch_g2", cv_id="cv_geo", cv_text=CV_GEO,
                       role_domain="engineering_geology", query="Engineering Geologist",
                       jobs=[geo_job], constraints={})
    await _seed_search(s, search_id="sch_d2", cv_id="cv_data", cv_text=CV_DATA,
                       role_domain="data_engineering", query="Data Engineer", jobs=[good],
                       constraints={})
    p1 = _payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": ["sch_g2", "sch_d2"], "top_n": 5, "constraints": target,
    }))
    p2 = _payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": ["sch_d2", "sch_g2"], "top_n": 5, "constraints": target,
    }))
    assert p1["ok"] and p2["ok"] and p1["order"] == p2["order"] and p1["draft_id"] == p2["draft_id"]


@pytest.mark.asyncio
async def test_incomplete_stub_is_excluded_without_inventing_fields(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    stub = {
        "job_id": "job_stub", "title": "Software Test Engineer", "rank": 1,
        "description": "Short fragment. Apply on Keywordise. Full job description on employer site.",
        "url": "https://example.test/jobs/stub", "salary_raw": None, "salary_min": None,
        "salary_max": None, "salary_period": None,
    }
    mcp = await _seed_search(
        s, search_id="sch_stub", cv_id="cv_data", cv_text=CV_DATA,
        role_domain="data_engineering", query="QA Engineer", jobs=[stub], evaluate=False,
    )
    await mcp.call_tool("evaluate_jobs", {
        "search_id": "sch_stub", "job_ids": ["job_stub"], "compact": False, "constraints": {},
    })
    prep = _payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": ["sch_stub"], "top_n": 10,
    }))
    assert prep["ok"] and prep["count"] == 0 and prep["order"] == []
    assert prep["coverage"] in ("partial", "unknown")
    conn = sqlite3.connect(s.db_path)
    draft = json.loads(conn.execute(
        "SELECT payload FROM job_report_drafts WHERE draft_id=?", (prep["draft_id"],),
    ).fetchone()[0])
    reg = next(r for r in draft["registry"] if r["job_id"] == "job_stub")
    assert reg["disposition"] in ("excluded_from_final", "excluded")
    assert any(w in reg["reason"].lower() for w in ("описан", "семантическ", "доказательств", "недостаточно"))
    assert "job_stub" not in draft["jobs"]
    assert "Software Test Engineer" not in json.dumps(draft["jobs"], ensure_ascii=False)


@pytest.mark.asyncio
async def test_twenty_plus_requirements_batched_update_and_unknown_field_errors(tmp_path: Path, monkeypatch) -> None:
    s = _settings(tmp_path)
    skills = [f"Skill{i:02d}" for i in range(1, 23)]
    cv = "Test Candidate\nBSc Geology\n" + ", ".join(skills) + "\nFull UK driving licence.\n"
    desc = (
        "Graduate Data Engineer. You will build data pipelines and reporting for our own team. "
        "Requirements: Essential: " + "; ".join(skills) + ". Desirable: Git. "
        "This is a direct employer vacancy. Salary £40,000 per year. "
        "Hybrid working: 2 days per week in the office, 3 days from home. "
        + ("Our team delivers reliable services and documented processes for stakeholders. " * 5)
    )
    rows = [
        {"original_text": sk, "normalized": sk, "category": "B", "status": "VERIFIED_MATCH",
         "evidence_quote": sk, "evidence_source": "cv", "rationale": f"CV confirms {sk}."}
        for sk in skills
    ]
    job = {
        "job_id": "job_manyreq", "title": "Graduate Data Engineer", "rank": 1,
        "description": desc, "url": "https://example.test/jobs/manyreq",
        "salary_raw": "£40,000 per year", "salary_min": 40000, "salary_max": 40000,
        "salary_period": "year",
    }
    mcp = await _seed_search(s, search_id="sch_many", cv_id="cv_data", cv_text=cv,
                             role_domain="data_engineering", query="Data Engineer", jobs=[job],
                             assessments={"job_manyreq": {"requirements": rows}})
    prep = _payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": ["sch_many"], "top_n": 10,
    }))
    assert prep["ok"] and prep["count"] == 1, prep
    detail = _payload(await mcp.call_tool("publish_job_report", {
        "action": "get", "draft_id": prep["draft_id"], "job_ids": ["job_manyreq"],
        "include_descriptions": True, "include_matrix": True,
    }))
    refs = detail["jobs"][0]["requirements_reference"]
    assert len(refs) >= 22
    items = list(dict.fromkeys(
        f"Требование работодателя: {r.get('normalized') or r.get('original_text')}."
        for r in refs
    ))
    assert len(items) >= 22

    bad = _payload(await mcp.call_tool("publish_job_report", {
        "action": "update", "draft_id": prep["draft_id"], "updates": [
            {"job_id": "job_typo", "summary_ru": "Вы будете сопровождать данные. " * 5},
            {"job_id": "job_manyreq", "summry_ru": "Опечатка", "rank": 2,
             "candidate_match": 100, "work_mode": "bad", "source_url": "https://evil.example/x"},
        ],
    }))
    raw_errors = bad.get("errors") or bad.get("validation_errors") or []
    assert len(raw_errors) >= 4, bad
    paths = {e.get("path", "") for e in raw_errors}
    assert any("job_typo" in (e.get("path", "") + " " + e.get("reason", "")) for e in raw_errors)
    assert any(p.endswith("summry_ru") for p in paths)
    assert any(p.endswith("rank") for p in paths)
    assert any(p.endswith("candidate_match") for p in paths)
    assert any(p.endswith("work_mode") for p in paths)
    assert any(p.endswith("source_url") for p in paths)

    summary_ru = (
        "Вы будете готовить и проверять данные, поддерживать конвейеры обработки "
        "и формировать отчётность для команды. Ожидается аккуратное документирование "
        "результатов и сотрудничество с заказчиками."
    )
    up1 = _payload(await mcp.call_tool("publish_job_report", {
        "action": "update", "draft_id": prep["draft_id"], "updates": [{
            "job_id": "job_manyreq",
            "summary_ru": summary_ru,
            "why_ru": "Подтверждены обязанности по обработке данных и гибридный график в Блэкпуле.",
            "check_ru": "Сначала уточнить: уточните у работодателя статус вакансии и размер команды.",
            "requirements": {"coverage": "complete", "required": items[:11],
                              "preferred": [], "unspecified": []},
        }],
    }))
    assert not (up1.get("errors") or up1.get("error_count")), up1
    up2 = _payload(await mcp.call_tool("publish_job_report", {
        "action": "update", "draft_id": prep["draft_id"], "updates": [{
            "job_id": "job_manyreq",
            "requirements": {"coverage": "complete", "required": items[:11],
                              "preferred": [], "unspecified": items[11:]},
        }],
    }))
    assert not (up2.get("errors") or up2.get("error_count")) and up2.get("status") == "ready", up2

    posted = []

    async def fake_http(base_url, key, body, **kwargs):
        posted.append(body)
        rid = "44444444-4444-4444-8444-444444444444"
        return {"ok": True, "status_code": 201, "attempts": 1, "payload": {
            "report_id": rid, "url": f"{base_url}/r/{rid}", "job_count": 1,
            "created_at": "2026-12-27T00:10:00Z"}}

    monkeypatch.setattr(jr, "publish_http", fake_http)
    monkeypatch.setenv("JOB_REVIEW_PUBLISH_KEY", "k")
    pub = _payload(await mcp.call_tool("publish_job_report", {
        "action": "publish", "draft_id": prep["draft_id"],
    }))
    assert pub["ok"] and pub["job_count"] == 1
    body = json.loads(posted[0].decode("utf-8"))
    req = body["jobs"][0]["requirements"]
    total = len(req["required"]) + len(req["preferred"]) + len(req["unspecified"])
    assert total >= 22 and req["coverage"] == "complete"
