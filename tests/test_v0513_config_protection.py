"""v0.5.13: config-loss guard and test-path isolation."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from work_researcher import safety
from work_researcher.config import load_settings
from work_researcher.config_guard import (
    critical_shape,
    effective_settings_snapshot,
    protect_live_config,
    regression_reasons,
)

GOOD_CONFIG = '''
[general]
active_profile = "andrew"
cv_dir = "CV_collection"
data_dir = "data"

[search.profiles.engineering_geology]
query = "Engineering Geologist"
[search.profiles.data_engineering]
query = "Data Engineer"

[providers.adzuna]
enabled = true
app_id = "synthetic-id"
app_key = "synthetic-key"

[providers.reed]
enabled = true
api_key = ""

[profiles.andrew]
display_name = "Andrew"
inherit_legacy = true
instructions = "Use the canonical two CV tracks only."

[profiles.andrew.cv_sync]
enabled = true
auto_check = true

[[profiles.andrew.cv_sync.documents]]
track = "engineering_geology"
filename = "Geo.docx"
drive_file_id = "synthetic-geo-id"

[[profiles.andrew.cv_sync.documents]]
track = "data_engineering"
filename = "Data.docx"
drive_file_id = "synthetic-data-id"

[profiles.other]
display_name = "Other"
'''


def _seed(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(GOOD_CONFIG, encoding="utf-8")
    state = tmp_path / "guard"
    first = protect_live_config(cfg, state_dir=state)
    assert first["status"] == "initialized"
    return cfg, state


def test_truncated_template_is_quarantined_and_checkpoint_restored(tmp_path: Path) -> None:
    cfg, state = _seed(tmp_path)
    template = '[general]\ndata_dir = "data"\ncv_dir = "cvs"\n'
    cfg.write_text(template, encoding="utf-8")

    result = protect_live_config(cfg, state_dir=state)

    assert result["status"] == "recovered"
    assert result["recovered"] is True
    assert "active_profile_lost" in result["reasons"]
    assert "provider_lost:adzuna" in result["reasons"]
    assert "cv_sync_lost:andrew" in result["reasons"]
    assert cfg.read_text(encoding="utf-8") == GOOD_CONFIG
    quarantined = list((state / "quarantine").glob("config_regression_*.toml"))
    assert len(quarantined) == 1
    assert quarantined[0].read_text(encoding="utf-8") == template
    # The manifest must not leak provider credentials.
    manifest_text = (state / "last_good.json").read_text(encoding="utf-8")
    assert "synthetic-id" not in manifest_text
    assert "synthetic-key" not in manifest_text


def test_healthy_profile_switch_and_adding_provider_update_checkpoint(tmp_path: Path) -> None:
    cfg, state = _seed(tmp_path)
    switched = cfg.read_text(encoding="utf-8").replace(
        'active_profile = "andrew"', 'active_profile = "other"'
    )
    cfg.write_text(switched, encoding="utf-8")
    result = protect_live_config(cfg, state_dir=state)
    assert result["status"] == "checkpoint_updated"
    assert result["recovered"] is False
    assert result["summary"]["active_profile"] == "other"
    assert cfg.read_text(encoding="utf-8") == switched


def test_missing_credential_search_profile_and_cv_doc_are_regressions() -> None:
    raw_good = __import__("tomllib").loads(GOOD_CONFIG)
    prev = critical_shape(raw_good)
    raw_bad = __import__("tomllib").loads(GOOD_CONFIG)
    raw_bad["providers"]["adzuna"]["app_key"] = ""
    raw_bad["search"]["profiles"].pop("data_engineering")
    raw_bad["profiles"]["andrew"]["cv_sync"]["documents"].pop()
    reasons = regression_reasons(prev, critical_shape(raw_bad))
    assert "provider_credentials_lost:adzuna.app_key" in reasons
    assert any(r.startswith("search_profiles_lost:") for r in reasons)
    assert any(r.startswith("cv_sync_documents_lost:") for r in reasons)


def test_invalid_toml_is_recovered_from_last_good(tmp_path: Path) -> None:
    cfg, state = _seed(tmp_path)
    cfg.write_text("[general\nbroken", encoding="utf-8")
    result = protect_live_config(cfg, state_dir=state)
    assert result["status"] == "recovered"
    assert result["reasons"] == ["invalid_toml"]
    assert cfg.read_text(encoding="utf-8") == GOOD_CONFIG


def test_effective_snapshot_contains_no_secrets(tmp_path: Path) -> None:
    cfg, _ = _seed(tmp_path)
    settings = load_settings(cfg)
    snap = effective_settings_snapshot(settings)
    text = json.dumps(snap)
    assert "synthetic-id" not in text and "synthetic-key" not in text
    assert snap["providers"]["adzuna"]["credentials"] == {"app_id": True, "app_key": True}
    assert [d["track"] for d in snap["cv_sync"]["documents"]] == [
        "engineering_geology", "data_engineering",
    ]


def test_test_process_refuses_live_config_database_and_cv_paths(tmp_path: Path) -> None:
    # Live path guard is active because conftest sets WORK_RESEARCHER_TEST_MODE.
    with pytest.raises(RuntimeError, match="TEST ISOLATION VIOLATION"):
        safety.assert_disposable_path(safety._PROJECT_ROOT / "config.toml", kind="config")
    with pytest.raises(RuntimeError, match="TEST ISOLATION VIOLATION"):
        safety.assert_disposable_path(safety._PROJECT_ROOT / "data" / "work_researcher.db", kind="database")
    with pytest.raises(RuntimeError, match="TEST ISOLATION VIOLATION"):
        safety.assert_disposable_path(safety._PROJECT_ROOT / "CV_collection" / "x.docx", kind="CV")
    safety.assert_disposable_path(tmp_path / "config.toml", kind="config")
