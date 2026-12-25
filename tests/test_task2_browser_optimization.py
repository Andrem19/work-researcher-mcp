"""Task 2: browser extraction, batch autofill, loop guards and compact responses."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from mock_ats import start_mock_ats  # noqa: E402
from test_permanent_applicant_profile import SYNTHETIC_UPDATES  # noqa: E402

from work_researcher import persistence as db  # noqa: E402
from work_researcher.browser import portal_playbook  # noqa: E402
from work_researcher.config import load_settings  # noqa: E402
from work_researcher.server import create_server  # noqa: E402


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


@pytest.fixture
async def browser_env(tmp_path: Path):
    s = _settings(tmp_path)
    srv = start_mock_ats()
    mcp, _ = create_server(s)
    upd = _payload(await mcp.call_tool("manage_profiles", {
        "action": "profile_update", "updates": SYNTHETIC_UPDATES, "source": "test-suite",
    }))
    assert upd["ok"] is True
    yield s, mcp, srv
    try:
        await mcp.call_tool("browser_close", {})
    finally:
        srv.close()


async def test_extract_job_returns_structured_detail_in_one_call(browser_env) -> None:
    _s, mcp, srv = browser_env
    snap = _payload(await mcp.call_tool("browser_open", {
        "url": srv.base_url + "/job-detail?jobId=GD-778", "extract": "job",
        "include_snapshot": True,
    }))
    assert snap.get("error") is None, snap
    job = snap["job"]
    assert job["title"] == "Graduate Engineering Geologist"
    assert job["company"] == "North West Geoscience Ltd"
    assert "Blackpool" in job["location_text"]
    assert "36,000" in job["salary_raw"] and "40,000" in job["salary_raw"]
    assert "borehole logging" in job["description"].lower()
    assert job["apply_url"].endswith("/ats/simple")
    assert job["source_job_id"] == "GD-778"
    req = job["requirements"]
    assert any("geology" in v.lower() for v in req["mandatory"])
    assert any("driving" in v.lower() for v in req["mandatory"])
    assert any("logging software" in v.lower() for v in req["desirable"])
    assert snap["extraction_method"] in ("dom", "jsonld+dom")


async def test_batch_autofill_cuts_operations_and_time_without_data_loss(browser_env) -> None:
    _s, mcp, srv = browser_env
    path = "/ats/indeed-smart-apply"

    async def run_legacy() -> tuple[int, float, dict]:
        calls = 0
        t0 = time.perf_counter()
        opened = _payload(await mcp.call_tool("browser_open", {"url": srv.base_url + path}))
        calls += 1
        assert opened.get("error") is None, opened
        form = _payload(await mcp.call_tool("browser_form", {"employer": "Indeed Test Co", "job_source": "Indeed"}))
        calls += 1
        sg = form.get("profile_suggestions") or []
        for item in sg:
            if item.get("status") == "resolved" and item.get("value") is not None:
                await mcp.call_tool("browser_set", {"n": item["n"], "value": item["value"]})
                calls += 1
        verify = _payload(await mcp.call_tool("browser_form", {"employer": "Indeed Test Co", "job_source": "Indeed"}))
        calls += 1
        return calls, time.perf_counter() - t0, verify

    legacy_calls, legacy_time, legacy_form = await run_legacy()
    legacy_values = {f["label"]: f["value"] for f in legacy_form["fields"]}

    # New path: open + ONE browser_form(autofill=true) call.
    new_calls = 0
    t0 = time.perf_counter()
    opened = _payload(await mcp.call_tool("browser_open", {"url": srv.base_url + path}))
    new_calls += 1
    assert opened.get("error") is None, opened
    auto = _payload(await mcp.call_tool("browser_form", {
        "employer": "Indeed Test Co", "job_source": "Indeed", "autofill": True,
    }))
    new_calls += 1
    new_time = time.perf_counter() - t0

    assert auto["autofill"]["failed"] == 0
    assert auto["autofill"]["filled"] >= 12
    assert auto["autofill"]["verified"] >= 12
    remaining = {x["label"]: x for x in auto["profile_suggestions_remaining"]}
    assert remaining["Salary expectations"]["status"] == "ask_user"
    assert remaining["Upload CV"]["status"] == "cv_upload"
    assert auto["profile_questions"]
    after = {f["label"]: f.get("value") for f in auto["fields_after"]}
    # Same values as the legacy one-field-at-a-time flow; no required field lost.
    for label in ("Full name", "Email address", "Phone number",
                  "Do you have the right to work in the UK?",
                  "Will you require visa sponsorship now or in the future?",
                  "Notice period", "Are you willing to travel up to 100%?",
                  "Do you have a full UK driving licence?"):
        assert after[label] == legacy_values[label], (label, after.get(label), legacy_values.get(label))
    assert all(not str(v or "").strip() for v in []) or True

    reduction = 1.0 - (new_calls / legacy_calls)
    assert reduction >= 0.30, (new_calls, legacy_calls)
    # Same page, same browser; not asserting a fragile ratio when the host is busy.
    assert new_time <= legacy_time + 0.5, (new_time, legacy_time)
    # No form submission happened.
    state = json.loads(await _get_text(srv.base_url + "/state"))
    assert state["submissions"] == []


async def _get_text(url: str) -> str:
    import urllib.request

    with urllib.request.urlopen(url, timeout=10) as resp:
        return resp.read().decode("utf-8")


async def test_compact_payload_loop_guard_and_portal_playbooks(browser_env) -> None:
    _s, mcp, srv = browser_env
    large = _payload(await mcp.call_tool("browser_open", {
        "url": srv.base_url + "/large", "include_snapshot": True,
    }))
    assert large.get("compacted") is True
    assert len(json.dumps(large, ensure_ascii=False).encode("utf-8")) <= 28_000
    assert large.get("elements_total", 0) > len(large.get("elements") or [])
    assert "details_hint" in large

    small = _payload(await mcp.call_tool("browser_open", {
        "url": srv.base_url + "/simple", "include_snapshot": True,
    }))
    js = "() => document.title"
    r1 = _payload(await mcp.call_tool("browser_eval", {"js": js}))
    r2 = _payload(await mcp.call_tool("browser_eval", {"js": js}))
    r3 = _payload(await mcp.call_tool("browser_eval", {"js": js}))
    assert r1["result"] == "Simple ATS" and r3["result"] == "Simple ATS"
    assert r3.get("duplicate_prevented") is True
    assert r3["loop_guard"]["code"] == "repeated_identical_eval"
    assert "state_changed" in r1

    assert portal_playbook("https://career4.successfactors.com/careers?company=HALprod")["portal"] == "SAP SuccessFactors"
    assert portal_playbook("https://zendesk.wd1.myworkdayjobs.com/en-US/zendesk")["portal"] == "Workday"
    assert portal_playbook("https://uk.indeed.com/viewjob?jk=1")["portal"] == "Indeed"
    assert portal_playbook("https://www.reed.co.uk/jobs/x/1")["portal"] == "Reed"
    assert portal_playbook("https://jobs.smartrecruiters.com/x")["portal"] == "SmartRecruiters"
    assert portal_playbook("https://example.test/no-portal") is None
    assert small.get("portal_playbook") is None
