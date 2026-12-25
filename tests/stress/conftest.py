"""Fixtures for the stress scenarios. Run them with ``mise run test:stress``; see README.md."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from stress_support import (
    ARTIFACT_DIR_ENV,
    Stress,
    StressConfig,
    StressServer,
    postgres_harness,
)


@pytest.fixture(scope="session")
def stress_server() -> Iterator[StressServer]:
    """Connect through the guarded C26 harness, only when a stress test asks."""
    try:
        with postgres_harness.postgres_admin_from_environment(os.environ) as admin:
            server = StressServer(admin)
            yield server
            server.assert_no_leftovers()
    except postgres_harness.PostgresHarnessError as error:
        pytest.fail(str(error), pytrace=False)


@pytest.fixture(scope="session")
def stress_artifacts(tmp_path_factory: pytest.TempPathFactory) -> Path:
    configured = os.environ.get(ARTIFACT_DIR_ENV)
    return Path(configured) if configured else tmp_path_factory.mktemp("stress-artifacts")


@pytest.fixture
def stress(stress_server: StressServer, stress_artifacts: Path, request: pytest.FixtureRequest) -> Stress:
    node = cast("pytest.Item", cast("Any", request).node)  # pytest leaves FixtureRequest.node unannotated
    return Stress(stress_server, StressConfig.from_environment(os.environ), stress_artifacts, node.nodeid)
