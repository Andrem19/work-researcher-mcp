"""v0.3.1 MCP response-budget, timeout isolation, idempotency and schema tests (card 03)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from work_researcher import dedup, server as server_mod
from work_researcher import persistence as db
from work_researcher.config import load_settings
from work_researcher.domain import JobCard, SearchParams
from work_researcher.server import create_server


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[general]\ndata_dir = "data"\ncv_dir = "cvs"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n'
        '[search]\ndefault_location = "UK"\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir = tmp_path / "data"
    s.cv_dir = tmp_path / "cvs"
    s.db_path = s.data_dir / "test.db"
    return s


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, tuple):
        raw = raw[0]
    return json.loads(raw) if isinstance(raw, str) else raw


def _raw_bytes(res) -> int:
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, tuple):
        raw = raw[0]
    text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    return len(text.encode("utf-8"))


async def _seed_bulk(tmp_path: Path, n_jobs: int = 60, n_apps: int = 40):
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        cards = []
        for i in range(n_jobs):
            cards.append(JobCard(
                source="reed",
                source_job_id=str(57700000 + i),
                url=f"https://www.reed.co.uk/jobs/synthetic-role-{i}/{57700000 + i}",
                title=f"Synthetic Geotechnical Role {i}",
                company=f"Synthetic Employer {i} Ltd",
                location_text="Blackpool, Lancashire",
                salary_raw="£35,000 - £40,000 per annum",
                salary_min=35000.0, salary_max=40000.0, salary_period="year",
                description=("Full synthetic description with ground investigation and logging details. " * 12),
                extra={"posted_by": "unknown", "requirements_status": "unknown"},
            ))
        decs, rmap, merged = dedup.resolution_map_detailed(cards, [])
        assert merged == 0
        hm = await db.upsert_jobs(conn, cards, rmap, decisions=decs)
        job_ids = [hm[d["card_hash"]][0] for d in decs]
        params = SearchParams(query="Synthetic Geotechnical Role", location="UK")
        sid = "sch_bulk"
        await db.create_search(conn, sid, params, {
            "response_policy": {"profile": "wide", "context_window": 1000000, "page_limit": 50},
            "providers": {}, "coverage": [],
        })
        await db.add_search_results(conn, sid, [
            (jid, 90.0 - i, i + 1, True, "new") for i, jid in enumerate(job_ids)
        ])
        for i in range(n_apps):
            aid = await db.create_application(conn, job_ids[i], None, f"note {i} " + ("detail " * 80))
            await db.update_application(conn, aid, status="submitted")
        await conn.commit()
    return s, sid, job_ids


async def test_tool_schemas_are_strict_valid_json_schema(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    mcp, _ = create_server(s)
    tools = await mcp.list_tools()
    assert len(tools) >= 31
    for t in tools:
        schema = t.input_schema if hasattr(t, "input_schema") else t.inputSchema
        assert schema.get("type") == "object", t.name
        props = schema.get("properties") or {}
        for req in schema.get("required") or []:
            assert req in props, f"{t.name}: required {req} missing from properties"
        for pname, prop in props.items():
            assert any(k in prop for k in ("type", "anyOf", "oneOf", "allOf", "$ref")), (t.name, pname)
            if prop.get("type") == "array":
                assert "items" in prop, (t.name, pname)
            for branch in prop.get("anyOf", []):
                if branch.get("type") == "array":
                    assert "items" in branch, (t.name, pname)
        json.dumps(schema)  # strict serialization must not fail
        assert (t.description or "").strip(), f"{t.name} missing description"

    # v0.5.1: do NOT prime the model with DeferredToolCall in our own
    # instructions/tool descriptions; call work-researcher tools directly and
    # pass structured arguments as real JSON objects/arrays.
    assert "DeferredToolCall" not in server_mod.INSTRUCTIONS
    assert "DeferredCall" not in server_mod.INSTRUCTIONS
    assert "JSON objects/arrays" in server_mod.INSTRUCTIONS
    ev = next(t for t in tools if t.name == "browser_eval")
    assert "Call this tool directly" in (ev.description or "")
    assert "DeferredToolCall" not in (ev.description or "")
    # Historical DeferredToolCall failure fixture stays consistent (client-side
    # string input is still reproduced in tests/test_task1_tool_args.py).
    fx = json.loads((Path(__file__).parent / "fixtures" / "deferred_tool_call_payloads.json").read_text(encoding="utf-8"))
    assert fx["examples"] and all(isinstance(ex["input"], str) for ex in fx["examples"])
    assert isinstance(fx["schema_expectation"]["input"], dict)
    base = json.loads((Path(__file__).parent / "fixtures" / "baseline_sessions.json").read_text(encoding="utf-8"))
    assert base["new_v030_geo"]["all_errors"]["DeferredToolCall"] == 24


async def test_search_jobs_large_result_is_bounded_and_fully_pageable(tmp_path: Path) -> None:
    s, sid, job_ids = await _seed_bulk(tmp_path)
    mcp, _ = create_server(s)
    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        args = {"search_id": sid}
        if cursor:
            args = {"cursor": cursor}
        res = await mcp.call_tool("search_jobs", args)
        assert _raw_bytes(res) < 50_000
        page = _payload(res)
        pages += 1
        assert page["total"] == 60
        assert page["returned"] == len(page["results"])
        assert page["truncated"] is False
        assert page["page_limited_by_budget"] is True or page["returned"] < 50
        seen.extend(r["job_id"] for r in page["results"])
        if not page["has_more"]:
            break
        cursor = page["next_cursor"]
        assert page["next_offset"] == len(seen)
        assert pages < 20
    assert pages >= 2, "expected byte-bounded pagination over 60 detailed rows"
    assert len(seen) == 60 and len(set(seen)) == 60
    assert set(seen) == set(job_ids)


async def test_list_stored_jobs_large_result_is_bounded_and_fully_pageable(tmp_path: Path) -> None:
    s, sid, job_ids = await _seed_bulk(tmp_path)
    mcp, _ = create_server(s)
    seen: list[str] = []
    cursor = None
    while True:
        args = {"search_id": sid, "limit": 100}
        if cursor:
            args["cursor"] = cursor
        res = await mcp.call_tool("list_stored_jobs", args)
        assert _raw_bytes(res) < 50_000
        page = _payload(res)
        assert page["total"] == 60
        assert page["count"] == page["returned"] == len(page["jobs"])
        assert page["truncated"] is False
        seen.extend(j["job_id"] for j in page["jobs"])
        if not page["has_more"]:
            break
        cursor = page["next_cursor"]
    assert len(seen) == 60 and len(set(seen)) == 60
    assert set(seen) == set(job_ids)


async def test_list_applications_large_result_is_bounded_and_fully_pageable(tmp_path: Path) -> None:
    s, _sid, _job_ids = await _seed_bulk(tmp_path, n_jobs=45, n_apps=40)
    mcp, _ = create_server(s)
    seen: list[str] = []
    cursor = None
    while True:
        args = {"limit": 100}
        if cursor:
            args["cursor"] = cursor
        res = await mcp.call_tool("list_applications", args)
        assert _raw_bytes(res) < 50_000
        page = _payload(res)
        assert page["total"] == 40
        assert page["returned"] == len(page["applications"])
        assert page["truncated"] is False
        assert all(a["notes_truncated"] is True for a in page["applications"])
        seen.extend(a["id"] for a in page["applications"])
        if not page["has_more"]:
            break
        cursor = page["next_cursor"]
    assert len(seen) == 40 and len(set(seen)) == 40


class _FakeActive:
    async def wait_for_timeout(self, ms: int) -> None:
        await asyncio.sleep(0)


class _FakeSession:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.slow_mode = True
        self.current_url = ""

    async def open(self, url: str) -> dict:
        self.calls.append(url)
        self.current_url = url
        if "boom" in url:
            raise RuntimeError("simulated transport error")
        if "slow" in url and self.slow_mode:
            await asyncio.sleep(5)
        return {}

    def _active(self):
        return _FakeActive()

    async def evaluate(self, js: str) -> dict:
        text = (
            "About the role. Join our ground investigation team delivering site investigation, "
            "borehole logging and geotechnical reporting across the UK. Essential requirements: "
            "BSc Geology, full UK driving licence, previous ground investigation experience. "
            "This is a sufficiently long full job description for validation."
        )
        return {"result": {
            "text": text, "selector": "main", "url": self.current_url,
            "body_text_sample": "full job description. apply now.",
        }}


async def test_fetch_job_description_isolates_timeouts_and_retries_only_failed(tmp_path: Path, monkeypatch) -> None:
    s, _sid, _ids = await _seed_bulk(tmp_path, n_jobs=3, n_apps=0)
    mcp, _ = create_server(s)
    slow_job = "job_slow_card"
    fast_job = "job_fast_card"
    error_job = "job_error_card"
    async with db.connect(s.db_path) as conn:
        cards = [
            JobCard(source="reed", url="https://example.com/slow-1", title="Slow Geologist", company="Employer A"),
            JobCard(source="reed", url="https://example.com/fast-1", title="Fast Geologist", company="Employer B"),
            JobCard(source="reed", url="https://example.com/boom-1", title="Boom Geologist", company="Employer C"),
        ]
        decs, rmap, _ = dedup.resolution_map_detailed(cards, await dedup.load_pool(conn))
        hm = await db.upsert_jobs(conn, cards, rmap, decisions=decs)
        ids = [hm[d["card_hash"]][0] for d in decs]
        slow_id, fast_id, boom_id = ids
        await conn.commit()

    fake = _FakeSession()
    monkeypatch.setattr(server_mod, "FETCH_ITEM_TIMEOUT_S", 0.2)
    monkeypatch.setattr(server_mod, "FETCH_BATCH_BUDGET_S", 5.0)
    import work_researcher.browser as browser_mod
    monkeypatch.setattr(browser_mod, "get_session", lambda _settings: fake)

    res = await mcp.call_tool("fetch_job_description", {"job_ids": [slow_id, fast_id, boom_id]})
    out = _payload(res)
    assert out["succeeded"] == 1
    assert out["failed"] == 2
    assert out["remaining_job_ids"] == []
    by_id = {r["job_id"]: r for r in out["results"]}
    assert by_id[slow_id]["status"] == "timeout" and by_id[slow_id]["retryable"] is True
    assert by_id[slow_id]["error"]["code"] == "item_timeout"
    assert by_id[fast_id]["ok"] is True and by_id[fast_id]["status"] == "ok"
    assert by_id[fast_id]["description_length"] > 100
    assert by_id[boom_id]["status"] == "error" and by_id[boom_id]["retryable"] is True
    assert set(out["retryable_job_ids"]) == {slow_id, boom_id}

    # Retry ONLY the failed slow job once it stops stalling
    fake.slow_mode = False
    retry = _payload(await mcp.call_tool("fetch_job_description", {"job_ids": [slow_id]}))
    assert retry["succeeded"] == 1 and retry["failed"] == 0
    assert retry["results"][0]["status"] == "ok"


async def test_record_application_is_idempotent_and_recoverable(tmp_path: Path) -> None:
    s, _sid, ids = await _seed_bulk(tmp_path, n_jobs=1, n_apps=0)
    mcp, _ = create_server(s)
    job_id = ids[0]
    async with db.connect(s.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_test", "filename": "Candidate_CV_Engineering_Geology.docx",
            "path": str(tmp_path / "Candidate_CV_Engineering_Geology.docx"),
            "full_text": "BSc Geology", "tags": "['geology']", "doc_type": "cv",
            "purpose": "engineering_geology",
        })
        await conn.commit()
    started = _payload(await mcp.call_tool("start_application", {"job_id": job_id, "cv_id": "cv_test", "user_confirmed": True}))
    assert started["ok"] is True
    app_id = started["plan"]["application_id"]
    ev = {"confirmation_text": "Application submitted", "screenshot": "mock://confirmation.png"}

    submit_args = {
        "application_id": app_id, "status": "submitted", "actual_cv_id": "cv_test",
        "evidence": ev, "user_confirmed": True,
        "confirmation_text": "Application submitted successfully. Thank you for your application.",
        "confirmed_employer": "Synthetic Employer 0 Ltd",
        "confirmed_job_title": "Synthetic Geotechnical Role 0",
        "confirmed_requisition_id": "REQ-100",
        "idempotency_key": "mock-submit-001",
    }
    first = _payload(await mcp.call_tool("record_application", submit_args))
    assert first["ok"] is True and first["idempotent_replay"] is False
    submitted_at = first["application"]["submitted_at"]
    assert first["application"]["actual_cv_filename"] == "Candidate_CV_Engineering_Geology.docx"

    # Lost response -> client repeats the exact call; no second row, same submitted_at
    second = _payload(await mcp.call_tool("record_application", submit_args))
    assert second["ok"] is True and second["idempotent_replay"] is True
    assert second["application"]["submitted_at"] == submitted_at

    async with db.connect(s.db_path) as conn:
        cur = await conn.execute("SELECT COUNT(*) FROM applications")
        assert (await cur.fetchone())[0] == 1
    apps = _payload(await mcp.call_tool("list_applications", {"limit": 10}))
    assert apps["total"] == 1 and apps["applications"][0]["status"] == "submitted"

    # Extra evidence on retry updates the same row, still no duplicate
    third = _payload(await mcp.call_tool("record_application", {
        **submit_args, "evidence": {"email_confirmation_id": "mock-123"},
    }))
    assert third["ok"] is True and third["already_recorded"] is True
    assert third["application"]["submitted_at"] == submitted_at
    async with db.connect(s.db_path) as conn:
        cur = await conn.execute("SELECT COUNT(*) FROM applications")
        assert (await cur.fetchone())[0] == 1
