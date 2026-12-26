"""v0.5.12: learned answers for new application-form questions.

All values below are synthetic test fixtures; no real candidate data.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from mock_ats import start_mock_ats  # noqa: E402

from work_researcher import applicant_profile as profile_mod  # noqa: E402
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


def _fields():
    return [
        {"n": 0, "label": "What is your favourite colour?", "type": "text", "required": True},
        {"n": 1, "label": "Do you hold a valid passport?", "type": "select", "required": True,
         "options": [{"v": "yes", "t": "Yes"}, {"v": "no", "t": "No"}]},
        {"n": 2, "label": "Have you previously worked for this employer?", "type": "select",
         "required": True, "options": [{"v": "yes", "t": "Yes"}, {"v": "no", "t": "No"}]},
        {"n": 3, "label": "Please provide details", "type": "text", "required": True},
        {"n": 4, "label": "Full name", "type": "text", "required": True},
    ]


def test_learned_answers_persist_resolve_and_scope(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    profile_mod.update_profile(s, {"permanent_facts": {"full_name": "Test Candidate"}},
                               source="test-suite")
    fields = _fields()
    learned = profile_mod.learn_form_answers(
        s, fields,
        [
            {"n": 0, "value": "Blue"},
            {"n": 1, "value": "yes"},
            {"n": 2, "value": "no"},
            {"n": 3, "value": "Some details"},
            {"n": 4, "value": "Wrong Name"},
        ],
        employer="Acme Ltd",
        source="user-confirmed",
        only_ns={0, 1, 2, 3},
    )
    assert learned["ok"] is True
    assert learned["saved_count"] == 3
    saved_by_n = {x["n"]: x for x in learned["saved"]}
    assert saved_by_n[0]["scope"] == "global"
    assert saved_by_n[1]["scope"] == "global"
    assert saved_by_n[2]["scope"] == "employer"
    assert saved_by_n[2]["employer"] == "Acme Ltd"
    skipped_by_n = {x["n"]: x for x in learned["skipped"]}
    assert skipped_by_n[3]["reason"].startswith("generic/ambiguous")
    assert skipped_by_n[4]["reason"].startswith("field was already resolved")

    # Persisted across a fresh load; profile_get exposes it without leaking into search.
    profile = profile_mod.load_profile(s)
    assert len(profile["learned_answers"]) == 3
    got = profile_mod.profile_get_payload(s)
    assert got["learned_answers"]
    assert got["values"]["full_name"] == "Test Candidate"

    # Exact normalized question text resolves; punctuation/case/whitespace are normalized.
    same_fields = [
        {"n": 0, "label": "  what is your favourite colour?  ", "type": "text", "required": True},
        {"n": 1, "label": "DO YOU HOLD A VALID PASSPORT?", "type": "select", "required": True,
         "options": [{"v": "yes", "t": "Yes"}, {"v": "no", "t": "No"}]},
        {"n": 2, "label": "Have you previously worked for this employer?", "type": "select",
         "required": True, "options": [{"v": "yes", "t": "Yes"}, {"v": "no", "t": "No"}]},
        {"n": 3, "label": "Please provide details", "type": "text", "required": True},
        {"n": 4, "label": "Full name", "type": "text", "required": True},
    ]
    suggestions, questions = profile_mod.resolve_form_fields(
        same_fields, profile, settings=s, employer="Acme Ltd"
    )
    by_n = {x["n"]: x for x in suggestions}
    assert by_n[0]["status"] == "resolved" and by_n[0]["value"] == "Blue"
    assert by_n[0]["source"] == "learned-answer" and by_n[0]["learned"] is True
    assert by_n[1]["status"] == "resolved" and by_n[1]["value"] == "yes"
    assert by_n[2]["status"] == "resolved" and by_n[2]["value"] == "no"
    assert by_n[3]["status"] == "unknown"
    assert by_n[4]["status"] == "resolved" and by_n[4]["value"] == "Test Candidate"
    assert by_n[4]["source"] == "test-suite"
    assert not any("favourite" in q.lower() for q in questions)
    assert any("provide details" in q.lower() for q in questions)

    # Employer-specific answer is not reused for another employer or without context.
    other, _ = profile_mod.resolve_form_fields(
        same_fields, profile, settings=s, employer="Other Ltd"
    )
    other_by_n = {x["n"]: x for x in other}
    assert other_by_n[0]["status"] == "resolved" and other_by_n[0]["value"] == "Blue"
    assert other_by_n[2]["status"] == "ask_user" and other_by_n[2]["value"] is None
    no_emp, _ = profile_mod.resolve_form_fields(same_fields, profile, settings=s)
    assert {x["n"]: x for x in no_emp}[2]["status"] == "ask_user"

    # A stale confirmation cannot overwrite a newer learned answer.
    stale = profile_mod.learn_form_answers(
        s, fields, [{"n": 0, "value": "Red"}], employer="Acme Ltd",
        confirmed_at="2020-01-01T00:00:00+00:00", only_ns={0},
    )
    assert stale["saved_count"] == 0
    assert stale["skipped"][0]["reason"] == "stale confirmation"
    assert profile_mod.load_profile(s)["learned_answers"]["global:what is your favourite colour"]["answer"] == "Blue"

    # A newer confirmation updates the learned answer.
    newer = profile_mod.learn_form_answers(
        s, fields, [{"n": 0, "value": "Green"}], employer="Acme Ltd",
        confirmed_at="2030-01-01T00:00:00+00:00", only_ns={0},
    )
    assert newer["saved_count"] == 1
    assert profile_mod.load_profile(s)["learned_answers"]["global:what is your favourite colour"]["answer"] == "Green"


def test_learned_answer_option_mismatch_asks_again(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    fields = [{"n": 0, "label": "What is your favourite colour?", "type": "text"}]
    profile_mod.learn_form_answers(s, fields, [{"n": 0, "value": "Blue"}], only_ns={0})
    profile = profile_mod.load_profile(s)
    changed = [{
        "n": 0, "label": "What is your favourite colour?", "type": "select", "required": True,
        "options": [{"v": "red", "t": "Red"}, {"v": "green", "t": "Green"}],
    }]
    suggestions, questions = profile_mod.resolve_form_fields(changed, profile, settings=s)
    assert suggestions[0]["status"] == "ask_user"
    assert "no form option matches" in suggestions[0]["reason"]
    assert questions


def test_learned_answer_fills_missing_canonical_fact_and_ask_user(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    fields = [
        {"n": 0, "label": "Preferred pronouns", "type": "select", "required": True,
         "options": [{"v": "he", "t": "He/Him"}, {"v": "she", "t": "She/Her"},
                     {"v": "they", "t": "They/Them"}]},
        {"n": 1, "label": "Salary expectations", "type": "text", "required": True},
    ]
    learned = profile_mod.learn_form_answers(
        s, fields,
        [{"n": 0, "value": "they"}, {"n": 1, "value": "£35,000"}],
        only_ns={0, 1},
    )
    assert learned["saved_count"] == 2
    profile = profile_mod.load_profile(s)
    suggestions, questions = profile_mod.resolve_form_fields(fields, profile, settings=s)
    by_n = {x["n"]: x for x in suggestions}
    assert by_n[0]["status"] == "resolved" and by_n[0]["value"] == "they"
    assert by_n[0]["source"] == "learned-answer"
    assert by_n[1]["status"] == "resolved" and by_n[1]["value"] == "£35,000"
    assert by_n[1]["source"] == "learned-answer"
    assert questions == []


def test_learned_answer_fills_empty_canonical_leaf(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    fields = [{"n": 0, "label": "Salary expectations", "type": "text", "required": True}]
    learned = profile_mod.learn_form_answers(
        s, fields, [{"n": 0, "value": "£35,000"}], only_ns={0},
        canonical_fields={0: "salary_expectation"},
    )
    assert learned["saved_count"] == 1
    assert learned["saved"][0]["canonical_field"] == "salary_expectation"
    got = profile_mod.profile_get_payload(s)
    leaf = got["sections"]["application_specific"]["salary_expectation"]
    assert leaf["value"] == "£35,000" and not leaf.get("ask_user")
    assert got["learned_answers"]
    suggestions, questions = profile_mod.resolve_form_fields(
        fields, profile_mod.load_profile(s), settings=s
    )
    assert suggestions[0]["status"] == "resolved"
    assert suggestions[0]["value"] == "£35,000"
    assert suggestions[0]["source"] == "user-confirmed"
    assert questions == []


async def test_browser_form_remembers_user_confirmed_new_answers(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    srv = start_mock_ats()
    mcp, _ = create_server(s)
    try:
        upd = _payload(await mcp.call_tool("manage_profiles", {
            "action": "profile_update",
            "updates": {"permanent_facts": {"full_name": "Test Candidate"}},
            "source": "test-suite",
        }))
        assert upd["ok"] is True
        opened = _payload(await mcp.call_tool("browser_open", {
            "url": srv.base_url + "/ats/learned-form",
        }))
        assert not opened.get("error"), opened

        before = _payload(await mcp.call_tool("browser_form", {"employer": "Acme Ltd"}))
        assert before["profile_loaded"] is True
        before_by_label = {x["label"]: x for x in before["profile_suggestions"]}
        assert before_by_label["What is your favourite colour?"]["status"] == "unknown"
        assert before_by_label["Do you hold a valid passport?"]["status"] == "unknown"
        assert before_by_label["Have you previously worked for this employer?"]["status"] == "ask_user"
        assert any("favourite colour" in q.lower() for q in before["profile_questions"])

        filled = _payload(await mcp.call_tool("browser_form", {
            "employer": "Acme Ltd",
            "fill_values": {
                "What is your favourite colour?": "Blue",
                "Do you hold a valid passport?": "yes",
                "Have you previously worked for this employer?": "no",
                "Please provide details": "Some details",
            },
            "remember_answers": True,
        }))
        assert filled["autofill"]["failed"] == 0
        # 4 user-supplied values + the already-resolved Full name suggestion.
        assert filled["autofill"]["filled"] == 5
        assert filled["learned_answers"]["saved_count"] == 3
        saved_questions = {x["question"] for x in filled["learned_answers"]["saved"]}
        assert saved_questions == {
            "What is your favourite colour?",
            "Do you hold a valid passport?",
            "Have you previously worked for this employer?",
        }
        assert any("generic/ambiguous" in x.get("reason", "")
                   for x in filled["learned_answers"]["skipped"])
        assert not any("favourite colour" in q.lower() for q in filled["profile_questions"])

        # Reload the same form: learned answers resolve automatically; generic field still asks.
        opened2 = _payload(await mcp.call_tool("browser_open", {
            "url": srv.base_url + "/ats/learned-form",
        }))
        assert not opened2.get("error"), opened2
        after = _payload(await mcp.call_tool("browser_form", {"employer": "Acme Ltd"}))
        after_by_label = {x["label"]: x for x in after["profile_suggestions"]}
        assert after_by_label["What is your favourite colour?"]["status"] == "resolved"
        assert after_by_label["What is your favourite colour?"]["value"] == "Blue"
        assert after_by_label["What is your favourite colour?"]["source"] == "learned-answer"
        assert after_by_label["Do you hold a valid passport?"]["value"] == "yes"
        assert after_by_label["Have you previously worked for this employer?"]["value"] == "no"
        assert after_by_label["Please provide details"]["status"] == "unknown"
        assert not any("favourite colour" in q.lower() for q in after["profile_questions"])
        assert not any("valid passport" in q.lower() for q in after["profile_questions"])
        assert any("provide details" in q.lower() for q in after["profile_questions"])

        # Another employer does not receive the employer-specific answer.
        other = _payload(await mcp.call_tool("browser_form", {"employer": "Other Ltd"}))
        other_by_label = {x["label"]: x for x in other["profile_suggestions"]}
        assert other_by_label["What is your favourite colour?"]["value"] == "Blue"
        assert other_by_label["Have you previously worked for this employer?"]["status"] == "ask_user"

        # remember_answers=false never persists a new value or overwrites a learned one.
        no_remember = _payload(await mcp.call_tool("browser_form", {
            "employer": "Acme Ltd",
            "fill_values": {"What is your favourite colour?": "Red"},
        }))
        assert "learned_answers" not in no_remember
        got = _payload(await mcp.call_tool("manage_profiles", {"action": "profile_get"}))
        assert got["learned_answers"]["global:what is your favourite colour"]["answer"] == "Blue"

        # An already-resolved canonical profile fact is never overwritten by remember_answers.
        override = _payload(await mcp.call_tool("browser_form", {
            "employer": "Acme Ltd",
            "fill_values": {"Full name": "Wrong Name"},
            "remember_answers": True,
        }))
        assert override["learned_answers"]["saved_count"] == 0
        got2 = _payload(await mcp.call_tool("manage_profiles", {"action": "profile_get"}))
        assert got2["values"]["full_name"] == "Test Candidate"

        # Restart: a fresh server reads the same local profile and resolves learned answers.
        await mcp.call_tool("browser_close", {})
        mcp2, _ = create_server(s)
        opened3 = _payload(await mcp2.call_tool("browser_open", {
            "url": srv.base_url + "/ats/learned-form",
        }))
        assert not opened3.get("error"), opened3
        restarted = _payload(await mcp2.call_tool("browser_form", {"employer": "Acme Ltd"}))
        restarted_by_label = {x["label"]: x for x in restarted["profile_suggestions"]}
        assert restarted_by_label["What is your favourite colour?"]["value"] == "Blue"
        assert restarted_by_label["Do you hold a valid passport?"]["value"] == "yes"
        assert restarted_by_label["Have you previously worked for this employer?"]["value"] == "no"
        await mcp2.call_tool("browser_close", {})
    finally:
        try:
            await mcp.call_tool("browser_close", {})
        except Exception:
            pass
        srv.close()
