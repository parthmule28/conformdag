"""A policy pack that lies in a registered repository, and its documents, stay inside that repository."""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi.testclient import TestClient
from platform_api_support import as_httpx, write_yaml
from sqlalchemy import select

from conformdag.platform.app import PlatformSettings, create_app
from conformdag.platform.db import RepositoryRow, initialize_session_factory
from conformdag.platform.worker import WorkerSettings, run_worker_once
from conformdag.platform.workspace import WorkspaceError

_ADMIN = {"Authorization": "Bearer secret-token"}
_OUTSIDE_TEXT = "text-that-lives-outside-the-repository"
_PACK_MESSAGE = (
    "a policy pack in the repository leads outside the repository; "
    "pass --policy-pack with the path of a pack outside the repository to use it"
)
_DOCUMENT_MESSAGE = (
    "AIR-DET-001: the source document leads outside the repository; "
    "pass --policy-pack with a pack outside the repository to use documents from elsewhere"
)
_REFUSED = "leads outside the repository; register the path of a pack outside the repository to use it"
_SOURCE = "standards/dag-authoring.md"


class Platform:
    """The HTTP API and the worker over one SQLite database."""

    def __init__(self, tmp_path: Path, workspace: Path | None = None) -> None:
        self.dsn = f"sqlite:///{tmp_path / 'platform.db'}"
        self.factory = initialize_session_factory(self.dsn)
        settings = PlatformSettings(dsn=self.dsn, admin_token="secret-token")
        app = create_app(self.factory, settings, workspace_path=workspace)
        self.http = as_httpx(TestClient(app, base_url="http://localhost", raise_server_exceptions=False))

    def register(self, name: str, path: Path, policy_pack: Path | None = None) -> httpx.Response:
        payload = {"name": name, "path": str(path), "policy_pack": str(policy_pack) if policy_pack else None}
        return self.http.post("/api/v1/repos", json=payload, headers=_ADMIN)

    def load(self, workspace: Path) -> httpx.Response:
        return self.http.post("/api/v1/workspace/load", json={"path": str(workspace)}, headers=_ADMIN)

    def scan(self, name: str) -> dict[str, Any]:
        repositories = cast("list[dict[str, Any]]", self.http.get("/api/v1/repos").json())
        repository_id = next(repository["id"] for repository in repositories if repository["name"] == name)
        triggered = self.http.post(f"/api/v1/repos/{repository_id}/scans", headers=_ADMIN)
        scan_id = triggered.json()["scan_id"]
        assert run_worker_once(self.factory, self.dsn, WorkerSettings()) == scan_id
        return cast("dict[str, Any]", self.http.get(f"/api/v1/scans/{scan_id}").json())

    def packs(self) -> dict[str, dict[str, Any]]:
        listed = self.http.get("/api/v1/packs")
        assert listed.status_code == 200, listed.text
        return {pack["name"]: pack for pack in cast("list[dict[str, Any]]", listed.json())}

    def stored_repositories(self) -> list[str]:
        with self.factory() as session:
            return list(session.scalars(select(RepositoryRow.name).order_by(RepositoryRow.name)))


@pytest.fixture(name="repository")
def repository_fixture(build_repository: Callable[[Path], Path], tmp_path: Path) -> Path:
    """A repository beside an ``outside`` folder that holds a copy of its pack and standards."""
    root = build_repository(tmp_path / "repo")
    outside = tmp_path / "outside"
    (outside / "standards").mkdir(parents=True)
    (outside / "policies").mkdir()
    shutil.copyfile(root / "policies" / "pack.yaml", outside / "policies" / "pack.yaml")
    shutil.copyfile(root / _SOURCE, outside / _SOURCE)
    (outside / "document.md").write_text(f"{_OUTSIDE_TEXT}\n", encoding="utf-8")
    return root


def _relink(path: Path, target: Path | str) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)
    path.symlink_to(target)


def _change_standards(repository: Path) -> None:
    """Change the standards document, so every hash the repository's pack records for it is out of date."""
    document = repository / _SOURCE
    document.write_text(document.read_text(encoding="utf-8") + "\nA new paragraph.\n", encoding="utf-8")


def _name_an_outside_document(repository: Path) -> None:
    pack = repository / "policies" / "pack.yaml"
    pack.write_text(pack.read_text(encoding="utf-8").replace(_SOURCE, "../outside/document.md", 1), encoding="utf-8")


def _workspace(
    tmp_path: Path,
    *,
    repository_pack: str | None = "./repo/policies/pack.yaml",
    listed: str | None = None,
    registers: bool = True,
) -> Path:
    """Write a workspace that registers ``repo``, lists a pack on its own, or both."""
    payload: dict[str, Any] = {"schema_version": "1"}
    if registers:
        payload["repositories"] = [{"name": "core", "path": "./repo", "policy_pack": repository_pack}]
    if listed is not None:
        payload["policy_packs"] = [{"name": "org", "path": listed}]
    path = tmp_path / "workspace.yaml"
    write_yaml(path, payload)
    return path


def _nothing_from_outside(tmp_path: Path, *answers: object) -> None:
    for answer in answers:
        assert str(tmp_path / "outside") not in str(answer)
        assert _OUTSIDE_TEXT not in str(answer)


@pytest.mark.parametrize("stale", [False, True], ids=["current", "stale"])
@pytest.mark.parametrize("change", ["pack-link", "document"])
def test_a_registered_pack_that_starts_leading_outside_is_refused_everywhere(
    repository: Path, tmp_path: Path, change: str, stale: bool
) -> None:
    workspace = _workspace(tmp_path, listed="./repo/policies/pack.yaml")
    platform = Platform(tmp_path, workspace)
    assert platform.load(workspace).status_code == 200
    assert platform.scan("core")["status"] == "succeeded"
    assert platform.packs()["org"]["error"] is None
    if stale:
        _change_standards(repository)
        assert platform.http.get("/api/v1/packs/org/policies").status_code == 200
        assert "source hash mismatch" in platform.packs()["org"]["error"]

    if change == "pack-link":
        _relink(repository / "policies" / "pack.yaml", "../../outside/policies/pack.yaml")
        message, target = _PACK_MESSAGE, tmp_path / "outside" / "policies" / "pack.yaml"
    else:
        _name_an_outside_document(repository)
        message, target = _DOCUMENT_MESSAGE, tmp_path / "outside" / "document.md"

    for present in (True, False):
        if not present:
            target.unlink()
        packs = platform.packs()
        for name in ("org", "repo/core"):
            assert packs[name]["error"] == message
            assert (packs[name]["id"], packs[name]["version"], packs[name]["policy_count"]) == (None, None, 0)
        for path in ("policies", "gates"):
            answer = platform.http.get(f"/api/v1/packs/org/{path}")
            assert (answer.status_code, answer.json()) == (422, {"detail": message})
        validated = platform.http.post("/api/v1/packs/org/validate", headers=_ADMIN)
        assert validated.json() == {"valid": False, "errors": [message]}
        scan = platform.scan("core")
        assert (scan["status"], scan["error"]) == ("failed", message)
        _nothing_from_outside(tmp_path, packs, scan)


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("PUT", "policies/AIR-DET-001", "policy"),
        ("DELETE", "policies/AIR-DET-001", None),
        ("PUT", "gates/release", {"rules": []}),
        ("DELETE", "gates/release", None),
    ],
    ids=("upsert-policy", "delete-policy", "upsert-gate", "delete-gate"),
)
def test_a_pack_that_leads_outside_cannot_be_edited(
    repository: Path, tmp_path: Path, method: str, path: str, body: object
) -> None:
    platform = Platform(tmp_path, _workspace(tmp_path, listed="./repo/policies/pack.yaml"))
    if body == "policy":
        body = _unchanged_policy(platform)
    pack = repository / "policies" / "pack.yaml"
    _relink(pack, "../../outside/policies/pack.yaml")
    outside = (tmp_path / "outside" / "policies" / "pack.yaml").read_bytes()

    answer = platform.http.request(method, f"/api/v1/packs/org/{path}", json=body, headers=_ADMIN)

    assert (answer.status_code, answer.json()) == (422, {"detail": _PACK_MESSAGE})
    assert pack.is_symlink()
    assert (tmp_path / "outside" / "policies" / "pack.yaml").read_bytes() == outside


def _unchanged_policy(platform: Platform) -> dict[str, Any]:
    """The body that saves AIR-DET-001 as it is."""
    policies = cast("list[dict[str, Any]]", platform.http.get("/api/v1/packs/org/policies").json())
    policy = next(item for item in policies if item["id"] == "AIR-DET-001")
    fields = ("title", "version", "status", "severity", "source_document", "source_section", "invariant")
    return {name: policy[name] for name in fields}


@pytest.mark.parametrize("change", ["pack-link", "document", "edit-names-outside"])
def test_a_stale_pack_that_leads_outside_is_refused_before_anything_is_read(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    platform = Platform(tmp_path, _workspace(tmp_path, listed="./repo/policies/pack.yaml"))
    body = _unchanged_policy(platform)
    _change_standards(repository)
    pack = repository / "policies" / "pack.yaml"
    before = pack.read_bytes()
    requests: list[tuple[str, str, object]] = [("PUT", "policies/AIR-DET-001", body)]
    if change == "edit-names-outside":
        body = {**body, "source_document": "../outside/document.md"}
        requests = [("PUT", "policies/AIR-DET-001", body)]
        message, readable = _DOCUMENT_MESSAGE, {pack}
    else:
        requests += [("GET", "policies", None), ("GET", "gates", None), ("DELETE", "policies/AIR-DET-001", None)]
        requests += [("PUT", "gates/release", {"rules": []}), ("POST", "validate", None)]
        if change == "pack-link":
            _relink(pack, "../../outside/policies/pack.yaml")
            message, readable = _PACK_MESSAGE, set[Path]()
        else:
            _name_an_outside_document(repository)
            before = pack.read_bytes()
            message, readable = _DOCUMENT_MESSAGE, {pack}
    opened: set[Path] = set()
    real_open = cast("Callable[..., Any]", Path.open)

    def recording_open(path: Path, *args: Any, **kwargs: Any) -> Any:
        opened.add(path.resolve())
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", recording_open)
    for method, path, sent in requests:
        answer = platform.http.request(method, f"/api/v1/packs/org/{path}", json=sent, headers=_ADMIN)
        if path == "validate":
            assert answer.json() == {"valid": False, "errors": [message]}
        else:
            assert (answer.status_code, answer.json()) == (422, {"detail": message}), path
    monkeypatch.undo()

    # The pack may be read to learn which documents it names. No document is read, and nothing outside.
    assert {path for path in opened if path.is_relative_to(tmp_path)} <= readable
    if change != "pack-link":
        assert pack.read_bytes() == before


def test_a_stale_pack_can_be_edited_and_still_fails_a_scan(repository: Path, tmp_path: Path) -> None:
    platform = Platform(tmp_path, _workspace(tmp_path, listed="./repo/policies/pack.yaml"))
    assert platform.load(_workspace(tmp_path, listed="./repo/policies/pack.yaml")).status_code == 200
    body = _unchanged_policy(platform)
    _change_standards(repository)

    saved = platform.http.put("/api/v1/packs/org/policies/AIR-DET-001", json=body, headers=_ADMIN)

    assert saved.status_code == 200, saved.text
    scan = platform.scan("core")
    assert scan["status"] == "failed"
    assert "AIR-DET-002: source hash mismatch" in scan["error"]
    assert "AIR-DET-001" not in scan["error"]


def test_an_edit_cannot_make_a_repository_pack_name_an_outside_document(repository: Path, tmp_path: Path) -> None:
    platform = Platform(tmp_path, _workspace(tmp_path, listed="./repo/policies/pack.yaml"))
    body = _unchanged_policy(platform)
    pack = repository / "policies" / "pack.yaml"
    before = pack.read_bytes()

    for target in ("../outside/document.md", str(tmp_path / "outside" / "document.md")):
        answer = platform.http.put(
            "/api/v1/packs/org/policies/AIR-DET-001", json={**body, "source_document": target}, headers=_ADMIN
        )
        assert (answer.status_code, answer.json()) == (422, {"detail": _DOCUMENT_MESSAGE})
    assert pack.read_bytes() == before

    saved = platform.http.put("/api/v1/packs/org/policies/AIR-DET-001", json=body, headers=_ADMIN)
    assert saved.status_code == 200, saved.text
    assert platform.packs()["org"]["error"] is None


def test_an_edit_of_a_pack_at_the_repository_root_cannot_read_above_it(repository: Path, tmp_path: Path) -> None:
    pack = repository / "pack.yaml"
    (repository / "policies" / "pack.yaml").rename(pack)
    platform = Platform(tmp_path, _workspace(tmp_path, repository_pack=None, listed="./repo/pack.yaml"))
    body = _unchanged_policy(platform)
    (tmp_path / "standards").mkdir()
    (tmp_path / "standards" / "above.md").write_text(f"{_OUTSIDE_TEXT}\n", encoding="utf-8")
    before = pack.read_bytes()

    answer = platform.http.put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json={**body, "source_document": "standards/above.md"},
        headers=_ADMIN,
    )

    assert (answer.status_code, answer.json()) == (422, {"detail": _DOCUMENT_MESSAGE})
    assert pack.read_bytes() == before


def _lead_the_pack_outside(repository: Path, shape: str) -> Path:
    """Make a pack path inside the repository lead outside it, and return that path."""
    named = repository / "policies" / "pack.yaml"
    if shape == "file-link":
        _relink(named, "../../outside/policies/pack.yaml")
    elif shape == "folder-link":
        _relink(repository / "linked", "../outside/policies")
        return repository / "linked" / "pack.yaml"
    elif shape == "chain":
        _relink(repository / "last", "../outside/policies/pack.yaml")
        _relink(repository / "middle", "last")
        _relink(named, "../middle")
    elif shape == "loop":
        _relink(named, "other.yaml")
        _relink(repository / "policies" / "other.yaml", "pack.yaml")
    else:
        shutil.copytree(repository.parent / "outside", repository.parent / "repo-other")
        _relink(named, "../../repo-other/policies/pack.yaml")
    return named


@pytest.mark.parametrize("shape", ["file-link", "folder-link", "chain", "loop", "sibling-name"])
def test_registration_refuses_a_pack_path_the_repository_leads_outside(
    repository: Path, tmp_path: Path, shape: str
) -> None:
    named = _lead_the_pack_outside(repository, shape)
    platform = Platform(tmp_path)

    for present in (True, False):
        if not present:
            (tmp_path / "outside" / "policies" / "pack.yaml").unlink()
        answer = platform.register("core", repository, named)
        assert (answer.status_code, answer.json()) == (422, {"detail": f"policy pack {_REFUSED}"})
    assert platform.stored_repositories() == []


@pytest.mark.parametrize(
    ("entry", "label"),
    [("repository", "repository core policy pack"), ("listed", "policy pack org")],
)
def test_a_workspace_with_a_pack_that_leads_outside_is_refused(
    repository: Path, tmp_path: Path, entry: str, label: str
) -> None:
    _lead_the_pack_outside(repository, "file-link")
    named = "./repo/policies/pack.yaml"
    workspace = _workspace(
        tmp_path,
        repository_pack=named if entry == "repository" else None,
        listed=named if entry == "listed" else None,
    )

    for present in (True, False):
        if not present:
            (tmp_path / "outside" / "policies" / "pack.yaml").unlink()
        with pytest.raises(WorkspaceError) as refused:
            Platform(tmp_path, workspace)
        assert str(refused.value) == f"{label} {_REFUSED}"
        _nothing_from_outside(tmp_path, refused.value)

    platform = Platform(tmp_path)
    assert platform.load(workspace).status_code >= 400
    assert platform.packs() == {}


def test_a_listed_pack_inside_an_api_registered_repository_is_held_inside_it(repository: Path, tmp_path: Path) -> None:
    platform = Platform(tmp_path)
    assert platform.register("core", repository).status_code == 200
    workspace = _workspace(tmp_path, registers=False, listed="./repo/policies/pack.yaml")
    assert platform.load(workspace).status_code == 200
    assert platform.packs()["org"]["error"] is None

    _lead_the_pack_outside(repository, "file-link")

    assert platform.packs()["org"]["error"] == _PACK_MESSAGE
    assert platform.load(workspace).status_code >= 400


def test_a_listed_pack_that_led_outside_before_start_up_is_refused_when_read(repository: Path, tmp_path: Path) -> None:
    assert Platform(tmp_path).register("core", repository).status_code == 200
    _lead_the_pack_outside(repository, "file-link")

    # Start-up reads the workspace before it can see the repositories registered through the API.
    platform = Platform(tmp_path, _workspace(tmp_path, registers=False, listed="./repo/policies/pack.yaml"))

    listed = platform.packs()["org"]
    assert (listed["error"], listed["id"]) == (_PACK_MESSAGE, None)
    answer = platform.http.put("/api/v1/packs/org/gates/release", json={"rules": []}, headers=_ADMIN)
    assert (answer.status_code, answer.json()) == (422, {"detail": _PACK_MESSAGE})


def test_a_pack_in_another_registered_repository_stays_inside_that_one(
    repository: Path, tmp_path: Path, build_repository: Callable[[Path], Path]
) -> None:
    shared = build_repository(tmp_path / "shared")
    platform = Platform(tmp_path)
    assert platform.register("shared", shared).status_code == 200
    assert platform.register("core", repository, shared / "policies" / "pack.yaml").status_code == 200
    assert platform.scan("core")["status"] == "succeeded"

    _relink(shared / "policies" / "pack.yaml", "../../outside/policies/pack.yaml")

    scan = platform.scan("core")
    assert (scan["status"], scan["error"]) == ("failed", _PACK_MESSAGE)
    refused = platform.register("late", repository, shared / "policies" / "pack.yaml")
    assert (refused.status_code, refused.json()) == (422, {"detail": f"policy pack {_REFUSED}"})


def test_a_chosen_pack_outside_every_repository_keeps_working(repository: Path, tmp_path: Path) -> None:
    central = tmp_path / "outside" / "policies" / "pack.yaml"
    workspace = _workspace(tmp_path, repository_pack=str(central), listed=str(central))
    platform = Platform(tmp_path, workspace)
    assert platform.load(workspace).status_code == 200
    assert platform.register("by-api", repository, central).status_code == 200

    assert platform.packs()["org"]["error"] is None
    for name in ("core", "by-api"):
        assert platform.scan(name)["status"] == "succeeded"


def test_a_repository_reached_through_a_linked_parent_keeps_working(
    build_repository: Callable[[Path], Path], tmp_path: Path
) -> None:
    build_repository(tmp_path / "real" / "repo")
    (tmp_path / "alias").symlink_to(tmp_path / "real")
    root = tmp_path / "alias" / "repo"
    platform = Platform(tmp_path)

    assert platform.register("core", root, root / "policies" / "pack.yaml").status_code == 200

    assert platform.scan("core")["status"] == "succeeded"


def test_an_operator_link_into_the_repository_keeps_its_documents_inside(repository: Path, tmp_path: Path) -> None:
    alias = tmp_path / "operator-pack.yaml"
    alias.symlink_to(repository / "policies" / "pack.yaml")
    platform = Platform(tmp_path)
    assert platform.register("core", repository, alias).status_code == 200
    assert platform.scan("core")["status"] == "succeeded"

    _name_an_outside_document(repository)

    scan = platform.scan("core")
    assert (scan["status"], scan["error"]) == ("failed", _DOCUMENT_MESSAGE)
