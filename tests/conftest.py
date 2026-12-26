"""Global pytest isolation guards for Work Researcher.

Tests are allowed to use temporary paths only.  The guard is installed before
any test module is imported and checks explicit overrides plus every live
write path at the API boundary.
"""

from __future__ import annotations

import os

import pytest

os.environ["WORK_RESEARCHER_TEST_MODE"] = "1"


@pytest.fixture(autouse=True)
def _work_researcher_test_isolation_guard():
    from work_researcher.safety import assert_test_environment

    assert_test_environment()
    yield
    assert_test_environment()
