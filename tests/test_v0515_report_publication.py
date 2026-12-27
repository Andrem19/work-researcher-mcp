"""v0.5.15 Job Review PWA publication pipeline tests (prepare/get/update/publish).

All tests use isolated temporary SQLite databases and a mocked transport; no
real network POSTs occur here.  Integration against the real PWA validator and
a local PWA test receiver lives in tests/test_v0515_pwa_integration.py.
"""
from __future__ import annotations

import copy
import json
import sqlite3
import sys
from pathlib import Path

import pytest

from work_researcher import job_report as jr
from work_researcher import persistence as db
from work_researcher import selection, seller
from work_researcher.config import load_settings
from work_researcher.server import create_server

CV_DATA = (
    "Test Candidate\nBSc Geology - Test University (2016)\n"
    "PROFILE\nPython, SQL, Power BI, Excel, Git. Data pipelines and ETL. "
    "Unrestricted right to work in the UK. Full UK driving licence.\n"
    "EXPERIENCE\nData Engineer at Test Data Ltd (2018-2026): built data pipelines, "
    "SQL reporting and Power BI dashboards; ground investigation data support; borehole logging.\n"
)
CV_GEO = (
    "Test Candidate\nBSc Geology - Test University (2016)\n"
    "PROFILE\nFull UK driving licence. Unrestricted right to work in the UK. Python, SQL. "
    "Ground investigation, borehole logging and soil sampling.\n"
    "EXPERIENCE\nGraduate Geologist at Test Ground Ltd (2018-2026): ground investigation, "
    "borehole logging, soil sampling, factual reporting; Python data processing.\n"
)


def _settings(tmp_path: Path, *, profile_id: str | None = None):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[general]\ndata_dir = "{(tmp_path / "data").as_posix()}"\n'
        f'cv_dir = "{(tmp_path / "cvs").as_posix()}"\n'
        '[applicant]\nfull_name = "Test Candidate"\nemail = "candidate@example.test"\n'
        'phone = "+447000000000"\nhome_location = "Blackpool"\nhome_postcode = "FY2 9JF"\n'
        'max_commute_miles = 50\ndaily_commute_miles = 25\noccasional_commute_miles = 50\n'
        'right_to_work = "Yes, I have the right to work in the UK"\n'
        '[evaluation]\nexcellent_match = 95\nstrong_match = 90\nstrategic_min_match = 80\n'
        'strategic_min_opportunity = 85\nlow_match_threshold = 80\n'
        '[browser]\nheadless = true\nchannel = "msedge"\ndefault_timeout_ms = 8000\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir.mkdir(parents=True, exist_ok=True)
    s.cv_dir.mkdir(parents=True, exist_ok=True)
    s.db_path = s.data_dir / "report_publication.db"
    if profile_id:
        s.profile_id = profile_id
        s.profile_name = "Andrew Remniow" if profile_id == "andrew_remniow" else profile_id
    return s


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    return json.loads(raw) if isinstance(raw, str) else raw


async def _seed_cv(conn, cv_id: str, filename: str, purpose: str, text: str) -> None:
    await db.upsert_cv(conn, {
        "id": cv_id, "filename": filename, "path": f"cvs/{filename}",
        "full_text": text, "doc_type": "cv", "purpose": purpose,
    })


def _desc_data(title: str, extra: str = "", skill_line: str = "") -> str:
    line = skill_line or "Python, SQL, Power BI, BSc Geology and full UK driving licence"
    return (
        f"{title}. Join our own team as a {title} in Blackpool. You will build and maintain "
        f"data pipelines, prepare SQL reporting and Power BI dashboards, check data quality and "
        f"support delivery for operational teams. Requirements: Essential: {line}. "
        f"Desirable: Git. This is a direct employer vacancy. Salary £38,000 per year. "
        f"Hybrid working: 2 days per week in the office, 3 days from home. "
        f"{extra} "
        "Our team documents processes, reviews deliveries and works with stakeholders across "
        "the organisation to deliver reliable services and continuous improvement every week. "
        "We provide structured mentoring, training and career progression opportunities."
    )


def _desc_geo(title: str, extra: str = "", skill_line: str = "") -> str:
    line = skill_line or "BSc Geology, full UK driving licence, ground investigation and borehole logging"
    return (
        f"{title}. Join our own team as a {title} in Blackpool. You will supervise ground "
        f"investigation, log boreholes and soil samples, prepare factual reports and work safely "
        f"on site with clients and project teams. Requirements: Essential: {line}. "
        f"Desirable: Python. This is a direct employer vacancy. Salary £37,000 per year. "
        f"Hybrid working: 2 days per week in the office, 3 days from home. {extra} "
        "Our geotechnical team delivers site investigation projects across the region with "
        "documented records, safe working practices and reliable reporting for clients. "
        "We provide structured mentoring, chartership support and career progression opportunities."
    )


def _assessments(jid: str, kind: str, *, extra_rows: list[dict] | None = None) -> dict:
    if kind == "geo":
        rows = [
            {"original_text": "BSc Geology", "normalized": "BSc Geology", "category": "B",
             "status": "VERIFIED_MATCH", "evidence_quote": "BSc Geology", "evidence_source": "cv",
             "rationale": "CV confirms BSc Geology."},
            {"original_text": "ground investigation", "normalized": "ground investigation", "category": "B",
             "status": "VERIFIED_MATCH", "evidence_quote": "ground investigation", "evidence_source": "cv",
             "rationale": "CV confirms ground investigation."},
            {"original_text": "borehole logging", "normalized": "borehole logging", "category": "B",
             "status": "VERIFIED_MATCH", "evidence_quote": "borehole logging", "evidence_source": "cv",
             "rationale": "CV confirms borehole logging."},
        ]
    else:
        rows = [
            {"original_text": "Python", "normalized": "Python", "category": "B",
             "status": "VERIFIED_MATCH", "evidence_quote": "Python", "evidence_source": "cv",
             "rationale": "CV confirms Python."},
            {"original_text": "SQL", "normalized": "SQL", "category": "B",
             "status": "VERIFIED_MATCH", "evidence_quote": "SQL", "evidence_source": "cv",
             "rationale": "CV confirms SQL."},
            {"original_text": "Power BI", "normalized": "Power BI", "category": "B",
             "status": "VERIFIED_MATCH", "evidence_quote": "Power BI", "evidence_source": "cv",
             "rationale": "CV confirms Power BI."},
        ]
    if extra_rows:
        rows.extend(extra_rows)
    return {"requirements": rows}


async def _seed_search(
    settings, *,
    search_id: str,
    cv_id: str,
    cv_text: str,
    role_domain: str,
    query: str,
    jobs: list[dict],
    constraints: dict | None = None,
    evaluate: bool = True,
    assessments: dict[str, dict] | None = None,
    page_snapshot: bool = True,
):
    """Insert a search with explicit jobs, evaluate semantic assessments, link raw page snapshot."""
    mcp, _ = create_server(settings)
    async with db.connect(settings.db_path) as conn:
        await _seed_cv(conn, cv_id, f"CV_{cv_id}.docx", role_domain, cv_text)
        for j in jobs:
            extra = {"salary_source": j.get("salary_source", "employer"), "location_status": "ok"}
            extra.update(j.get("extra") or {})
            await conn.execute(
                """INSERT OR REPLACE INTO jobs
                   (id, content_hash, first_seen, last_seen, source, source_job_id, url, apply_url,
                    title, company, location_text, salary_raw, salary_min, salary_max, salary_period,
                    description, extra)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    j["job_id"], "hash_" + j["job_id"], "2026-12-26T10:00:00+00:00",
                    "2026-12-26T10:00:00+00:00", j.get("source", "reed"),
                    j.get("source_job_id", j["job_id"]), j["url"], j.get("apply_url"),
                    j["title"], j.get("company", "Direct Employer Ltd"), j.get("location", "Blackpool"),
                    j.get("salary_raw", "£38,000 per year"), j.get("salary_min", 38000),
                    j.get("salary_max", 38000), j.get("salary_period", "year"),
                    j["description"], json.dumps(extra),
                ),
            )
            await conn.execute(
                "INSERT OR REPLACE INTO search_results (search_id,job_id,score,rank,is_new,novelty) "
                "VALUES (?,?,?,?,1,'new')",
                (search_id, j["job_id"], 95 - len(j["job_id"]), j.get("rank", 1)),
            )
        await conn.execute(
            "INSERT OR REPLACE INTO searches (id, created_at, query, params, stats) VALUES (?,?,?,?,?)",
            (
                search_id, "2026-12-27T00:00:30+00:00", query,
                json.dumps({"query": query, "cv_id": cv_id, "role_domain": role_domain,
                            "location": "Blackpool"}),
                json.dumps({"cv_pinning": {"cv_id": cv_id, "role_domain": role_domain}, "providers": {}}),
            ),
        )
        await conn.commit()
    if evaluate and jobs:
        ass = assessments or {j["job_id"]: _assessments(j["job_id"], "geo" if role_domain == "engineering_geology" else "data") for j in jobs}
        res = _payload(await mcp.call_tool("evaluate_jobs", {
            "search_id": search_id,
            "job_ids": [j["job_id"] for j in jobs],
            "assessments": ass,
            "compact": False,
            "constraints": constraints or {},
        }))
        assert res.get("evaluated") == len(jobs), res
    if page_snapshot and jobs:
        async with db.connect(settings.db_path) as conn:
            cards = []
            for i, j in enumerate(jobs):
                cards.append({
                    "index": i, "source": j.get("source", "reed"),
                    "external_id": j["job_id"], "source_job_id": j["job_id"],
                    "url": j["url"], "title": j["title"],
                    "company": j.get("company", "Direct Employer Ltd"),
                    "outcomes": {search_id: {"outcome": "stored", "job_id": j["job_id"]}},
                })
            await conn.execute(
                "INSERT OR REPLACE INTO response_snapshots (id, kind, payload, created_at) VALUES (?,?,?,?)",
                (
                    f"page_{search_id}", "page_cards",
                    json.dumps({"schema": 1, "profile_id": settings.profile_id, "search_ids": [search_id],
                                "search_id": search_id, "status": "processed", "cards": cards}),
                    "2026-12-27T00:01:00+00:00",
                ),
            )
            await conn.commit()
    return mcp


def _req_item(norm: str) -> str:
    n = str(norm or "").strip()
    mapping = {
        "Python": "Опыт программирования на Python.",
        "SQL": "Опыт работы с SQL.",
        "Power BI": "Опыт работы с Power BI.",
        "BSc Geology": "Высшее образование по геологии (BSc Geology).",
        "full UK driving licence": "Полные водительские права Великобритании (full UK driving licence).",
        "ground investigation": "Опыт полевых изысканий (ground investigation).",
        "borehole logging": "Опыт описания скважин (borehole logging).",
        "Git": "Опыт работы с Git.",
        "Right to work": "Подтверждённое право на работу в Великобритании.",
    }
    if n in mapping:
        return mapping[n]
    return f"Требование работодателя: {n}."


async def _enrich_draft(mcp, draft_id: str, job_ids: list[str] | None = None) -> dict:
    status = _payload(await mcp.call_tool("publish_job_report", {
        "action": "get", "draft_id": draft_id,
    }))
    order = job_ids or list(status.get("order") or [])
    updates = []
    for jid in order:
        detail = _payload(await mcp.call_tool("publish_job_report", {
            "action": "get", "draft_id": draft_id, "job_ids": [jid],
            "include_descriptions": True, "include_matrix": True,
        }))
        job = (detail.get("jobs") or [])[0]
        refs = job.get("requirements_reference") or []
        buckets: dict[str, list[str]] = {"required": [], "preferred": [], "unspecified": []}
        seen: set[str] = set()
        for row in refs:
            norm = row.get("normalized") or row.get("original_text")
            if not norm:
                continue
            key = str(norm).lower().strip()
            if key in seen:
                continue
            seen.add(key)
            bucket = row.get("suggested_bucket") or "unspecified"
            if row.get("matrix_kind") == "condition" and bucket == "unspecified":
                bucket = "required"
            if bucket not in buckets:
                bucket = "unspecified"
            buckets[bucket].append(_req_item(str(norm)))
        fields = job.get("fields") or {}
        if fields.get("must_confirm") or job.get("must_confirm"):
            check = "Сначала уточнить: подтвердите обязательные условия и прямой статус работодателя перед решением."
        else:
            check = "Уточните у работодателя фактическую частоту поездок и условия оплаты переработок."
        updates.append({
            "job_id": jid,
            "summary_ru": (
                "Вы будете поддерживать рабочие процессы команды: готовить и проверять данные, "
                "автоматизировать отчётность и сопровождать результаты для внутренних заказчиков. "
                "От вас ожидают аккуратной документации, сотрудничества с коллегами и стабильной сдачи задач."
            ),
            "why_ru": "Подходит по подтверждённым обязанностям и условиям этой вакансии; указан понятный формат работы и развитие.",
            "check_ru": check,
            "requirements": {
                "coverage": "complete" if len(refs) and (job.get("provenance") or {}).get("semantic_used") else "partial",
                "required": buckets["required"],
                "preferred": buckets["preferred"],
                "unspecified": buckets["unspecified"],
            },
        })
    res = _payload(await mcp.call_tool("publish_job_report", {
        "action": "update", "draft_id": draft_id, "updates": updates,
    }))
    return res


@pytest.mark.asyncio
async def test_prepare_requires_completed_search_and_returns_concrete_errors(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    mcp, _ = create_server(s)
    out = _payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": ["sch_missing"],
    }))
    assert out["ok"] is False and out["code"] == "unknown_search_id"
    out2 = _payload(await mcp.call_tool("publish_job_report", {"action": "prepare"}))
    assert out2["ok"] is False and out2["code"] == "search_ids_required"


@pytest.mark.asyncio
async def test_single_track_prepare_enrich_publish_idempotent_and_restart(tmp_path: Path, monkeypatch) -> None:
    s = _settings(tmp_path)
    jobs = [
        {"job_id": f"job_d{i}", "title": f"Graduate Data Engineer {i}", "rank": i + 1,
         "description": _desc_data(f"Graduate Data Engineer {i}", extra="Python SQL Power BI data pipelines."),
         "url": f"https://example.test/jobs/d{i}", "salary_raw": "£38,000 per year",
         "salary_min": 38000, "salary_max": 38000, "salary_period": "year"}
        for i in range(10)
    ]
    mcp = await _seed_search(
        s, search_id="sch_data", cv_id="cv_data", cv_text=CV_DATA,
        role_domain="data_engineering", query="Data Engineer", jobs=jobs,
    )
    prep = _payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": ["sch_data"], "top_n": 10,
        "title": "Data Engineering в Blackpool", "area": "Blackpool, Великобритания",
    }))
    assert prep["ok"] and prep["count"] == 10 and prep["coverage"] == "complete"
    assert len(prep["order"]) == 10 and len(set(prep["order"])) == 10
    assert all(j["missing_fields"] for j in prep["jobs"])
    draft_id = prep["draft_id"]

    # Full description + full matrix available by job ID (not truncated).
    det = _payload(await mcp.call_tool("publish_job_report", {
        "action": "get", "draft_id": draft_id, "job_ids": [prep["order"][0]],
        "include_descriptions": True, "include_matrix": True,
    }))
    job0 = det["jobs"][0]
    assert job0["description"].startswith("Graduate Data Engineer")
    assert job0["provenance"]["semantic_used"] is True
    assert len(job0["requirements_reference"]) >= 3

    upd = await _enrich_draft(mcp, draft_id)
    assert upd["error_count"] == 0, upd["errors"]
    assert upd["status"] == "ready", upd

    # Publish through the tool; intercept HTTP and return a valid 201.
    posted: list[bytes] = []

    async def fake_http(base_url, key, body, *, external_report_id, **kwargs):
        posted.append(body)
        rid = "8db7d420-9335-478c-a4bf-edbc6c286f42"
        return {"ok": True, "status_code": 201, "attempts": 1, "payload": {
            "report_id": rid, "url": f"{base_url}/r/{rid}", "job_count": 10,
            "created_at": "2026-12-27T00:10:00Z",
        }}

    monkeypatch.setattr(jr, "publish_http", fake_http)
    monkeypatch.setenv("JOB_REVIEW_PUBLISH_KEY", "test-publish-key")
    monkeypatch.setenv("JOB_REVIEW_BASE_URL", "https://devbot.remart.ovh/job")
    pub = _payload(await mcp.call_tool("publish_job_report", {
        "action": "publish", "draft_id": draft_id,
    }))
    assert pub["ok"] and pub["published"] and pub["job_count"] == 10
    assert pub["url"] == "https://devbot.remart.ovh/job/r/8db7d420-9335-478c-a4bf-edbc6c286f42"
    assert len(posted) == 1
    body = json.loads(posted[0].decode("utf-8"))
    assert body["schema_version"] == "1.0" and body["is_demo"] is False
    assert [j["rank"] for j in body["jobs"]] == list(range(1, 11))
    assert all(j["candidate_match"] is not None and isinstance(j["candidate_match"], (int, float)) for j in body["jobs"])
    assert all(j["opportunity_value"] is not None for j in body["jobs"])
    assert all(j["summary_ru"] and j["why_ru"] and j["check_ru"] for j in body["jobs"])
    assert all(j["requirements"]["coverage"] == "complete" for j in body["jobs"])
    assert all(j["source_url"].startswith("https://example.test/jobs/") for j in body["jobs"])
    assert body["jobs"][0]["office_days_per_week"] == [2, 2]
    assert body["jobs"][0]["salary"]["kind"] == "employer"
    assert body["jobs"][0]["salary"]["minimum"] == 38000
    assert "candidate@example.test" not in posted[0].decode("utf-8")

    # Repeat publish returns the saved link without a new POST.
    pub2 = _payload(await mcp.call_tool("publish_job_report", {
        "action": "publish", "draft_id": draft_id,
    }))
    assert pub2["ok"] and pub2["reused"] is True and pub2["url"] == pub["url"] and len(posted) == 1
    # Repeated prepare for the completed selection set returns the same link.
    prep2 = _payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": ["sch_data"],
    }))
    assert prep2["ok"] and prep2.get("already_published") is True and prep2["url"] == pub["url"]

    # Explanation by the saved report numbering works after restart.
    mcp2, _ = create_server(s)
    expl = _payload(await mcp2.call_tool("publish_job_report", {
        "action": "get", "report_id": "8db7d420-9335-478c-a4bf-edbc6c286f42", "rank": 3,
    }))
    assert expl["ok"] and expl["jobs"][0]["rank"] == 3
    assert expl["jobs"][0]["job_id"] == prep["order"][2]
    assert expl["jobs"][0]["published_card"]["rank"] == 3
    assert expl["jobs"][0]["published_card"]["summary_ru"] == body["jobs"][2]["summary_ru"]


@pytest.mark.asyncio
async def test_less_than_five_and_empty_and_partial_coverage(tmp_path: Path, monkeypatch) -> None:
    s = _settings(tmp_path)
    jobs = [
        {"job_id": f"job_s{i}", "title": f"Graduate Data Engineer {i}", "rank": i + 1,
         "description": _desc_data(f"Graduate Data Engineer {i}"), "url": f"https://example.test/jobs/s{i}",
         "salary_min": 38000, "salary_max": 38000, "salary_period": "year"}
        for i in range(3)
    ]
    mcp = await _seed_search(
        s, search_id="sch_three", cv_id="cv_data", cv_text=CV_DATA,
        role_domain="data_engineering", query="Data Engineer", jobs=jobs,
    )
    prep = _payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": ["sch_three"], "top_n": 10,
    }))
    assert prep["ok"] and prep["count"] == 3 and prep["top_n"] == 10
    assert prep["coverage"] == "complete"

    # Empty result: a search with no results and no technical failure is an
    # honest empty report, not an error.
    async with db.connect(s.db_path) as conn:
        await conn.execute(
            "INSERT INTO searches (id,created_at,query,params,stats) VALUES (?,?,?,?,?)",
            ("sch_empty", "2026-12-27T00:00:00+00:00", "Rare Role",
             json.dumps({"query": "Rare Role", "cv_id": "cv_data", "role_domain": "data_engineering"}),
             json.dumps({"cv_pinning": {"cv_id": "cv_data", "role_domain": "data_engineering"},
                         "providers": {"reed": {"status": "empty", "ok": True}}})),
        )
        await conn.commit()
    empty_prep = _payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": ["sch_empty"], "top_n": 10,
    }))
    assert empty_prep["ok"] and empty_prep["count"] == 0 and empty_prep["order"] == []
    assert empty_prep["title"] and "вакансий" in empty_prep["coverage_note_ru"].lower()

    async def fake_empty(base_url, key, body, **kwargs):
        data = json.loads(body)
        assert data["jobs"] == []
        rid = "11111111-1111-4111-8111-111111111111"
        return {"ok": True, "status_code": 201, "attempts": 1, "payload": {
            "report_id": rid, "url": f"{base_url}/r/{rid}", "job_count": 0,
            "created_at": "2026-12-27T00:10:00Z"}}
    monkeypatch.setattr(jr, "publish_http", fake_empty)
    monkeypatch.setenv("JOB_REVIEW_PUBLISH_KEY", "k")
    pub = _payload(await mcp.call_tool("publish_job_report", {
        "action": "publish", "draft_id": empty_prep["draft_id"],
    }))
    assert pub["ok"] and pub["job_count"] == 0 and "Нашёл 0" in pub["suggested_answer"]

    # Technical failure before any results must not be published as "no market jobs".
    async with db.connect(s.db_path) as conn:
        await conn.execute(
            "INSERT INTO searches (id,created_at,query,params,stats) VALUES (?,?,?,?,?)",
            ("sch_failed", "2026-12-27T00:00:00+00:00", "Data Engineer",
             json.dumps({"query": "Data Engineer", "cv_id": "cv_data", "role_domain": "data_engineering"}),
             json.dumps({"cv_pinning": {"cv_id": "cv_data", "role_domain": "data_engineering"},
                         "providers": {"indeed": {"status": "challenge_required", "ok": False}}})),
        )
        await conn.commit()
    failed = _payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": ["sch_failed"],
    }))
    assert failed["ok"] is False and failed["code"] == "search_failed_before_results"


@pytest.mark.asyncio
async def test_combined_two_tracks_duplicates_reserve_and_cross_cv_choice(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    shared_geo_job = {
        "job_id": "job_shared", "title": "Geospatial Analyst", "rank": 1,
        "description": _desc_data("Geospatial Analyst", extra="Earth observation and GIS mapping for ground investigation teams."),
        "url": "https://example.test/jobs/shared",
    }
    geo_job = {
        "job_id": "job_geo1", "title": "Graduate Engineering Geologist", "rank": 1,
        "description": _desc_geo("Graduate Engineering Geologist"),
        "url": "https://example.test/jobs/geo1",
    }
    geo_dup = {
        "job_id": "job_geo1_office", "title": "Graduate Engineering Geologist", "rank": 2,
        "description": _desc_geo("Graduate Engineering Geologist"),  # same publication, office variant
        "url": "https://example.test/jobs/geo1-office", "location": "Preston",
    }
    data_job = {
        "job_id": "job_data1", "title": "Graduate Data Engineer", "rank": 1,
        "description": _desc_data("Graduate Data Engineer"),
        "url": "https://example.test/jobs/data1",
    }
    reserve_jobs = [
        {"job_id": f"job_res{i}", "title": f"Data Analyst {i}", "rank": 10 + i,
         "description": _desc_data(f"Data Analyst {i}", skill_line="Python, SQL, Power BI and BSc Geology"),
         "url": f"https://example.test/jobs/res{i}"}
        for i in range(3)
    ]
    # Geo track: job_shared evaluated deterministically (no semantic rows) with high CM;
    # data track: same job evaluated semantically with lower CM (54.8-like).
    geo_assess = {
        "job_geo1": _assessments("job_geo1", "geo"),
        "job_geo1_office": _assessments("job_geo1_office", "geo"),
        "job_shared": _assessments("job_shared", "geo", extra_rows=[
            {"original_text": "Geospatial Analyst", "normalized": "Geospatial Analyst", "category": "B",
             "status": "VERIFIED_MATCH", "evidence_quote": "BSc Geology", "evidence_source": "cv",
             "rationale": "CV confirms geology."},
        ]),
    }
    mcp = await _seed_search(
        s, search_id="sch_geo", cv_id="cv_geo", cv_text=CV_GEO,
        role_domain="engineering_geology", query="Engineering Geologist",
        jobs=[geo_job, geo_dup, shared_geo_job], assessments=geo_assess,
    )
    data_assess = {
        "job_data1": _assessments("job_data1", "data"),
        "job_shared": _assessments("job_shared", "data", extra_rows=[
            {"original_text": "GIS mapping", "normalized": "GIS mapping", "category": "B",
             "status": "PARTIAL_MATCH", "evidence_quote": "data pipelines", "evidence_source": "cv",
             "rationale": "Partial GIS evidence."},
        ]),
        **{f"job_res{i}": _assessments(f"job_res{i}", "data") for i in range(3)},
    }
    await _seed_search(
        s, search_id="sch_data2", cv_id="cv_data", cv_text=CV_DATA,
        role_domain="data_engineering", query="Environmental Data",
        jobs=[data_job, shared_geo_job, *reserve_jobs], assessments=data_assess,
    )
    prep = _payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": ["sch_geo", "sch_data2"], "top_n": 5,
    }))
    assert prep["ok"], prep
    assert len(prep["order"]) == 5 and len(set(prep["order"])) == 5
    # The same role/publication from two tracks shares one slot; merged offices keep locations.
    assert prep["order"].count("job_shared") == 1
    assert prep["order"].count("job_geo1") <= 1
    conn = sqlite3.connect(s.db_path)
    draft = json.loads(conn.execute(
        "SELECT payload FROM job_report_drafts WHERE draft_id=?", (prep["draft_id"],),
    ).fetchone()[0])
    shared_state = draft["jobs"].get("job_shared")
    assert shared_state is not None
    assert shared_state["provenance"]["cv_id"] == "cv_data"
    assert "Выбрана оценка" in shared_state["provenance"]["cv_choice_reason"]
    assert "соответствие обязанностям" in shared_state["provenance"]["cv_choice_reason"]
    assert "data_engineering" in shared_state["provenance"]["cv_choice_reason"]
    assert len(prep["order"]) <= 5
    # Reserve candidates are retained and documented.
    assert len(draft["reserve"]) >= 1
    # The office variant is collapsed into one slot, preserving merged offices.
    merged_rec = next((r for r in draft["registry"] if r["job_id"] == "job_geo1_office"), None)
    assert merged_rec is not None and merged_rec["disposition"] in ("merged", "reserve")
    if merged_rec["disposition"] == "merged":
        primary = draft["jobs"].get(merged_rec["merged_into"])
        if primary:
            assert "Preston" in (primary["base"]["locations"] or []) or "Blackpool" in (primary["base"]["locations"] or [])


@pytest.mark.asyncio
async def test_blocklist_normalization_and_direct_employer_default(tmp_path: Path) -> None:
    s = _settings(tmp_path, profile_id="andrew_remniow")
    good = {
        "job_id": "job_good", "title": "Graduate Data Engineer", "rank": 1,
        "description": _desc_data("Graduate Data Engineer", extra="Our own team hires directly."),
        "url": "https://example.test/jobs/good",
    }
    penguin = {
        "job_id": "job_penguin", "title": "Graduate Data Engineer", "rank": 2,
        "company": "Penguin Recruitment Ltd", "description": _desc_data("Graduate Data Engineer"),
        "url": "https://example.test/jobs/penguin",
    }
    books = {
        "job_id": "job_books", "title": "Data Analyst", "rank": 3,
        "company": "Penguin Books Ltd", "description": _desc_data("Data Analyst", extra="Our own team hires directly."),
        "url": "https://example.test/jobs/books",
    }
    agency_ad = {
        "job_id": "job_agency", "title": "Data Analyst", "rank": 4,
        "company": "Mystery Recruiter", "description": _desc_data("Data Analyst").replace(
            "This is a direct employer vacancy.", "We are recruiting on behalf of our client. This is an employment agency."
        ),
        "url": "https://example.test/jobs/agency",
    }
    mcp = await _seed_search(
        s, search_id="sch_block", cv_id="cv_data", cv_text=CV_DATA,
        role_domain="data_engineering", query="Data Engineer",
        jobs=[good, penguin, books, agency_ad],
    )
    async with db.connect(s.db_path) as conn:
        await db.blocklist_add(conn, "company", "Penguin Recruitment", "owner veto")
        await db.blocklist_add(conn, "company", "ITOL Recruit", "fee-charging training")
        await conn.commit()
        assert db.normalize_company("Penguin Recruitment Ltd") == db.normalize_company("Penguin Recruitment") == "penguin recruitment"
        assert db.normalize_company("Penguin Books Ltd") == "penguin books"
        companies, keywords = await db.load_blocked_norms(conn)
        assert db.is_blocked("Penguin Recruitment Ltd", "", companies, keywords) == "company:penguin recruitment"
        assert db.is_blocked("Penguin Books Ltd", "", companies, keywords) is None
    prep = _payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": ["sch_block"], "top_n": 10,
        "constraints": {"mandatory": {"demo_mode": False}} | {},
    }))
    # Demo_mode is unsupported and ignored; Andrew profile adds direct employer default.
    assert prep["ok"], prep
    assert "job_penguin" not in prep["order"]
    assert "job_good" in prep["order"] and "job_books" in prep["order"]
    # Mystery Recruiter description contains on-behalf-of + employment agency -> excluded.
    assert "job_agency" not in prep["order"]
    # The registry records the blocklist evidence for Penguin.
    conn = sqlite3.connect(s.db_path)
    draft = json.loads(conn.execute("SELECT payload FROM job_report_drafts WHERE draft_id=?", (prep["draft_id"],)).fetchone()[0])
    reg = next(r for r in draft["registry"] if r["job_id"] == "job_penguin")
    assert reg["disposition"] == "excluded"
    assert "блок-лист" in reg["reason"] or "agency" in reg["reason"] or "direct_employer" in reg["reason"]


@pytest.mark.asyncio
async def test_stale_evaluation_rebuilt_before_initial_publication_and_published_repeat_stays(tmp_path: Path, monkeypatch) -> None:
    s = _settings(tmp_path)
    job = {
        "job_id": "job_stale", "title": "Graduate Data Engineer", "rank": 1,
        "description": _desc_data("Graduate Data Engineer"),
        "url": "https://example.test/jobs/stale", "salary_min": 38000, "salary_max": 38000,
        "salary_period": "year",
    }
    mcp = await _seed_search(
        s, search_id="sch_stale", cv_id="cv_data", cv_text=CV_DATA,
        role_domain="data_engineering", query="Data Engineer", jobs=[job],
    )
    prep = _payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": ["sch_stale"], "top_n": 5,
    }))
    assert prep["ok"] and prep["count"] == 1, prep
    upd = await _enrich_draft(mcp, prep["draft_id"])
    assert upd["status"] == "ready", upd
    # Change the description after prepare: the saved evaluation is stale.
    async with db.connect(s.db_path) as conn:
        await conn.execute(
            "UPDATE jobs SET description=? WHERE id=?",
            (_desc_data("Graduate Data Engineer", extra="Updated advert text: new requirement Git."), "job_stale"),
        )
        await conn.commit()
    calls: list[bytes] = []

    async def fake_http(base_url, key, body, **kwargs):
        calls.append(body)
        rid = "22222222-2222-4222-8222-222222222222"
        return {"ok": True, "status_code": 201, "attempts": 1, "payload": {
            "report_id": rid, "url": f"{base_url}/r/{rid}", "job_count": 1,
            "created_at": "2026-12-27T00:10:00Z"}}
    monkeypatch.setattr(jr, "publish_http", fake_http)
    monkeypatch.setenv("JOB_REVIEW_PUBLISH_KEY", "k")
    out = _payload(await mcp.call_tool("publish_job_report", {
        "action": "publish", "draft_id": prep["draft_id"],
    }))
    # The stale evaluation was rebuilt; because the description changed, the
    # old semantic matrix no longer applies and must be re-verified before
    # publishing — the shortened/empty list is not silently sent.
    assert out.get("ok") is False
    assert out.get("code") == "draft_rebuilt_needs_enrichment"
    assert calls == []
    # Agent re-verifies the changed advert with a fresh semantic matrix.
    new_desc = _desc_data("Graduate Data Engineer", extra="Updated advert text: new requirement Git.")
    res = _payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": "sch_stale", "job_ids": ["job_stale"], "compact": False,
        "assessments": {"job_stale": _assessments("job_stale", "data", extra_rows=[
            {"original_text": "Git", "normalized": "Git", "category": "B",
             "status": "VERIFIED_MATCH", "evidence_quote": "Git", "evidence_source": "cv",
             "rationale": "CV confirms Git."},
        ])},
    }))
    assert res.get("evaluated") == 1
    prep_new = _payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": ["sch_stale"], "top_n": 5,
    }))
    assert prep_new["ok"] and prep_new["count"] == 1
    upd2 = await _enrich_draft(mcp, prep_new["draft_id"])
    assert upd2["error_count"] == 0, upd2["errors"]
    out2 = _payload(await mcp.call_tool("publish_job_report", {
        "action": "publish", "draft_id": prep_new["draft_id"],
    }))
    assert out2["ok"] and out2["published"] and out2["job_count"] == 1
    assert calls and len(calls) == 1
    saved = out2["url"]
    # Change description again AFTER publication: repeated publish must return
    # the already-sent snapshot/link and never rebuild or POST again.
    async with db.connect(s.db_path) as conn:
        await conn.execute("UPDATE jobs SET description=? WHERE id=?",
                           (_desc_data("Graduate Data Engineer", extra="Changed again after publication."), "job_stale"))
        await conn.commit()
    rep = _payload(await mcp.call_tool("publish_job_report", {
        "action": "publish", "draft_id": prep_new["draft_id"],
    }))
    assert rep["ok"] and rep["reused"] is True and rep["url"] == saved and len(calls) == 1


def test_pure_helpers_snapshot_matrix_office_days_salary_and_requirements(tmp_path: Path) -> None:
    # Blocklist normalization keeps trading words; Ltd/no-Ltd equal; no false positives.
    assert db.normalize_company("Penguin Recruitment Ltd") == "penguin recruitment"
    assert db.normalize_company("Penguin Recruitment") == "penguin recruitment"
    assert db.normalize_company("Penguin Books Limited") == "penguin books"
    companies = {"penguin recruitment"}
    assert db.is_blocked("Penguin Recruitment Ltd", "", companies, set()) == "company:penguin recruitment"
    assert db.is_blocked("Penguin Books Ltd", "", companies, set()) is None

    # Office days: fixed 2 -> [2,2]; never home days; monthly/unknown -> None.
    assert jr.extract_office_days_interval("Hybrid working: 2 days per week in the office, 3 days from home.") == [2, 2]
    assert jr.extract_office_days_interval("3 days from home and 2 days at the office.") == [2, 2]
    assert jr.extract_office_days_interval("Office based 5 days a week.") == [5, 5]
    assert jr.extract_office_days_interval("Hybrid working with 3 days in the office and 2 days working from home.") == [3, 3]
    assert jr.extract_office_days_interval("Remote role, 2 days a month in the office.") is None
    assert jr.extract_office_days_interval("Hybrid role with flexible office attendance.") is None

    # Salary mapping preserves base salary only; estimate is not employer promise.
    sal = jr._salary_object({"salary_raw": "£36,782 per year (Adzuna estimate)", "salary_source": "aggregator_estimate",
                             "salary_min": 36782, "salary_max": 36782, "salary_period": "year", "salary_currency": "GBP"})
    assert sal["kind"] == "estimate" and sal["minimum"] == 36782
    day = jr._salary_object({"salary_raw": "£400 per day", "salary_source": "advertised",
                             "salary_min": 400, "salary_max": 400, "salary_period": "day", "salary_currency": "GBP"})
    assert day["kind"] == "employer" and day["period"] == "day" and day["minimum"] == 400
    unknown = jr._salary_object({"salary_raw": "Competitive", "salary_source": "unknown", "salary_min": None,
                                 "salary_max": None, "salary_period": None, "salary_currency": None})
    assert unknown["kind"] == "unknown" and unknown["minimum"] is None

    # Text quality checks reject raw English requirements/percent templates/codes.
    assert any("русском" in x for x in jr.text_quality_issues(
        "summary_ru", "Python SQL Power BI requirements and dashboard development experience required."))
    assert any("проценты" in x for x in jr.text_quality_issues(
        "why_ru", "CM 85% и OV 70% дают высокий балл."))
    assert jr.text_quality_issues(
        "why_ru", "Подтверждённый оклад и гибридный формат делают роль практичным вариантом.") == []

    # Requirements: alternatives stay ONE item; split alternatives are rejected.
    ref = [{
        "matrix_kind": "requirement", "id": "req_1",
        "original_text": "Experience with SQL or Python is essential.",
        "normalized": "SQL or Python", "category": "B", "status": "UNKNOWN",
        "requirement_type": "professional_skill", "dimension": "professional",
        "source": "semantic", "explicit_requirement": True,
    }]
    payload = {"rows": ref, "conditions": [], "desc_info": {"is_full": True, "description_status": "full"}}
    desc = "Experience with SQL or Python is essential. " * 20
    ok, issues = jr.validate_requirements(
        {"coverage": "partial", "required": ["Опыт работы с SQL или Python."], "preferred": [], "unspecified": []},
        description=desc, payload=payload, card={},
    )
    assert not issues and ok["required"] == ["Опыт работы с SQL или Python."]
    bad, issues2 = jr.validate_requirements(
        {"coverage": "partial", "required": ["Опыт работы с SQL.", "Опыт работы с Python."],
         "preferred": [], "unspecified": []},
        description=desc, payload=payload, card={},
    )
    assert any("Альтернатива" in i["reason"] for i in issues2)


def test_http_retry_and_response_validation(monkeypatch) -> None:
    import httpx

    calls = {"n": 0}
    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "2"}, json={"error": {"code": "rate_limited", "message": "wait"}})
        return httpx.Response(201, json={
            "report_id": "33333333-3333-4333-8333-333333333333",
            "url": "https://devbot.remart.ovh/job/r/33333333-3333-4333-8333-333333333333",
            "job_count": 1, "created_at": "2026-12-27T00:10:00Z",
        })
    transport = httpx.MockTransport(handler)
    slept: list[float] = []
    import asyncio
    res = asyncio.run(jr.publish_http(
        "https://devbot.remart.ovh/job", "secret-key", b"{}", external_report_id="wr-x",
        transport=transport, sleep_fn=lambda s: slept.append(s) or asyncio.sleep(0),
    ))
    assert res["ok"] and res["attempts"] == 2 and slept and slept[0] == 2.0
    assert "secret-key" not in json.dumps(res)
    ok, err = jr.validate_publish_response(res["payload"], base_url="https://devbot.remart.ovh/job", expected_job_count=1)
    assert ok and err is None
    bad, err2 = jr.validate_publish_response({**res["payload"], "job_count": 2}, base_url="https://devbot.remart.ovh/job", expected_job_count=1)
    assert bad is None and "Число вакансий" in err2
    bad_url, err3 = jr.validate_publish_response({**res["payload"], "url": "http://evil.example/job/r/33333333-3333-4333-8333-333333333333"},
                                                 base_url="https://devbot.remart.ovh/job", expected_job_count=1)
    assert bad_url is None
    assert "HTTPS" in err3 or "не соответствует" in err3

