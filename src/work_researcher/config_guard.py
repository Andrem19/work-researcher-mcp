"""Integrity guard for the live ``config.toml``.

A prior regression silently replaced a 6 KB personal configuration with a
193-byte template (losing the active profile, provider credentials, search
profiles and CV sync).  This module keeps a local, gitignored last-good
checkpoint and refuses to operate on an unexpectedly degraded configuration:
it quarantines the broken file and restores the verified checkpoint
atomically.  Normal, healthy edits (including a profile switch) update the
checkpoint.  Manifest files contain no secrets.

The guard is only invoked automatically for the real project config outside
tests; helper functions accept an explicit path/state directory for isolated
tests.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .safety import assert_disposable_path, is_test_mode

_CHECKPOINT_SCHEMA = 1
_MANIFEST_NAME = "last_good.json"
_COPY_NAME = "last_good.toml"

_SECRET_PROVIDER_KEYS = {
    "adzuna": ("app_id", "app_key"),
    "reed": ("api_key",),
    "jooble": ("api_key",),
}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_toml_bytes(data: bytes) -> dict[str, Any] | None:
    try:
        return tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None


def _cv_sync_shape(raw: dict[str, Any]) -> dict[str, Any]:
    scopes: dict[str, Any] = {}
    top = raw.get("cv_sync")
    if isinstance(top, dict) and (top.get("enabled") or top.get("documents")):
        scopes["top"] = _one_sync_shape(top)
    profiles = raw.get("profiles") or {}
    if isinstance(profiles, dict):
        for profile_id, profile in profiles.items():
            if not isinstance(profile, dict):
                continue
            sync = profile.get("cv_sync")
            if isinstance(sync, dict) and (sync.get("enabled") or sync.get("documents")):
                scopes[str(profile_id)] = _one_sync_shape(sync)
    return scopes


def _one_sync_shape(sync: dict[str, Any]) -> dict[str, Any]:
    docs = []
    for item in sync.get("documents") or []:
        if not isinstance(item, dict):
            continue
        file_id = str(item.get("drive_file_id") or item.get("file_id") or "").strip()
        docs.append({
            "track": str(item.get("track") or "").strip().lower(),
            "filename": str(item.get("filename") or "").strip(),
            "file_id_fp": _sha256(file_id.encode("utf-8"))[:12] if file_id else "",
        })
    return {
        "enabled": bool(sync.get("enabled", False)),
        "auto_check": bool(sync.get("auto_check", True)),
        "documents": docs,
    }


def critical_shape(raw: dict[str, Any], *, size_bytes: int | None = None) -> dict[str, Any]:
    """Return a secret-free snapshot of settings that must not silently vanish."""
    general = raw.get("general") or {}
    profiles_raw = raw.get("profiles") or {}
    profiles: dict[str, Any] = {}
    if isinstance(profiles_raw, dict):
        for profile_id, profile in profiles_raw.items():
            if not isinstance(profile, dict):
                profiles[str(profile_id)] = {"valid_table": False}
                continue
            profiles[str(profile_id)] = {
                "inherit_legacy": bool(profile.get("inherit_legacy", False)),
                "data_dir": str(profile.get("data_dir") or ""),
                "cv_dir": str(profile.get("cv_dir") or ""),
                "has_instructions": bool(profile.get("instructions")),
            }
    providers: dict[str, Any] = {}
    raw_providers = raw.get("providers") or {}
    if isinstance(raw_providers, dict):
        for name, cfg in raw_providers.items():
            if not isinstance(cfg, dict):
                continue
            cred_keys = _SECRET_PROVIDER_KEYS.get(str(name), ())
            providers[str(name)] = {
                "enabled": bool(cfg.get("enabled", False)),
                "credentials": {
                    key: bool(str(cfg.get(key) or "").strip())
                    for key in cred_keys
                },
            }
    search = raw.get("search") or {}
    saved = search.get("profiles") or {}
    shape: dict[str, Any] = {
        "active_profile": str(general.get("active_profile") or "").strip(),
        "data_dir": str(general.get("data_dir") or ""),
        "cv_dir": str(general.get("cv_dir") or ""),
        "profiles": profiles,
        "search_profiles": sorted(str(k) for k in saved) if isinstance(saved, dict) else [],
        "providers": providers,
        "cv_sync": _cv_sync_shape(raw),
    }
    if size_bytes is not None:
        shape["size_bytes"] = int(size_bytes)
    return shape


def regression_reasons(previous: dict[str, Any], current: dict[str, Any]) -> list[str]:
    """Explain why *current* is a degraded version of *previous* (never healthy edits)."""
    reasons: list[str] = []
    prev_profiles = set((previous.get("profiles") or {}).keys())
    cur_profiles = set((current.get("profiles") or {}).keys())
    if prev_profiles and not cur_profiles:
        reasons.append("all_profiles_lost")
    elif prev_profiles - cur_profiles:
        reasons.append("profiles_lost:" + ",".join(sorted(prev_profiles - cur_profiles)))

    prev_active = str(previous.get("active_profile") or "").strip()
    cur_active = str(current.get("active_profile") or "").strip()
    if prev_active and not cur_active:
        reasons.append("active_profile_lost")
    elif prev_active and cur_active and cur_profiles and cur_active not in cur_profiles:
        reasons.append(f"active_profile_unknown:{cur_active}")
    elif prev_active and cur_active and cur_active != prev_active:
        # A deliberate switch to another configured profile is healthy, not loss.
        if cur_active in cur_profiles:
            pass
        else:
            reasons.append("active_profile_unknown")

    prev_saved = set(previous.get("search_profiles") or [])
    cur_saved = set(current.get("search_profiles") or [])
    if prev_saved and prev_saved - cur_saved:
        reasons.append("search_profiles_lost:" + ",".join(sorted(prev_saved - cur_saved)))

    prev_providers = previous.get("providers") or {}
    cur_providers = current.get("providers") or {}
    for name, pcfg in prev_providers.items():
        ccfg = cur_providers.get(name)
        if not isinstance(ccfg, dict):
            if pcfg.get("enabled"):
                reasons.append(f"provider_lost:{name}")
            continue
        if pcfg.get("enabled") and not ccfg.get("enabled"):
            reasons.append(f"provider_disabled:{name}")
        p_creds = pcfg.get("credentials") or {}
        c_creds = ccfg.get("credentials") or {}
        for key, had in p_creds.items():
            if had and not c_creds.get(key):
                reasons.append(f"provider_credentials_lost:{name}.{key}")

    prev_sync = previous.get("cv_sync") or {}
    cur_sync = current.get("cv_sync") or {}
    for scope, p_sync in prev_sync.items():
        c_sync = cur_sync.get(scope)
        if not isinstance(c_sync, dict):
            reasons.append(f"cv_sync_lost:{scope}")
            continue
        if p_sync.get("enabled") and not c_sync.get("enabled"):
            reasons.append(f"cv_sync_disabled:{scope}")
        p_docs = {
            (d.get("track"), d.get("filename"), d.get("file_id_fp"))
            for d in p_sync.get("documents") or []
        }
        c_docs = {
            (d.get("track"), d.get("filename"), d.get("file_id_fp"))
            for d in c_sync.get("documents") or []
        }
        if p_docs and not p_docs <= c_docs:
            reasons.append(f"cv_sync_documents_lost:{scope}")
    return reasons


def is_meaningful(shape: dict[str, Any]) -> bool:
    """True when the snapshot looks like a configured installation worth protecting."""
    if shape.get("profiles"):
        return True
    if shape.get("search_profiles"):
        return True
    if any(cfg.get("credentials", {}).values() for cfg in (shape.get("providers") or {}).values()):
        return True
    if any(sync.get("enabled") or sync.get("documents") for sync in (shape.get("cv_sync") or {}).values()):
        return True
    return False


def _atomic_write(path: Path, data: bytes) -> None:
    assert_disposable_path(path, kind="config guard checkpoint")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if tmp.read_bytes() != data:
            raise OSError("checkpoint temporary file verification failed")
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _checkpoint_paths(state_dir: Path) -> tuple[Path, Path]:
    return state_dir / _MANIFEST_NAME, state_dir / _COPY_NAME


def _load_checkpoint(state_dir: Path) -> tuple[dict[str, Any], bytes, dict[str, Any]] | None:
    manifest_path, copy_path = _checkpoint_paths(state_dir)
    if not manifest_path.is_file() or not copy_path.is_file():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        data = copy_path.read_bytes()
    except (OSError, ValueError):
        return None
    if manifest.get("schema") != _CHECKPOINT_SCHEMA:
        return None
    if _sha256(data) != manifest.get("checkpoint_sha256"):
        return None
    parsed = _read_toml_bytes(data)
    if parsed is None:
        return None
    if not is_meaningful(critical_shape(parsed)):
        return None
    return manifest, data, parsed


def _save_checkpoint(state_dir: Path, data: bytes, raw: dict[str, Any]) -> dict[str, Any]:
    shape = critical_shape(raw, size_bytes=len(data))
    manifest = {
        "schema": _CHECKPOINT_SCHEMA,
        "saved_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "checkpoint_sha256": _sha256(data),
        "shape": shape,
    }
    manifest_path, copy_path = _checkpoint_paths(state_dir)
    _atomic_write(copy_path, data)
    _atomic_write(
        manifest_path,
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8"),
    )
    return manifest


def _snapshot_for_report(shape: dict[str, Any]) -> dict[str, Any]:
    """Secret-free subset safe for MCP responses/logs."""
    return {
        "active_profile": shape.get("active_profile"),
        "data_dir": shape.get("data_dir"),
        "cv_dir": shape.get("cv_dir"),
        "profiles": sorted((shape.get("profiles") or {}).keys()),
        "search_profiles": list(shape.get("search_profiles") or []),
        "providers": {
            name: {
                "enabled": bool(cfg.get("enabled")),
                "configured_credentials": sum(1 for v in (cfg.get("credentials") or {}).values() if v),
            }
            for name, cfg in (shape.get("providers") or {}).items()
        },
        "cv_sync": {
            scope: {
                "enabled": bool(sync.get("enabled")),
                "documents": len(sync.get("documents") or []),
            }
            for scope, sync in (shape.get("cv_sync") or {}).items()
        },
    }


def protect_live_config(
    config_path: Path,
    *,
    state_dir: Path | None = None,
    recover: bool = True,
) -> dict[str, Any]:
    """Check the config against its last-good checkpoint and recover if degraded.

    ``config_path`` and ``state_dir`` must both be disposable when running in
    test mode; production callers use the default ``data/config_guard`` folder.
    """
    config_path = Path(config_path)
    assert_disposable_path(config_path, kind="config guard config")
    if state_dir is None:
        state_dir = config_path.parent / "data" / "config_guard"
    else:
        state_dir = Path(state_dir)
    assert_disposable_path(state_dir, kind="config guard state")
    if test_mode_production_call(config_path):
        return {"status": "skipped_test_mode", "recovered": False}

    checkpoint = _load_checkpoint(state_dir)
    raw_bytes: bytes | None = None
    raw: dict[str, Any] | None = None
    try:
        raw_bytes = config_path.read_bytes()
    except FileNotFoundError:
        raw_bytes = None
    except OSError as exc:
        return {
            "status": "unreadable",
            "recovered": False,
            "error": f"{type(exc).__name__}: {str(exc)[:160]}",
        }
    if raw_bytes is not None:
        raw = _read_toml_bytes(raw_bytes)

    if checkpoint is None:
        if raw is not None and is_meaningful(critical_shape(raw)):
            manifest = _save_checkpoint(state_dir, raw_bytes, raw)
            return {
                "status": "initialized",
                "recovered": False,
                "checkpoint_saved_at": manifest["saved_at"],
                "summary": _snapshot_for_report(manifest["shape"]),
            }
        reasons = ["invalid_toml"] if raw is None and raw_bytes is not None else ["no_meaningful_config"]
        return {
            "status": "degraded_no_checkpoint",
            "recovered": False,
            "reasons": reasons,
        }

    manifest, good_bytes, good_raw = checkpoint
    prev_shape = manifest.get("shape") or critical_shape(good_raw, size_bytes=len(good_bytes))
    if raw is None:
        reasons = ["invalid_toml"]
        cur_shape = None
    else:
        cur_shape = critical_shape(raw, size_bytes=len(raw_bytes))
        reasons = regression_reasons(prev_shape, cur_shape)

    if reasons:
        quarantine_path = None
        if raw_bytes is not None:
            quarantine_dir = state_dir / "quarantine"
            quarantine_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
            quarantine_path = quarantine_dir / f"config_regression_{stamp}.toml"
            _atomic_write(quarantine_path, raw_bytes)
            meta_path = quarantine_dir / f"config_regression_{stamp}.json"
            _atomic_write(
                meta_path,
                json.dumps(
                    {
                        "detected_at": datetime.now(UTC).isoformat(timespec="seconds"),
                        "reasons": reasons,
                        "size_bytes": len(raw_bytes),
                        "sha256": _sha256(raw_bytes),
                    },
                    ensure_ascii=False,
                    indent=2,
                ).encode("utf-8"),
            )
        if not recover:
            return {
                "status": "regression_detected",
                "recovered": False,
                "reasons": reasons,
                "quarantine_path": str(quarantine_path) if quarantine_path else None,
            }
        # Validate the checkpoint bytes again before atomically restoring them.
        restored_raw = _read_toml_bytes(good_bytes)
        if restored_raw is None or not is_meaningful(critical_shape(restored_raw)):
            raise RuntimeError("Refusing to restore an invalid config guard checkpoint")
        _atomic_write(config_path, good_bytes)
        restored_shape = critical_shape(restored_raw, size_bytes=len(good_bytes))
        # Refresh manifest timestamp only; keep the exact restored checkpoint.
        manifest["restored_at"] = datetime.now(UTC).isoformat(timespec="seconds")
        manifest_path, _ = _checkpoint_paths(state_dir)
        _atomic_write(
            manifest_path,
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8"),
        )
        return {
            "status": "recovered",
            "recovered": True,
            "reasons": reasons,
            "quarantine_path": str(quarantine_path) if quarantine_path else None,
            "restored_from": str(_checkpoint_paths(state_dir)[1]),
            "checkpoint_saved_at": manifest.get("saved_at"),
            "summary": _snapshot_for_report(restored_shape),
        }

    # Healthy config: persist a fresh checkpoint when critical settings changed.
    if raw_bytes != good_bytes and (cur_shape != prev_shape or manifest.get("shape") != cur_shape):
        new_manifest = _save_checkpoint(state_dir, raw_bytes, raw)
        return {
            "status": "checkpoint_updated",
            "recovered": False,
            "checkpoint_saved_at": new_manifest["saved_at"],
            "summary": _snapshot_for_report(cur_shape or new_manifest["shape"]),
        }
    return {
        "status": "ok",
        "recovered": False,
        "checkpoint_saved_at": manifest.get("saved_at"),
        "summary": _snapshot_for_report(cur_shape or prev_shape),
    }


def test_mode_production_call(config_path: Path) -> bool:
    """Protect the real config from accidental guard writes from tests."""
    if not is_test_mode():
        return False
    from .config import PROJECT_ROOT

    try:
        return config_path.resolve() == (PROJECT_ROOT / "config.toml").resolve()
    except OSError:
        return False


def effective_settings_snapshot(settings: Any) -> dict[str, Any]:
    """Eligible for pre/post deployment comparison (never includes secret values)."""
    ws = getattr(settings, "cv_sync", {}) or {}
    docs = ws.get("documents") or []
    return {
        "profile_id": getattr(settings, "profile_id", None),
        "profile_name": getattr(settings, "profile_name", None),
        "data_dir": str(getattr(settings, "data_dir", "")),
        "cv_dir": str(getattr(settings, "cv_dir", "")),
        "db_path": str(getattr(settings, "db_path", "")),
        "search_profiles": sorted((getattr(settings, "search_profiles", {}) or {}).keys()),
        "profiles_available": sorted((getattr(settings, "available_profiles", {}) or {}).keys()),
        "providers": {
            name: {
                "enabled": bool(getattr(settings, "provider_enabled")(name)),
                "credentials": {
                    key: bool(getattr(settings, "secret")(name, key))
                    for key in _SECRET_PROVIDER_KEYS.get(name, ())
                },
            }
            for name in (getattr(settings, "providers", {}) or {})
        },
        "cv_sync": {
            "enabled": bool(ws.get("enabled")),
            "auto_check": bool(ws.get("auto_check", True)),
            "documents": [
                {
                    "track": str(d.get("track") or ""),
                    "filename": str(d.get("filename") or ""),
                    "has_drive_id": bool(d.get("drive_file_id") or d.get("file_id")),
                }
                for d in docs if isinstance(d, dict)
            ],
        },
        "browser": {
            "headless": bool((getattr(settings, "browser", {}) or {}).get("headless")),
            "channel": (getattr(settings, "browser", {}) or {}).get("channel"),
            "pacing": {
                k: (getattr(settings, "browser", {}) or {}).get("pacing", {}).get(k)
                for k in (
                    "enabled", "max_network_retries", "captcha_max_attempts",
                    "native_edge_verification",
                )
            },
        },
        "evaluation": dict(getattr(settings, "evaluation", {}) or {}),
    }
