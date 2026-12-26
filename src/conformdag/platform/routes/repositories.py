"""Repository and workspace HTTP routes."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import cast

from fastapi import Depends, FastAPI, HTTPException, Request

import conformdag.platform.app as platform_app
from conformdag.platform.app import API_PREFIX, require_admin
from conformdag.platform.contracts import (
    RepositoryCreate,
    RepositoryRegistrationResponse,
    RepositoryResponse,
    WorkspaceLoadRequest,
    WorkspaceLoadResponse,
)
from conformdag.platform.packs import PackService
from conformdag.platform.services import ConflictError, InvalidOperationError
from conformdag.platform.services import repositories as repository_service
from conformdag.platform.workspace import WorkspaceError, WorkspaceFile, load_workspace
from conformdag.security.redaction import redact_credentials

_factory = platform_app.session_factory_for
_register_workspace_packs = cast(
    "Callable[[PackService, WorkspaceFile], None]", platform_app.__dict__["_register_workspace_packs"]
)


def register_repository(request: Request, payload: RepositoryCreate) -> RepositoryRegistrationResponse:
    """Register one existing local DAG repository."""
    factory = _factory(request)
    with factory() as session:
        try:
            result = repository_service.register_repository(
                session,
                name=payload.name,
                path=payload.path,
                policy_pack=payload.policy_pack,
                airflow_profile=payload.airflow_profile,
            )
        except ConflictError as exc:
            session.rollback()
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except InvalidOperationError as exc:
            session.rollback()
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        session.commit()
        return RepositoryRegistrationResponse(id=result.id, name=result.name)


def load_workspace_file(request: Request, payload: WorkspaceLoadRequest) -> WorkspaceLoadResponse:
    """Register every workspace repository that is not already present."""
    service: PackService = request.app.state.pack_service
    try:
        workspace, _ = load_workspace(
            Path(payload.path) if payload.path else None, registered_repositories=service.repositories()
        )
    except WorkspaceError as exc:
        raise HTTPException(status_code=422, detail=redact_credentials(str(exc))) from exc
    _register_workspace_packs(service, workspace)
    factory = _factory(request)
    with factory() as session:
        registered = repository_service.register_workspace_repositories(session, workspace.repositories)
        session.commit()
    return WorkspaceLoadResponse(repositories_registered=registered)


def list_repositories(request: Request) -> list[RepositoryResponse]:
    """List every registered DAG repository."""
    factory = _factory(request)
    with factory() as session:
        repositories = repository_service.list_repositories(session)
    return [
        RepositoryResponse(
            id=repository.id,
            name=repository.name,
            path=repository.path,
            policy_pack=repository.policy_pack,
            airflow_profile=repository.airflow_profile,
            baseline_scan_id=repository.baseline_scan_id,
        )
        for repository in repositories
    ]


def register_routes(app: FastAPI) -> None:
    """Register repository and workspace endpoints in compatibility order."""
    app.post(API_PREFIX + "/repos", dependencies=[Depends(require_admin)])(register_repository)
    app.post(API_PREFIX + "/workspace/load", dependencies=[Depends(require_admin)])(load_workspace_file)
    app.get(API_PREFIX + "/repos")(list_repositories)
