"""What a failed iteration leaves behind: a diagnosis without credentials, and no database or connection."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import quote

import psycopg
import pytest
from sqlalchemy import text
from stress_support import (
    ITERATIONS_ENV,
    SEED_ENV,
    Iteration,
    Stress,
    StressConfig,
    StressServer,
    secrets_of,
    write_artifact,
)

from conformdag.platform.persistence.models import RepositoryRow, ScanRow

pytestmark = pytest.mark.stress

_NODE = "tests/stress/test_stress_artifacts.py::probe"


def _exists(server: StressServer, database: str) -> bool:
    with server.admin.engine.connect() as connection:
        return connection.scalar(text("SELECT count(*) FROM pg_database WHERE datname = :n"), {"n": database}) == 1


def test_a_failed_iteration_records_a_diagnosis_without_credentials(
    stress_server: StressServer, tmp_path: Path
) -> None:
    stress = Stress(stress_server, StressConfig(seed=41, iterations=1), tmp_path, _NODE)
    url = stress_server.admin.url
    password = str(url.password)
    dsn = url.render_as_string(hide_password=False)
    ran: list[Iteration] = []

    with pytest.raises(RuntimeError) as failure, stress.iteration(41) as run:
        ran.append(run)
        with run.seeding() as session:
            session.add(RepositoryRow(id="repo", name="repo", path="unused"))
            session.flush()
            session.add(ScanRow(id="scan", repository_id="repo", error=f"could not reach {dsn}"))
        run.events.record("connect", dsn=dsn, password=password)
        raise RuntimeError(f"could not reach {dsn} with password {password}")

    [artifact] = tmp_path.glob("*.json")
    document = artifact.read_text(encoding="utf-8")
    assert password not in document and quote(password, safe="") not in document
    record = json.loads(document)
    assert (record["seed"], record["iteration"], record["test"]) == (41, 1, _NODE)
    assert [row["id"] for row in record["rows"]["scans"]] == ["scan"]
    assert [entry["event"] for entry in record["events"]["MainThread"]] == ["connect"]
    assert "could not reach" in record["error"]
    note = "\n".join(failure.value.__notes__)
    assert f"{SEED_ENV}=41 {ITERATIONS_ENV}=1 mise run test:stress -- {_NODE}" in note and str(artifact) in note
    assert not _exists(stress_server, ran[0].database.name)


@pytest.mark.parametrize("password", ['quo"te', "back\\slash", "p@ss word", "clé-secrète"])
def test_a_password_is_removed_however_the_document_spells_it(tmp_path: Path, password: str) -> None:
    url = f"driver://c26_test:{quote(password, safe='')}@127.0.0.1:1/postgres"
    path = tmp_path / "artifact.json"

    write_artifact(path, {"error": f"rejected {password}", "url": url}, secrets_of(password))

    record = json.loads(path.read_text(encoding="utf-8"))
    assert record == {"error": "rejected [REDACTED]", "url": "driver://c26_test:[REDACTED]@127.0.0.1:1/postgres"}


def test_an_iteration_that_leaks_a_connection_fails_and_still_drops_its_database(
    stress_server: StressServer, tmp_path: Path
) -> None:
    stress = Stress(stress_server, StressConfig(seed=1, iterations=1), tmp_path, _NODE)
    ran: list[Iteration] = []
    leaked: list[psycopg.Connection] = []
    try:
        with pytest.raises(AssertionError, match=r"left 1 connection\(s\) open"), stress.iteration(1) as run:
            ran.append(run)
            url = run.database.url.set(drivername="postgresql").render_as_string(hide_password=False)
            leaked.append(psycopg.connect(url))
    finally:
        for connection in leaked:
            connection.close()

    assert not _exists(stress_server, ran[0].database.name)
    stress_server.assert_no_leftovers()


def test_each_iteration_has_its_own_seed_that_reruns_alone() -> None:
    configured = StressConfig.from_environment({SEED_ENV: "700", ITERATIONS_ENV: "3"})

    assert list(configured.seeds) == [700, 701, 702]
    assert list(StressConfig.from_environment({SEED_ENV: "702", ITERATIONS_ENV: "1"}).seeds) == [702]
    with pytest.raises(ValueError, match=ITERATIONS_ENV):
        StressConfig.from_environment({ITERATIONS_ENV: "0"})
