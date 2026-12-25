"""Platform errors reach their callers by type and typed attributes, never by message text."""

import os
import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from platform_api_support import as_httpx, register_org_pack, write_yaml
from postgres_harness import PostgresHarnessError, PostgresTestDatabase, postgres_admin_from_environment
from ruamel.yaml import YAML
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import conformdag.platform.packs as packs_module
from conformdag.platform.packs import PackError, PackNotFoundError
from conformdag.platform.persistence.migrations import initialize_session_factory
from conformdag.platform.services import ConflictError, InvalidOperationError, NotFoundError
from conformdag.platform.services import baselines as baseline_service
from conformdag.platform.services import repositories as repository_service
from conformdag.platform.services import scans as scan_service
from conformdag.platform.services import suppressions as suppression_service
from conformdag.policy import PolicyValidationError

_ADMIN = {"Authorization": "Bearer secret-token"}
# The second message suggests every other status, and holds the separator of joined issues.
_MESSAGES = ("plain", "not found; already registered; invalid")

_REPOSITORY = {"name": "one", "path": "."}
_SUPPRESSION = {
    "policy_id": "p",
    "fingerprint": "f",
    "reason": "r",
    "owner": "o",
    "expires_at": "2030-01-01T00:00:00Z",
}
_POLICY = {
    "title": "t",
    "version": "1",
    "status": "ACTIVE",
    "severity": "high",
    "source_document": "d",
    "source_section": "s",
    "invariant": "i",
}
_GATE = {"rules": [{"type": "no-new-findings"}]}

# method, path, body, owner of the operation that raises (None: the app's PackService), operation, error, status
_HTTP_CASES: list[tuple[str, str, object, object, str, type[Exception], int]] = [
    ("POST", "/repos", _REPOSITORY, repository_service, "register_repository", ConflictError, 409),
    ("POST", "/repos", _REPOSITORY, repository_service, "register_repository", InvalidOperationError, 422),
    ("GET", "/repos/r/trends", None, repository_service, "repository_trends", NotFoundError, 404),
    ("POST", "/repos/r/scans", None, scan_service, "queue_scan", NotFoundError, 404),
    ("POST", "/scans/s/cancel", None, scan_service, "cancel_scan", NotFoundError, 404),
    ("POST", "/scans/s/cancel", None, scan_service, "cancel_scan", ConflictError, 409),
    ("GET", "/scans/s", None, scan_service, "scan_status", NotFoundError, 404),
    ("GET", "/scans/s/report", None, scan_service, "load_report", NotFoundError, 404),
    ("GET", "/scans/s/export/sarif", None, scan_service, "load_report", NotFoundError, 404),
    ("GET", "/scans/s/findings", None, scan_service, "scan_findings", NotFoundError, 404),
    ("PUT", "/repos/r/baseline", {"scan_id": "s"}, baseline_service, "set_baseline", NotFoundError, 404),
    ("PUT", "/repos/r/baseline", {"scan_id": "s"}, baseline_service, "set_baseline", ConflictError, 409),
    ("POST", "/suppressions", _SUPPRESSION, suppression_service, "create_suppression", ConflictError, 409),
    ("PATCH", "/suppressions/s", {}, suppression_service, "update_suppression", NotFoundError, 404),
    ("GET", "/packs/p/policies", None, None, "list_policies", PackNotFoundError, 404),
    ("GET", "/packs/p/policies", None, None, "list_policies", PackError, 404),
    ("GET", "/packs/p/policies", None, None, "list_policies", PolicyValidationError, 422),
    ("PUT", "/packs/p/policies/x", _POLICY, None, "upsert_policy", PackNotFoundError, 404),
    ("PUT", "/packs/p/policies/x", _POLICY, None, "upsert_policy", PackError, 422),
    ("PUT", "/packs/p/policies/x", _POLICY, None, "upsert_policy", PolicyValidationError, 422),
    ("DELETE", "/packs/p/policies/x", None, None, "delete_policy", PackNotFoundError, 404),
    ("DELETE", "/packs/p/policies/x", None, None, "delete_policy", PackError, 422),
    ("DELETE", "/packs/p/policies/x", None, None, "delete_policy", PolicyValidationError, 422),
    ("GET", "/packs/p/gates", None, None, "list_gates", PackNotFoundError, 404),
    ("GET", "/packs/p/gates", None, None, "list_gates", PackError, 404),
    ("GET", "/packs/p/gates", None, None, "list_gates", PolicyValidationError, 422),
    ("PUT", "/packs/p/gates/g", _GATE, None, "upsert_gate", PackNotFoundError, 404),
    ("PUT", "/packs/p/gates/g", _GATE, None, "upsert_gate", PackError, 422),
    ("PUT", "/packs/p/gates/g", _GATE, None, "upsert_gate", PolicyValidationError, 422),
    ("DELETE", "/packs/p/gates/g", None, None, "delete_gate", PackNotFoundError, 404),
    ("DELETE", "/packs/p/gates/g", None, None, "delete_gate", PackError, 422),
    ("DELETE", "/packs/p/gates/g", None, None, "delete_gate", PolicyValidationError, 422),
    ("POST", "/packs/p/validate", None, None, "validate_pack", PackNotFoundError, 404),
]


def _raiser(error: Exception) -> Callable[..., NoReturn]:
    def fail(*_args: object, **_kwargs: object) -> NoReturn:
        raise error

    return fail


def _error(error_type: type[Exception], message: str) -> Exception:
    if error_type is PolicyValidationError:
        return PolicyValidationError([message, "second issue"])
    return error_type(message)


@pytest.mark.parametrize(
    ("method", "path", "body", "owner", "operation", "error_type", "status"),
    _HTTP_CASES,
    ids=[f"{case[4]}-{case[5].__name__}" for case in _HTTP_CASES],
)
def test_each_error_type_maps_to_its_status_and_detail(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    body: object,
    owner: object,
    operation: str,
    error_type: type[Exception],
    status: int,
) -> None:
    target = owner if owner is not None else cast("FastAPI", client.app).state.pack_service

    for message in _MESSAGES:
        error = _error(error_type, message)
        monkeypatch.setattr(target, operation, _raiser(error))
        response = as_httpx(client).request(method, f"/api/v1{path}", json=body, headers=_ADMIN)

        assert (response.status_code, response.json()) == (status, {"detail": str(error)})


def test_validate_returns_each_issue_of_the_validator_whole(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    register_org_pack(client, tmp_path)
    issues = ["first; still the first issue", "second"]
    monkeypatch.setattr(packs_module, "load_confined_policy_pack", _raiser(PolicyValidationError(issues)))

    response = as_httpx(client).post("/api/v1/packs/org/validate", headers=_ADMIN)

    assert response.json() == {"valid": False, "errors": issues}


def test_validate_does_not_split_a_model_message_that_contains_a_semicolon(client: TestClient, tmp_path: Path) -> None:
    pack_path = register_org_pack(client, tmp_path)
    pack = cast("dict[str, Any]", YAML(typ="safe").load(pack_path))  # pyright: ignore[reportUnknownMemberType]
    pack["policies"][0]["tags"] = ["twice", "twice"]
    write_yaml(pack_path, pack)

    response = as_httpx(client).post("/api/v1/packs/org/validate", headers=_ADMIN)

    errors = cast("list[str]", response.json()["errors"])
    assert len(errors) == 1, errors
    assert "tag 'twice' is duplicated; tags must be unique" in errors[0]


class _PostgresError(Exception):
    """Shaped like a psycopg error: the constraint name travels beside the message."""

    def __init__(self, constraint_name: str | None, message: str) -> None:
        super().__init__(message)
        self.diag = SimpleNamespace(constraint_name=constraint_name)


def _failing_flush(monkeypatch: pytest.MonkeyPatch, session: Session, driver_error: BaseException) -> IntegrityError:
    """Make the flush of a new row fail, not the autoflush of an earlier query."""
    error = IntegrityError("INSERT", {}, driver_error)

    def flush(*_args: object, **_kwargs: object) -> None:
        if session.new:
            raise error

    monkeypatch.setattr(session, "flush", flush)
    return error


@pytest.mark.parametrize(
    ("driver_error", "duplicate"),
    [
        pytest.param(_PostgresError("repos_name_key", "any server text"), True, id="postgres-name"),
        pytest.param(_PostgresError("repos_pkey", "repos_name_key repos.name"), False, id="postgres-other-key"),
        pytest.param(_PostgresError(None, "Failing row contains (repos_name_key)"), False, id="postgres-not-null"),
        pytest.param(sqlite3.IntegrityError("UNIQUE constraint failed: repos.name"), True, id="sqlite-name"),
        pytest.param(sqlite3.IntegrityError("UNIQUE constraint failed: repos.id"), False, id="sqlite-other-key"),
        pytest.param(sqlite3.IntegrityError("NOT NULL constraint failed: repos.name"), False, id="sqlite-not-null"),
    ],
)
def test_only_a_duplicate_repository_name_is_a_conflict(
    platform_env: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    driver_error: BaseException,
    duplicate: bool,
) -> None:
    with initialize_session_factory(platform_env)() as session:
        error = _failing_flush(monkeypatch, session, driver_error)

        with pytest.raises(ConflictError if duplicate else IntegrityError) as raised:
            repository_service.register_repository(
                session, name="one", path=str(tmp_path), policy_pack=None, airflow_profile=None
            )

    assert (raised.value.__cause__ if duplicate else raised.value) is error


_PAIR = "suppressions.policy_id, suppressions.fingerprint"


@pytest.mark.parametrize(
    ("driver_error", "duplicate"),
    [
        pytest.param(_PostgresError("uq_suppressions_policy_fingerprint", "any server text"), True, id="postgres-pair"),
        pytest.param(
            _PostgresError("suppressions_pkey", "uq_suppressions_policy_fingerprint"), False, id="postgres-other-key"
        ),
        pytest.param(
            _PostgresError(None, "Failing row contains (uq_suppressions_policy_fingerprint)"),
            False,
            id="postgres-not-null",
        ),
        pytest.param(sqlite3.IntegrityError(f"UNIQUE constraint failed: {_PAIR}"), True, id="sqlite-pair"),
        pytest.param(sqlite3.IntegrityError("UNIQUE constraint failed: suppressions.id"), False, id="sqlite-other-key"),
    ],
)
def test_only_a_duplicate_suppression_is_a_conflict(
    platform_env: str, monkeypatch: pytest.MonkeyPatch, driver_error: BaseException, duplicate: bool
) -> None:
    with initialize_session_factory(platform_env)() as session:
        error = _failing_flush(monkeypatch, session, driver_error)

        with pytest.raises(ConflictError if duplicate else IntegrityError) as raised:
            suppression_service.create_suppression(
                session, policy_id="p", fingerprint="f", reason="r", owner="o", expires_at=datetime.now(UTC)
            )

    assert (raised.value.__cause__ if duplicate else raised.value) is error


@pytest.fixture(name="postgres_database")
def postgres_database_fixture() -> Iterator[PostgresTestDatabase]:
    """A migrated, disposable database on the guarded PostgreSQL test service."""
    try:
        with postgres_admin_from_environment(os.environ) as admin, admin.disposable_database() as database:
            database.initialize()
            yield database
    except PostgresHarnessError as error:
        pytest.fail(str(error), pytrace=False)


def _suppress(session: Session, *, fingerprint: str = "f", reason: str = "r", owner: str = "o") -> None:
    suppression_service.create_suppression(
        session,
        policy_id="p",
        fingerprint=fingerprint,
        reason=reason,
        owner=owner,
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )


@pytest.mark.postgres
def test_postgres_duplicates_are_conflicts(
    postgres_database: PostgresTestDatabase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def register(session: Session) -> None:
        repository_service.register_repository(
            session, name="one", path=str(tmp_path), policy_pack=None, airflow_profile=None
        )

    def no_existing_row(*_args: object, **_kwargs: object) -> None:
        return None

    with postgres_database.session_factory() as session:
        register(session)
        _suppress(session)
        session.commit()

        with pytest.raises(ConflictError, match="suppression already exists for this policy finding"):
            _suppress(session)
        session.rollback()

        # Skip the precheck, as a concurrent insert would, so the database reports the duplicate.
        monkeypatch.setattr(session, "scalar", no_existing_row)
        with pytest.raises(ConflictError, match="repository name already registered"):
            register(session)


@pytest.mark.postgres
def test_postgres_other_violations_are_not_conflicts(
    postgres_database: PostgresTestDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    constraint = "uq_suppressions_policy_fingerprint"
    with postgres_database.session_factory() as session, pytest.raises(IntegrityError) as missing_owner:
        _suppress(session, reason=constraint, owner=cast("str", None))
    # PostgreSQL repeats stored values in its message, so the message cannot identify the constraint.
    assert constraint in str(missing_owner.value.orig)

    monkeypatch.setattr(suppression_service, "new_id", lambda: "same-id")
    with postgres_database.session_factory() as session:
        _suppress(session, fingerprint="first")
        session.commit()
    with postgres_database.session_factory() as session, pytest.raises(IntegrityError):
        _suppress(session, fingerprint="second")
