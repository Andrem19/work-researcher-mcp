"""Path safety guard for tests and tooling.

Tests must never write to the live Work Researcher configuration, SQLite
database, browser profile, CV collection or candidate-profile folders.  The
guard is intentionally fail-closed: when the process is marked as a test
process (``WORK_RESEARCHER_TEST_MODE=1`` or pytest's ``PYTEST_CURRENT_TEST``
marker), any attempt to use a live path raises before a file or database is
created or modified.

Normal MCP/CLI processes are unaffected.
"""

from __future__ import annotations

import os
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[2]


def is_test_mode() -> bool:
    """Return True inside pytest or when the explicit test-mode flag is set."""
    flag = os.environ.get("WORK_RESEARCHER_TEST_MODE", "").strip().lower()
    return flag in {"1", "true", "yes", "on"} or bool(os.environ.get("PYTEST_CURRENT_TEST"))


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def production_path_kind(path: str | os.PathLike) -> str | None:
    """Return a short kind when *path* points at live installation data."""
    candidate = Path(os.path.expanduser(str(path)))
    root = _PROJECT_ROOT
    if candidate.resolve() == (root / "config.toml").resolve():
        return "config"
    for rel, kind in (
        ("config.example.toml", "config"),
        ("data", "data/browser/database"),
        ("CV_collection", "CV"),
        ("cvs", "CV"),
        ("profiles", "candidate profiles"),
        ("secrets", "secrets"),
        ("applications", "application data"),
    ):
        if _inside(candidate, root / rel):
            return kind
    return None


def assert_disposable_path(path: str | os.PathLike | None, *, kind: str = "path") -> None:
    """Raise before a test can touch a live Work Researcher path."""
    if path is None or not is_test_mode():
        return
    live_kind = production_path_kind(path)
    if live_kind:
        raise RuntimeError(
            f"TEST ISOLATION VIOLATION: refusing {kind} live path {Path(path)!s} "
            f"({live_kind}); tests must use temporary paths (WORK_RESEARCHER_CONFIG, "
            "WORK_RESEARCHER_DB, tmp_path)."
        )


def assert_test_environment() -> None:
    """Validate explicit path overrides at test-session startup."""
    for env_name, kind in (
        ("WORK_RESEARCHER_CONFIG", "config"),
        ("WORK_RESEARCHER_DB", "database"),
        ("WORK_RESEARCHER_BROWSER_PROFILE", "browser profile"),
    ):
        value = os.environ.get(env_name, "").strip()
        if value:
            assert_disposable_path(value, kind=kind)
