"""Files the scanned repository names stay inside it."""

from __future__ import annotations

import shutil
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from cli_boundary_support import (
    CALLER_KEY,
    ISOLATED_NAMES,
    KEY_NAME,
    ProviderStub,
    assert_scanned,
    invoke,
    notes,
    serve_provider,
)
from typer.testing import Result

_OUTSIDE_TEXT = "text-that-lives-outside-the-repository"
_COMMANDS: list[tuple[str, ...]] = [("scan",), ("fix",), ("scan", "--preview-model-context")]
_PATH_SHAPES = ["dot-dot", "absolute", "file-link", "folder-link"]


@pytest.fixture(name="caller_server")
def caller_server_fixture() -> Iterator[ProviderStub]:
    """A provider that the caller names."""
    yield from serve_provider()


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*ISOLATED_NAMES, "CONFORMDAG_PLATFORM_DSN"):
        monkeypatch.delenv(name, raising=False)


def _scan(root: Path, *arguments: str) -> Result:
    return invoke("scan", "--path", str(root), *arguments)


def _configure(root: Path, extra: str) -> None:
    (root / "conformdag.yaml").write_text(
        'config_version: "1"\nscan:\n  policy_pack: policies/pack.yaml\n' + extra, encoding="utf-8"
    )


def _name_pack(root: Path, configured: str) -> None:
    (root / "conformdag.yaml").write_text(
        f'config_version: "1"\nscan:\n  policy_pack: "{configured}"\n', encoding="utf-8"
    )


@pytest.fixture(name="repository")
def repository_fixture(build_repository: Callable[[Path], Path], tmp_path: Path) -> Path:
    """A repository beside an ``outside`` folder that holds a copy of its pack, standards and settings."""
    root = build_repository(tmp_path / "repo")
    outside = tmp_path / "outside"
    (outside / "standards").mkdir(parents=True)
    (outside / "policies").mkdir()
    shutil.copyfile(root / "policies" / "pack.yaml", outside / "policies" / "pack.yaml")
    shutil.copyfile(root / "standards" / "dag-authoring.md", outside / "standards" / "dag-authoring.md")
    (outside / "settings.yaml").write_text(f"marker: {_OUTSIDE_TEXT}\n", encoding="utf-8")
    (outside / "document.md").write_text(f"{_OUTSIDE_TEXT}\n", encoding="utf-8")
    return root


def _relink(path: Path, target: Path | str) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target)


def _assert_refused(result: Result, message: str, tmp_path: Path) -> None:
    assert result.exit_code == 2, result.stdout + result.stderr
    assert result.stdout == ""
    assert result.stderr == f"error: {message}\n"
    assert str(tmp_path / "outside") not in result.stderr
    assert _OUTSIDE_TEXT not in result.stderr


def _same_refusal_without_the_target(
    run: Callable[[], Result], outside_target: Path, message: str, tmp_path: Path
) -> None:
    """Run once with the outside target present and once with it gone: the answer must not change."""
    _assert_refused(run(), message, tmp_path)
    outside_target.unlink()
    _assert_refused(run(), message, tmp_path)


_CONFIG_MESSAGE = "conformdag.yaml leads outside the repository"


@pytest.mark.parametrize("command", _COMMANDS, ids=" ".join)
def test_a_linked_project_file_must_stay_inside(repository: Path, tmp_path: Path, command: Sequence[str]) -> None:
    _relink(repository / "conformdag.yaml", "../outside/settings.yaml")

    _same_refusal_without_the_target(
        lambda: invoke(*command, "--path", str(repository)),
        tmp_path / "outside" / "settings.yaml",
        _CONFIG_MESSAGE,
        tmp_path,
    )


def test_a_linked_project_file_that_stays_inside_is_read(repository: Path) -> None:
    (repository / "settings").mkdir()
    (repository / "conformdag.yaml").rename(repository / "settings" / "conformdag.yaml")
    (repository / "conformdag.yaml").symlink_to("settings/conformdag.yaml")

    assert_scanned(_scan(repository))


_PACK_MESSAGE = "scan.policy_pack leads outside the repository; pass --policy-pack to use that pack"


def _name_an_outside_pack(repository: Path, shape: str) -> None:
    outside = repository.parent / "outside" / "policies" / "pack.yaml"
    if shape == "dot-dot":
        _name_pack(repository, "../outside/policies/pack.yaml")
    elif shape == "absolute":
        _name_pack(repository, str(outside))
    elif shape == "file-link":
        _relink(repository / "policies" / "pack.yaml", "../../outside/policies/pack.yaml")
        _name_pack(repository, "policies/pack.yaml")
    else:
        _relink(repository / "linked", "../outside/policies")
        _name_pack(repository, "linked/pack.yaml")


@pytest.mark.parametrize("command", _COMMANDS, ids=" ".join)
@pytest.mark.parametrize("shape", _PATH_SHAPES)
def test_the_pack_the_project_file_names_must_stay_inside(
    repository: Path, tmp_path: Path, shape: str, command: Sequence[str]
) -> None:
    _name_an_outside_pack(repository, shape)

    _same_refusal_without_the_target(
        lambda: invoke(*command, "--path", str(repository)),
        tmp_path / "outside" / "policies" / "pack.yaml",
        _PACK_MESSAGE,
        tmp_path,
    )


def test_a_sibling_folder_with_a_longer_name_is_outside(repository: Path, tmp_path: Path) -> None:
    shutil.copytree(tmp_path / "outside", tmp_path / "repo-other")
    _name_pack(repository, "../repo-other/policies/pack.yaml")

    _assert_refused(_scan(repository), _PACK_MESSAGE, tmp_path)


def test_the_project_file_may_name_a_bundled_pack_or_an_absolute_path_inside(repository: Path) -> None:
    for configured in ("community", str(repository / "policies" / "pack.yaml")):
        _name_pack(repository, configured)

        assert_scanned(_scan(repository))


_LINKED_PACK_MESSAGE = (
    "a policy pack in the repository leads outside the repository; "
    "pass --policy-pack with the path of a pack outside the repository to use it"
)


def _link_the_pack_outside(repository: Path, shape: str) -> Path:
    """Make a pack path inside the repository lead outside, and return that path."""
    named = repository / "policies" / "pack.yaml"
    if shape == "file-link":
        _relink(named, "../../outside/policies/pack.yaml")
    elif shape == "folder-link":
        _relink(repository / "linked", "../outside/policies")
        return repository / "linked" / "pack.yaml"
    elif shape == "policies-link":
        _relink(repository / "policies", "../outside/policies")
    elif shape == "chain":
        _relink(repository / "last", "../outside/policies/pack.yaml")
        _relink(repository / "middle", "last")
        _relink(named, "../middle")
    else:
        _relink(named, "other.yaml")
        _relink(repository / "policies" / "other.yaml", "pack.yaml")
    return named


@pytest.mark.parametrize("command", _COMMANDS, ids=" ".join)
@pytest.mark.parametrize("shape", ["file-link", "folder-link", "policies-link", "chain", "loop"])
def test_a_pack_path_in_the_repository_must_stay_inside_whoever_chose_it(
    repository: Path, tmp_path: Path, shape: str, command: Sequence[str]
) -> None:
    named = _link_the_pack_outside(repository, shape)

    _same_refusal_without_the_target(
        lambda: invoke(*command, "--path", str(repository), "--policy-pack", str(named)),
        tmp_path / "outside" / "policies" / "pack.yaml",
        _LINKED_PACK_MESSAGE,
        tmp_path,
    )


@pytest.mark.parametrize("path_option", ["repository", "link-to-repository"])
@pytest.mark.parametrize("pack_option", ["repository", "link-to-repository"])
def test_a_linked_pack_is_refused_through_a_linked_repository_path(
    repository: Path, tmp_path: Path, path_option: str, pack_option: str
) -> None:
    _relink(repository / "policies" / "pack.yaml", "../../outside/policies/pack.yaml")
    alias = tmp_path / "link-to-repository"
    alias.symlink_to(repository)
    names = {"repository": repository, "link-to-repository": alias}

    result = _scan(names[path_option], "--policy-pack", str(names[pack_option] / "policies" / "pack.yaml"))

    _assert_refused(result, _LINKED_PACK_MESSAGE, tmp_path)


@pytest.mark.parametrize("command", _COMMANDS, ids=" ".join)
@pytest.mark.parametrize("shape", ["file-link", "policies-link"])
def test_the_default_pack_must_stay_inside(
    repository: Path, tmp_path: Path, shape: str, command: Sequence[str]
) -> None:
    (repository / "conformdag.yaml").unlink()
    _link_the_pack_outside(repository, shape)

    _same_refusal_without_the_target(
        lambda: invoke(*command, "--path", str(repository)),
        tmp_path / "outside" / "policies" / "pack.yaml",
        _PACK_MESSAGE,
        tmp_path,
    )


_SOURCE = "standards/dag-authoring.md"
_DOCUMENT_MESSAGE = (
    "AIR-DET-001: the source document leads outside the repository; "
    "pass --policy-pack with a pack outside the repository to use documents from elsewhere"
)


def _first_document(repository: Path, declared: str) -> None:
    pack = repository / "policies" / "pack.yaml"
    pack.write_text(pack.read_text(encoding="utf-8").replace(_SOURCE, declared, 1), encoding="utf-8")


def _name_an_outside_document(repository: Path, shape: str) -> str:
    if shape == "dot-dot":
        return "../outside/document.md"
    if shape == "absolute":
        return str(repository.parent / "outside" / "document.md")
    if shape == "file-link":
        _relink(repository / "standards" / "linked.md", "../../outside/document.md")
        return "standards/linked.md"
    _relink(repository / "linked", "../outside")
    return "linked/document.md"


@pytest.mark.parametrize("command", _COMMANDS, ids=" ".join)
@pytest.mark.parametrize("shape", _PATH_SHAPES)
def test_source_documents_of_a_repository_pack_must_stay_inside(
    repository: Path, tmp_path: Path, shape: str, command: Sequence[str]
) -> None:
    _first_document(repository, _name_an_outside_document(repository, shape))

    _same_refusal_without_the_target(
        lambda: invoke(*command, "--path", str(repository)),
        tmp_path / "outside" / "document.md",
        _DOCUMENT_MESSAGE,
        tmp_path,
    )


def test_no_document_is_read_while_another_leads_outside(repository: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pack = repository / "policies" / "pack.yaml"
    head, _, tail = pack.read_text(encoding="utf-8").rpartition(_SOURCE)
    pack.write_text(f"{head}../outside/document.md{tail}", encoding="utf-8")
    read: list[Path] = []
    original = Path.read_text

    def record(self: Path, *args: Any, **kwargs: Any) -> str:
        read.append(self)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", record)

    result = _scan(repository)

    assert result.exit_code == 2
    assert "leads outside the repository" in result.stderr
    assert not [path for path in read if path.suffix == ".md"]


def test_a_pack_at_the_repository_root_does_not_search_above_it(repository: Path, tmp_path: Path) -> None:
    pack = repository / "pack.yaml"
    (repository / "policies" / "pack.yaml").rename(pack)
    pack.write_text(pack.read_text(encoding="utf-8").replace(_SOURCE, "standards/above.md"), encoding="utf-8")
    _name_pack(repository, "pack.yaml")
    (tmp_path / "standards").mkdir()
    (tmp_path / "standards" / "above.md").write_text(f"{_OUTSIDE_TEXT}\n", encoding="utf-8")

    result = _scan(repository)

    assert result.exit_code == 2
    assert f"source document does not exist: {repository / 'standards' / 'above.md'}" in result.stderr
    assert "hash mismatch" not in result.stderr


def test_a_repository_document_of_an_outside_pack_must_stay_inside(repository: Path, tmp_path: Path) -> None:
    pack = tmp_path / "packs" / "org" / "pack.yaml"
    pack.parent.mkdir(parents=True)
    shutil.copyfile(repository / "policies" / "pack.yaml", pack)
    _relink(repository / "standards" / "dag-authoring.md", "../../outside/document.md")

    _same_refusal_without_the_target(
        lambda: _scan(repository, "--policy-pack", str(pack)),
        tmp_path / "outside" / "document.md",
        "AIR-DET-001: the source document leads outside the repository",
        tmp_path,
    )


_SUPPRESSIONS_MESSAGE = "scan.suppressions leads outside the repository"


def _name_an_outside_file(repository: Path, shape: str, outside: Path, name: str) -> str | None:
    """Return the setting that leads to ``outside``, or ``None`` when the default path does."""
    if shape == "default-path":
        _relink(repository / ".conformdag" / name, f"../../outside/{outside.name}")
        return None
    if shape == "dot-dot":
        return f"../outside/{outside.name}"
    if shape == "absolute":
        return str(outside)
    if shape == "file-link":
        _relink(repository / name, f"../outside/{outside.name}")
        return name
    _relink(repository / "linked", "../outside")
    return f"linked/{outside.name}"


@pytest.mark.parametrize("shape", [*_PATH_SHAPES, "default-path"])
def test_suppressions_must_stay_inside(repository: Path, tmp_path: Path, shape: str) -> None:
    outside = tmp_path / "outside" / "settings.yaml"
    configured = _name_an_outside_file(repository, shape, outside, "suppressions.yaml")
    if configured is not None:
        _configure(repository, f'  suppressions: "{configured}"\n')

    _same_refusal_without_the_target(lambda: _scan(repository), outside, _SUPPRESSIONS_MESSAGE, tmp_path)


def test_refused_suppressions_stop_the_scan_before_any_request(
    repository: Path, caller_server: ProviderStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(KEY_NAME, CALLER_KEY)
    _configure(repository, "  suppressions: ../outside/settings.yaml\nsemantic:\n  model: repo-model\n")

    result = _scan(repository, "--semantic", "--semantic-base-url", caller_server.url)

    assert result.exit_code == 2
    assert result.stderr == f"error: {_SUPPRESSIONS_MESSAGE}\n"
    assert caller_server.authorizations == []


_CACHE_MESSAGE = "semantic.cache_path leads outside the repository"


@pytest.mark.parametrize("shape", [*_PATH_SHAPES, "default-path", "lock"])
def test_the_semantic_cache_must_stay_inside(
    repository: Path,
    tmp_path: Path,
    caller_server: ProviderStub,
    monkeypatch: pytest.MonkeyPatch,
    shape: str,
) -> None:
    monkeypatch.setenv(KEY_NAME, CALLER_KEY)
    outside = tmp_path / "outside" / "cache.json"
    outside.write_text("{}", encoding="utf-8")
    if shape == "lock":
        lock = repository / ".conformdag" / "semantic-cache.json.lock"
        _relink(lock, "../../outside/cache.json")
        configured = None
    else:
        configured = _name_an_outside_file(repository, shape, outside, "semantic-cache.json")
    setting = "" if configured is None else f'  cache_path: "{configured}"\n'
    _configure(repository, "semantic:\n  model: repo-model\n" + setting)
    arguments = ("--semantic", "--semantic-base-url", caller_server.url)

    _assert_refused(_scan(repository, *arguments), _CACHE_MESSAGE, tmp_path)
    assert outside.read_text(encoding="utf-8") == "{}"
    outside.unlink()
    _assert_refused(_scan(repository, *arguments), _CACHE_MESSAGE, tmp_path)
    assert not outside.exists()
    assert caller_server.authorizations == []
    assert_scanned(_scan(repository))


def test_the_semantic_cache_never_replaces_a_source_file(
    repository: Path, caller_server: ProviderStub, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(KEY_NAME, CALLER_KEY)
    _configure(repository, "semantic:\n  model: repo-model\n  cache_path: dags/violations.py\n")
    source = (repository / "dags" / "violations.py").read_bytes()

    result = _scan(repository, "--semantic", "--semantic-base-url", caller_server.url)

    assert_scanned(result)
    assert caller_server.authorizations
    assert (repository / "dags" / "violations.py").read_bytes() == source
    assert "semantic cache persistence failed" in caplog.text


# What keeps working.


def test_a_caller_chosen_pack_outside_keeps_working_with_its_documents(repository: Path, tmp_path: Path) -> None:
    result = _scan(repository, "--policy-pack", str(tmp_path / "outside" / "policies" / "pack.yaml"))

    assert_scanned(result)
    assert notes(result) == ""


def test_a_bundled_pack_keeps_working(repository: Path) -> None:
    assert_scanned(_scan(repository, "--policy-pack", "community"))


def test_a_subfolder_scan_may_use_a_pack_above_it(
    build_repository: Callable[[Path], Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = build_repository(tmp_path / "project")
    (project / "work" / "sub" / "dags").mkdir(parents=True)
    (project / "dags" / "violations.py").rename(project / "work" / "sub" / "dags" / "violations.py")
    monkeypatch.chdir(project / "work")

    result = invoke("scan", "--path", "sub", "--policy-pack", "../policies/pack.yaml")

    assert_scanned(result)
    assert notes(result) == ""


def test_policy_commands_keep_working_inside_the_policies_folder(
    build_repository: Callable[[Path], Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = build_repository(tmp_path / "repo")
    monkeypatch.chdir(root / "policies")

    for arguments in (("validate-policies",), ("policy", "show", "AIR-DET-001")):
        result = invoke(*arguments, "--path", "pack.yaml")

        assert result.exit_code == 0, result.stderr


def test_a_repository_reached_through_a_linked_parent_keeps_working(
    build_repository: Callable[[Path], Path], tmp_path: Path
) -> None:
    real = tmp_path / "real"
    build_repository(real / "repo")
    (tmp_path / "alias").symlink_to(real)
    root = tmp_path / "alias" / "repo"

    for arguments in ((), ("--policy-pack", str(root / "policies" / "pack.yaml"))):
        result = _scan(root, *arguments)

        assert_scanned(result)
        assert notes(result) == ""


def test_links_that_stay_inside_keep_working(repository: Path) -> None:
    (repository / "shared").mkdir()
    (repository / "policies" / "pack.yaml").rename(repository / "shared" / "pack.yaml")
    (repository / "policies" / "pack.yaml").symlink_to("../shared/pack.yaml")
    (repository / "standards").rename(repository / "shared" / "standards")
    (repository / "standards").symlink_to("shared/standards")

    assert_scanned(_scan(repository, "--policy-pack", str(repository / "policies" / "pack.yaml")))


def test_an_operator_link_into_the_repository_keeps_its_documents_inside(repository: Path, tmp_path: Path) -> None:
    alias = tmp_path / "operator-pack.yaml"
    alias.symlink_to(repository / "policies" / "pack.yaml")

    assert_scanned(_scan(repository, "--policy-pack", str(alias)))

    _first_document(repository, "../outside/document.md")

    _assert_refused(_scan(repository, "--policy-pack", str(alias)), _DOCUMENT_MESSAGE, tmp_path)


# doctor reads the same project files.


@pytest.mark.parametrize("shape", _PATH_SHAPES)
def test_doctor_refuses_an_outside_pack_setting(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    _name_an_outside_pack(repository, shape)
    monkeypatch.chdir(repository)

    before = invoke("doctor")
    (tmp_path / "outside" / "policies" / "pack.yaml").unlink()
    after = invoke("doctor")

    assert before.exit_code == after.exit_code == 1
    assert before.stdout == after.stdout
    assert f"FAIL pack: {_PACK_MESSAGE}" in " ".join(before.stdout.split())


@pytest.mark.parametrize("target", ["settings.yaml", "missing.yaml"])
def test_doctor_refuses_an_outside_project_file(repository: Path, monkeypatch: pytest.MonkeyPatch, target: str) -> None:
    _relink(repository / "conformdag.yaml", f"../outside/{target}")
    monkeypatch.chdir(repository)

    result = invoke("doctor")

    assert result.exit_code == 1
    assert f"FAIL config: {_CONFIG_MESSAGE}" in " ".join(result.stdout.split())
    assert _OUTSIDE_TEXT not in result.stdout


def test_doctor_does_not_count_the_packs_behind_a_linked_policies_folder(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without a readable settings file, doctor looks for the pack itself.
    (repository / "conformdag.yaml").write_text("not: [valid", encoding="utf-8")
    _link_the_pack_outside(repository, "policies-link")
    folder = tmp_path / "outside" / "policies"
    monkeypatch.chdir(repository)

    (folder / "second.yaml").write_text("{}", encoding="utf-8")
    two_packs = invoke("doctor")
    for pack in folder.iterdir():
        pack.unlink()
    no_pack = invoke("doctor")

    assert two_packs.stdout == no_pack.stdout
    assert f"FAIL pack: {_LINKED_PACK_MESSAGE}" in " ".join(no_pack.stdout.split())
