"""Task 1 regression: DeferredToolCall root cause + MCP argument normalization."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from work_researcher import dedup, persistence as db
from work_researcher import server as server_mod
from work_researcher.config import load_settings
from work_researcher.domain import JobCard
from work_researcher.server import create_server
from work_researcher.tool_args import normalize_tool_arguments

FIX = Path(__file__).parent / "fixtures"


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[general]\ndata_dir = "data"\ncv_dir = "cvs"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n',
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


def test_recorded_session_deferred_payloads_reproduce_client_string_input() -> None:
    """Replay recorded sess_fa29 payloads: all 37 failed client-side validation."""
    fx = json.loads((FIX / "session_fa29_deferred_errors.json").read_text(encoding="utf-8"))
    assert fx["session_id"] == "sess_fa29e59a-3356-4fe5-8916-5f0243c407dd"
    assert fx["tool_calls"] == 650
    assert fx["deferred_tool_call_errors"] == 37
    assert fx["inner_tool"] == "mcp__work-researcher__browser_eval"
    assert fx["examples"] and len(fx["examples"]) == 3
    for ex in fx["examples"]:
        # Reproduce the ZCode client contract: DeferredToolCall.input must be object.
        assert isinstance(ex["input"], str)
        parsed = json.loads(ex["input"])
        assert isinstance(parsed, dict) and "js" in parsed
        # The string payload passed through unchanged would fail schema validation.
        with pytest.raises(TypeError):
            _client_deferred_contract({"name": ex["name"], "input": ex["input"]})


def _client_deferred_contract(payload: dict) -> dict:
    """Minimal reproduction of ZCode's pre-MCP DeferredToolCall input schema."""
    if not isinstance(payload.get("input"), dict):
        raise TypeError("The parameter `input` type is expected as `object` but provided as `string`")
    return payload


async def test_mcp_normalizes_stringified_objects_and_arrays_before_validation(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_geo", "filename": "Candidate_CV_Engineering_Geology.docx",
            "path": str(tmp_path / "Candidate_CV_Engineering_Geology.docx"),
            "full_text": "BSc Geology. Ground investigation. Full UK driving licence.",
            "doc_type": "cv", "purpose": "engineering_geology",
        })
        await conn.commit()
    mcp, _ = create_server(s)
    tools = {t.name: t for t in await mcp.list_tools()}

    # Recorded inner payloads become valid dict arguments for browser_eval.
    fx = json.loads((FIX / "session_fa29_deferred_errors.json").read_text(encoding="utf-8"))
    for ex in fx["examples"]:
        tool = tools["browser_eval"]
        normalized = normalize_tool_arguments(tool, {"js": ex["js"] if "js" in ex else json.loads(ex["input"])["js"]})
        assert isinstance(normalized["js"], str)

    # Stringified JSON object schema field (constraints) and list schema field
    # (observations) are normalized before pydantic validation.
    obs = [{
        "source": "indeed",
        "title": "Graduate Engineering Geologist",
        "company": "Normalized Field Ltd",
        "url": "https://uk.indeed.com/viewjob?jk=aaaabbbbccccdddd",
        "location_text": "Blackpool",
        "description": "Entry-level graduate engineering geologist role with ground investigation and logging.",
    }]
    res = _payload(await mcp.call_tool("submit_job_observations", {
        "observations": json.dumps(obs),
        "query": "Geologist",
    }))
    assert res["stored"] == 1 and res["invalid"] == 0
    job_id = _payload(await mcp.call_tool("list_stored_jobs", {"limit": 1}))["jobs"][0]["job_id"]
    evaluated = _payload(await mcp.call_tool("evaluate_jobs", {
        "job_ids": json.dumps([job_id]),
        "constraints": json.dumps({"mandatory": {"entry_level": True}}),
    }))
    assert evaluated["evaluated"] == 1 and evaluated["unique_evaluated"] == 1


async def test_string_fields_are_never_parsed_and_ambiguous_strings_fail_closed(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    mcp, _ = create_server(s)
    tools = {t.name: t for t in await mcp.list_tools()}
    # A string field that happens to look like JSON must stay a string.
    norm = normalize_tool_arguments(tools["browser_eval"], {"js": '{"not": "parsed"}'})
    assert norm["js"] == '{"not": "parsed"}'

    # Malformed / wrong-shaped JSON string is NOT guessed: validation still rejects.
    with pytest.raises(Exception):
        await mcp.call_tool("evaluate_jobs", {"constraints": "{not json"})
    with pytest.raises(Exception):
        await mcp.call_tool("evaluate_jobs", {"constraints": "[1, 2, 3]"})
    with pytest.raises(Exception):
        await mcp.call_tool("submit_job_observations", {"observations": '{"bad": "type"}'})


async def test_retry_after_normalization_is_idempotent_no_duplicate_application(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_geo", "filename": "Candidate_CV_Engineering_Geology.docx",
            "path": str(tmp_path / "Candidate_CV_Engineering_Geology.docx"),
            "full_text": "BSc Geology. Ground investigation. Full UK driving licence.",
            "doc_type": "cv", "purpose": "engineering_geology",
        })
        card = JobCard(source="reed", url="https://www.reed.co.uk/jobs/test/57700001",
                       title="Graduate Engineering Geologist", company="Retry Test Ltd",
                       location_text="Blackpool", description="Entry level graduate geology role.")
        decs, rmap, _ = dedup.resolution_map_detailed([card], [])
        hm = await db.upsert_jobs(conn, [card], rmap, decisions=decs)
        job_id = hm[decs[0]["card_hash"]][0]
        await conn.commit()

    mcp, _ = create_server(s)
    first = _payload(await mcp.call_tool("start_application", {
        "job_id": job_id, "cv_id": "cv_geo", "user_confirmed": True,
    }))
    second = _payload(await mcp.call_tool("start_application", {
        "job_id": job_id, "cv_id": "cv_geo", "user_confirmed": True,
    }))
    assert first["ok"] is True and second["ok"] is True
    assert second["already_exists"] is True
    assert first["plan"]["application_id"] == second["application_id"]
    async with db.connect(s.db_path) as conn:
        cur = await conn.execute("SELECT COUNT(*) FROM applications WHERE job_id=?", (job_id,))
        assert (await cur.fetchone())[0] == 1


def test_instructions_and_tool_descriptions_do_not_prime_deferred_wrapper() -> None:
    assert "DeferredToolCall" not in server_mod.INSTRUCTIONS
    assert "DeferredCall" not in server_mod.INSTRUCTIONS
    assert "Call work-researcher tools directly" in server_mod.INSTRUCTIONS
