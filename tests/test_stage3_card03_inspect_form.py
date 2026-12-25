"""Stage 3 card 03: browser_inspect_form across light DOM, open Shadow DOM,
nested iframes, dynamic fields, native/custom options and explicit limitations.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from mock_ats import start_mock_ats  # noqa: E402

from work_researcher import browser as browser_mod  # noqa: E402
from work_researcher.config import load_settings  # noqa: E402
from work_researcher.server import create_server  # noqa: E402

MAX_8KB = 8192


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[general]\ndata_dir = "{(tmp_path / "data").as_posix()}"\n'
        f'cv_dir = "{(tmp_path / "cvs").as_posix()}"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n'
        '[browser]\nheadless = true\nchannel = "msedge"\ndefault_timeout_ms = 8000\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir.mkdir(parents=True, exist_ok=True)
    s.cv_dir.mkdir(parents=True, exist_ok=True)
    return s


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    return json.loads(raw) if isinstance(raw, str) else raw


async def _call(mcp, name: str, args: dict) -> tuple[dict, int]:
    res = await mcp.call_tool(name, args)
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    if not isinstance(raw, str):
        raw = json.dumps(raw, ensure_ascii=False, default=str)
    return json.loads(raw), len(raw.encode("utf-8"))


def _by_name(controls: list[dict], name: str) -> dict:
    for c in controls:
        if c.get("name") == name:
            return c
    raise AssertionError(f"control name={name!r} not found; names={[c.get('name') for c in controls]}")


def _by_label(controls: list[dict], label: str) -> dict:
    for c in controls:
        if c.get("label") == label:
            return c
    raise AssertionError(f"control label={label!r} not found; labels={[c.get('label') for c in controls]}")


@pytest.fixture
async def env(tmp_path: Path):
    srv = start_mock_ats()
    s = _settings(tmp_path)
    mcp, _ = create_server(s)
    yield s, mcp, srv
    try:
        await _call(mcp, "browser_close", {})
    finally:
        srv.close()


def _assert_bounded(payload: dict, raw_bytes: int) -> None:
    assert raw_bytes <= MAX_8KB, (raw_bytes, payload.get("controls_returned"))
    compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(compact) <= MAX_8KB, len(compact)


async def test_inspect_form_light_shadow_dynamic_options_and_secrets(env) -> None:
    _s, mcp, srv = env
    await _call(mcp, "browser_open", {"url": srv.base_url + "/shadow-form"})
    data, raw = await _call(mcp, "browser_inspect_form", {})
    _assert_bounded(data, raw)
    assert data.get("ok") is True and data.get("url", "").endswith("/shadow-form")
    controls = data["controls"]
    assert data["controls_returned"] == len(controls)
    assert data["controls_total"] == data["controls_total_all"] >= 15
    for c in controls:
        for key in ("ref", "kind", "type", "label", "required", "disabled",
                    "selector", "frame"):
            assert key in c, (key, c)
        assert isinstance(c["ref"], int) and c["selector"]
        assert isinstance(c.get("shadow_path", []), list)

    full_name = _by_name(controls, "full_name")
    assert full_name["kind"] == "input" and full_name["type"] == "text"
    assert full_name["label"] == "Full name" and full_name["required"] is True
    assert full_name["disabled"] is False and full_name["selector"] == 'input[name="full_name"]'
    email = _by_name(controls, "email")
    assert email["type"] == "email" and email["value"] == "bad"
    assert "valid email" in (email.get("error") or "").lower()
    assert any("valid email" in e["text"].lower() for e in data["validation_errors"])
    years = _by_name(controls, "years")
    assert years["type"] == "number" and years["value"] == "3"
    note = _by_name(controls, "cover_note")
    assert note["kind"] == "textarea" and note["value"] == "Short note"

    country = _by_name(controls, "country")
    assert country["kind"] == "select" and country["type"] == "select"
    opts = {o["value"]: o for o in country["options"]}
    assert set(opts) >= {"uk", "ie", "us"} and opts["uk"]["selected"] is True
    assert opts["us"]["disabled"] is True and opts["us"]["label"] == "United States (disabled)"
    assert country["options_total"] == 4 and country.get("options_truncated", 0) == 0
    assert _by_name(controls, "employment_type")["options_total"] == 3

    # checkbox + radios
    consent = _by_name(controls, "consent")
    assert consent["kind"] == "checkbox" and consent["checked"] is False
    radios = [c for c in controls if c.get("name") == "travel"]
    assert len(radios) == 2 and all(c["kind"] == "radio" for c in radios)
    assert {c["value"]: c["checked"] for c in radios} == {"yes": True, "no": False}

    # hidden file input + dropzone are both discoverable
    file_input = _by_name(controls, "cv_file")
    assert file_input["kind"] == "file" and file_input["hidden"] is True
    assert file_input["accept"] == ".pdf,.docx"
    drops = [c for c in controls if c["kind"] == "dropzone"]
    assert drops and drops[0]["label"] == "CV dropzone"

    # native/custom combobox options with disabled state
    custom = _by_name(controls, "custom_mode")
    assert custom["kind"] == "combobox"
    custom_opts = {o["value"]: o for o in custom["options"]}
    assert custom_opts["hybrid"]["selected"] is True
    assert custom_opts["onsite"]["disabled"] is True
    assert custom_opts["remote"]["label"] == "Remote"

    # nested open shadowRoot tree (outer-host -> inner-fields)
    shadow_first = _by_name(controls, "first_name")
    assert shadow_first["label"] == "First name" and shadow_first["required"] is True
    assert shadow_first["data_test"] == "shadow-first"
    assert len(shadow_first["shadow_path"]) >= 2
    assert any("outer-host" in p for p in shadow_first["shadow_path"])
    shadow_mode = _by_name(controls, "shadow_mode")
    assert shadow_mode["kind"] == "select" and len(shadow_mode["options"]) == 4
    assert any(o.get("disabled") for o in shadow_mode["options"])
    assert _by_name(controls, "shadow_consent")["kind"] == "checkbox"
    assert _by_name(controls, "shadow_cv")["kind"] == "file"

    # buttons: submit/next/primary purposes, including inside shadow DOM
    by_label = {c["label"]: c for c in controls if c["kind"] == "button"}
    assert by_label["Submit application"]["purpose"] == "submit"
    assert by_label["Next"]["purpose"] == "next"
    assert by_label["Submit shadow"]["purpose"] == "submit"
    assert by_label["Submit application"]["type"] == "submit"

    # secrets/hidden inputs never exposed
    blob = json.dumps(data, ensure_ascii=False)
    assert "SuperSecret123" not in blob
    assert "secret-csrf-token" not in blob and "tok_secret_abc" not in blob
    pwd = _by_name(controls, "password")
    assert pwd.get("value") is None and pwd.get("sensitive") is True
    token_field = _by_name(controls, "api_token")
    assert token_field.get("value") is None and token_field.get("sensitive") is True
    assert not any(c.get("name") == "csrf_token" for c in controls)

    # explicit closed shadow root reporting; its contents are not traversed.
    closed = data.get("closed_shadow_roots") or []
    assert any(h.get("tag") == "closed-form-host" for h in closed)
    assert "closed-secret-value" not in blob
    assert any("Closed shadow roots" in x for x in data["limitations"])
    assert data["inaccessible_frames"] == []

    # dynamic dependent field + stale token detection + targeted reinspection
    old_token = data["state_token"]
    emp_ref = _by_name(controls, "employment_type")["ref"]
    set_res = _payload(await mcp.call_tool("browser_set", {
        "n": emp_ref, "value": "contract",
    }))
    assert set_res.get("error") is None and set_res.get("action") == "set"

    fresh, fresh_raw = await _call(mcp, "browser_inspect_form", {
        "since_state_token": old_token,
    })
    _assert_bounded(fresh, fresh_raw)
    assert fresh["stale"] is True and fresh["state_token"] != old_token
    assert "changed" in fresh["stale_hint"].lower()
    contract = _by_name(fresh["controls"], "contract_end")
    assert contract["required"] is True and contract["label"] == "Contract end date"

    same, _ = await _call(mcp, "browser_inspect_form", {
        "since_state_token": fresh["state_token"],
    })
    assert same["stale"] is False and same["state_unchanged"] is True

    targeted, target_raw = await _call(mcp, "browser_inspect_form", {
        "field_ref": str(contract["ref"]),
    })
    _assert_bounded(targeted, target_raw)
    assert targeted["targeted"] is True and targeted["controls_total"] == 1
    assert targeted["controls"][0]["id"] == "contract_end"

    # Shadow-DOM ref is actionable with browser_set; reinspection sees the value.
    shadow_ref = _by_name(controls, "first_name")["ref"]
    shadow_set = _payload(await mcp.call_tool("browser_set", {
        "n": shadow_ref, "value": "Shadow Person",
    }))
    assert shadow_set.get("error") is None
    after_shadow, _ = await _call(mcp, "browser_inspect_form", {
        "field_ref": str(shadow_ref),
    })
    assert after_shadow["controls"][0]["value"] == "Shadow Person"

    # Tool is registered with a clear schema/description.
    tools = await mcp.list_tools()
    tool = next(t for t in tools if t.name == "browser_inspect_form")
    schema = tool.input_schema if hasattr(tool, "input_schema") else tool.inputSchema
    props = schema["properties"]
    for key in ("limit", "offset", "include_options", "frame_url", "shadow_host",
                "field_ref", "since_state_token"):
        assert key in props
    desc = (tool.description or "").lower()
    assert "shadow" in desc and "iframe" in desc and "options" in desc


@pytest.mark.parametrize("path", [
    "/ats/indeed-smart-apply", "/ats/smartrecruiters", "/ats/eploy",
    "/ats/workday", "/ats/successfactors", "/ats/ashby",
])
async def test_inspect_form_across_real_ats_patterns(env, path: str) -> None:
    _s, mcp, srv = env
    opened = _payload(await mcp.call_tool("browser_open", {"url": srv.base_url + path}))
    assert opened.get("ok") is True, opened
    first, raw = await _call(mcp, "browser_inspect_form", {"limit": 20})
    _assert_bounded(first, raw)
    assert first["ok"] is True and first["url"].endswith(path)
    assert first["controls_total"] == first["controls_total_all"] >= 10
    token = first["state_token"]
    controls: list[dict] = list(first["controls"])
    data = first
    offset = first["next_offset"]
    pages = 1
    while offset is not None:
        page, page_raw = await _call(mcp, "browser_inspect_form", {
            "limit": 20, "offset": offset,
        })
        _assert_bounded(page, page_raw)
        assert page["state_token"] == token
        controls.extend(page["controls"])
        data = page
        pages += 1
        offset = page["next_offset"]
        assert pages < 10
    assert len(controls) == first["controls_total"]
    assert len({c["ref"] for c in controls}) == len(controls)
    assert any(c["kind"] == "file" for c in controls)
    assert any(c["kind"] == "button" and c.get("purpose") == "submit" for c in controls)
    assert any(c["kind"] in ("input", "select", "textarea", "combobox") for c in controls)
    blob = json.dumps(controls, ensure_ascii=False)
    assert "SecretAshby123" not in blob and "hidden-token" not in blob
    for c in controls:
        if c.get("name") in ("password", "csrf"):
            assert c.get("value") is None
    if path.endswith("/ashby"):
        by_name = {c.get("name"): c for c in controls if c.get("name")}
        assert by_name["full_name"]["required"] is True
        assert "valid email" in (by_name["email"].get("error") or "").lower()
        combo = next(c for c in controls if c["kind"] == "combobox")
        opts = {o["value"]: o for o in combo["options"]}
        assert opts["hybrid"]["selected"] is True and opts["onsite"]["disabled"] is True
        assert by_name["consent"]["kind"] == "checkbox"
        assert len([c for c in controls if c.get("name") == "travel"]) == 2
        assert by_name["cv_file"]["hidden"] is True
        assert any("valid email" in e["text"].lower() for e in data["validation_errors"]) or any(
            "valid email" in (c.get("error") or "").lower() for c in controls
        )
        # Targeted reinspection by field_ref returns that control only.
        ref = by_name["full_name"]["ref"]
        targeted, t_raw = await _call(mcp, "browser_inspect_form", {"field_ref": str(ref)})
        _assert_bounded(targeted, t_raw)
        assert targeted["targeted"] is True and targeted["controls_total"] == 1
        assert targeted["controls"][0]["name"] == "full_name"
        # Custom combobox is settable by option value/label via browser_set.
        combo_ref = combo["ref"]
        set_out = _payload(await mcp.call_tool("browser_set", {
            "n": combo_ref, "value": "remote",
        }))
        assert set_out.get("error") is None, set_out
        after_combo, _ = await _call(mcp, "browser_inspect_form", {"field_ref": str(combo_ref)})
        assert (after_combo["controls"][0]["value"] or "").lower() == "remote"
        # Checkbox/radio set works with explicit value.
        consent_ref = by_name["consent"]["ref"]
        set_cb = _payload(await mcp.call_tool("browser_set", {
            "n": consent_ref, "value": True,
        }))
        assert set_cb.get("error") is None, set_cb
        after_cb, _ = await _call(mcp, "browser_inspect_form", {"field_ref": str(consent_ref)})
        assert after_cb["controls"][0]["checked"] is True
        no_travel = next(c for c in controls if c.get("name") == "travel" and c.get("value") == "no")
        set_radio = _payload(await mcp.call_tool("browser_set", {
            "n": no_travel["ref"], "value": True,
        }))
        assert set_radio.get("error") is None, set_radio
        after_radio, _ = await _call(mcp, "browser_inspect_form", {"field_ref": str(no_travel["ref"])})
        assert after_radio["controls"][0]["checked"] is True


async def test_inspect_form_nested_iframe_shadow_and_targeted_filters(env) -> None:
    _s, mcp, srv = env
    await _call(mcp, "browser_open", {"url": srv.base_url + "/nested-iframe"})
    await _call(mcp, "browser_wait", {"text": "Iframe Shadow Form", "timeout_ms": 8000})

    data, raw = await _call(mcp, "browser_inspect_form", {})
    _assert_bounded(data, raw)
    assert len(data["frames"]) >= 2
    frame_shadow = next(f for f in data["frames"] if "/frame-shadow" in (f.get("url") or ""))
    assert frame_shadow["accessible"] is True and frame_shadow["controls"] >= 3
    fid = frame_shadow["id"]
    controls = data["controls"]
    iframe_email = _by_name(controls, "email")
    assert iframe_email["frame"] == fid and iframe_email["required"] is True
    iframe_shadow_name = _by_name(controls, "shadow_name")
    assert iframe_shadow_name["frame"] == fid
    assert iframe_shadow_name["shadow_path"]
    assert _by_name(controls, "iframe_consent")["kind"] == "checkbox"
    buttons = {c["label"]: c for c in controls if c["kind"] == "button"}
    assert buttons["Next in shadow"]["purpose"] == "next"
    assert buttons["Submit iframe"]["purpose"] == "submit"

    # Targeted frame filter returns only that iframe's controls.
    frame_only, frame_raw = await _call(mcp, "browser_inspect_form", {
        "frame_url": "/frame-shadow",
    })
    _assert_bounded(frame_only, frame_raw)
    assert frame_only["controls"]
    assert all(c["frame"] == fid for c in frame_only["controls"])
    assert frame_only["controls_total"] < data["controls_total"]

    # Targeted shadow-host filter returns controls inside the nested shadow root.
    shadow_only, shadow_raw = await _call(mcp, "browser_inspect_form", {
        "shadow_host": "shadow-fields-frame",
    })
    _assert_bounded(shadow_only, shadow_raw)
    shadow_names = {c.get("name") for c in shadow_only["controls"]}
    assert {"shadow_name", "iframe_consent"} <= shadow_names
    assert all(any("shadow-fields-frame" in p for p in c["shadow_path"])
               for c in shadow_only["controls"])

    # iframe+shadow ref works through browser_set and targeted reinspection.
    ref = iframe_shadow_name["ref"]
    res = _payload(await mcp.call_tool("browser_set", {
        "n": ref, "value": "Iframe Shadow Value",
    }))
    assert res.get("error") is None
    after, _ = await _call(mcp, "browser_inspect_form", {"field_ref": str(ref)})
    assert after["controls"][0]["value"] == "Iframe Shadow Value"

    # no-match filters report explicitly rather than silently omitting.
    missing, _ = await _call(mcp, "browser_inspect_form", {"frame_url": "no-such-frame"})
    assert missing["controls"] == [] and missing["warnings"]


async def test_inspect_form_complex_form_budget_pagination_and_inaccessible_frame(
    env, monkeypatch,
) -> None:
    s, mcp, srv = env
    await _call(mcp, "browser_open", {"url": srv.base_url + "/complex-form"})
    first, raw = await _call(mcp, "browser_inspect_form", {"limit": 60})
    _assert_bounded(first, raw)
    total = first["controls_total"]
    assert total >= 101, total
    assert first["controls_total_all"] == total
    assert first["offset"] == 0 and first["limit"] == 60
    assert first["controls_returned"] == len(first["controls"]) <= 60
    assert first["controls_truncated"] is True and first["has_more"] is True
    assert first["next_offset"] == first["controls_returned"]
    token = first["state_token"]

    all_controls: list[dict] = list(first["controls"])
    offset = first["next_offset"]
    pages = 1
    while offset is not None:
        page, page_raw = await _call(mcp, "browser_inspect_form", {
            "limit": 60, "offset": offset,
        })
        _assert_bounded(page, page_raw)
        assert page["state_token"] == token
        all_controls.extend(page["controls"])
        pages += 1
        assert pages < 30
        offset = page["next_offset"]
    refs = [c["ref"] for c in all_controls]
    assert len(refs) == len(set(refs)) == total
    assert {c["name"] for c in all_controls if c["kind"] == "input"} == {f"f{i}" for i in range(90)}
    assert {c["name"] for c in all_controls if c["kind"] == "select"} == {f"s{i}" for i in range(10)}
    selects = [c for c in all_controls if c["kind"] == "select"]
    assert all(c["options_total"] == 30 for c in selects)
    assert any(c.get("options_truncated", 0) > 0 for c in selects)
    assert any(c["kind"] == "button" and c["purpose"] == "submit" for c in all_controls)
    assert any(c["required"] for c in all_controls)

    # Options can be omitted from the payload while totals remain explicit.
    no_opts, no_opts_raw = await _call(mcp, "browser_inspect_form", {
        "include_options": False, "limit": 10, "offset": 90,
    })
    _assert_bounded(no_opts, no_opts_raw)
    assert no_opts["options_included"] is False
    assert all("options" not in c for c in no_opts["controls"])
    sel = next(c for c in no_opts["controls"] if c["kind"] == "select")
    assert sel["options_total"] == 30

    # Inaccessible iframe is reported explicitly; accessible controls still return.
    session = browser_mod.get_session(s)
    real_frames = session._page_frames

    class InaccessibleFrame:
        url = "https://blocked.example/ats-frame"
        name = "blocked_ats"

        async def evaluate(self, *_args, **_kwargs):
            raise RuntimeError("Execution context blocked by cross-origin policy")

    monkeypatch.setattr(
        session, "_page_frames",
        lambda p: [p.main_frame, InaccessibleFrame()],
    )
    with_frame, with_raw = await _call(mcp, "browser_inspect_form", {"limit": 10})
    _assert_bounded(with_frame, with_raw)
    assert with_frame["ok"] is True
    assert with_frame["controls"]
    assert any(f.get("url") == "https://blocked.example/ats-frame"
               and f.get("error") for f in with_frame["inaccessible_frames"])
    assert any(f["id"] == 1 and f["accessible"] is False for f in with_frame["frames"])
    assert any("Inaccessible iframes" in x for x in with_frame["limitations"])
    monkeypatch.setattr(session, "_page_frames", real_frames)
