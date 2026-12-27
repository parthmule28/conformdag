"""A pull changes the cached pack only after the new one is validated and installed."""

import os
import subprocess
from pathlib import Path
from shutil import copyfile

import pytest

from conformdag import packpull
from conformdag.packpull import PackPullError, pull_pack


def _git(repository: Path, *arguments: str) -> None:
    subprocess.run(["git", *arguments], cwd=repository, check=True, capture_output=True)


def _commit(repository: Path, message: str) -> None:
    _git(repository, "add", "-A")
    _git(repository, "-c", "user.email=packer@example.com", "-c", "user.name=Pack CI", "commit", "-q", "-m", message)


def _pack_repository(root: Path) -> Path:
    (root / "policies").mkdir(parents=True)
    (root / "standards").mkdir()
    copyfile("policies/pack.yaml", root / "policies/pack.yaml")
    copyfile("standards/dag-authoring.md", root / "standards/dag-authoring.md")
    _git(root, "init", "-q", "-b", "main")
    _commit(root, "org pack")
    return root


def _snapshot(cache: Path) -> dict[str, str]:
    """Every file and link in the cache, without git data and the lock file that only guards installs."""
    entries: dict[str, str] = {}
    for path in cache.rglob("*"):
        if ".git" in path.parts or path.suffix == ".lock":
            continue
        if path.is_symlink():
            entries[str(path.relative_to(cache))] = f"link to {path.readlink()}"
        elif path.is_file():
            entries[str(path.relative_to(cache))] = path.read_text(encoding="utf-8")
    return entries


def test_a_repull_installs_the_new_commit_and_keeps_a_single_copy(tmp_path: Path) -> None:
    remote = _pack_repository(tmp_path / "org")
    cache = tmp_path / "cache"
    first = pull_pack(str(remote), cache_root=cache)
    pack = remote / "policies/pack.yaml"
    pack.write_text(pack.read_text(encoding="utf-8") + "# second release\n", encoding="utf-8")
    _commit(remote, "second release")

    second = pull_pack(str(remote), cache_root=cache)

    assert second.resolved_ref != first.resolved_ref
    assert second.path.read_text(encoding="utf-8").endswith("# second release\n")
    assert second.resolved_ref in (cache / "org/.conformdag-pull.yaml").read_text(encoding="utf-8")
    assert len(list(cache.rglob("pack.yaml"))) == 1


def test_a_pull_accepts_a_pack_at_the_repository_root(tmp_path: Path) -> None:
    remote = _pack_repository(tmp_path / "org")
    (remote / "policies/pack.yaml").rename(remote / "pack.yaml")
    _commit(remote, "move the pack to the root")

    pulled = pull_pack(str(remote), cache_root=tmp_path / "cache")

    assert pulled.path == tmp_path / "cache" / "org" / "pack.yaml"
    assert pulled.path.is_file()


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        ("source_is_gone", "git clone failed"),
        ("git_is_not_installed", "git clone could not run"),
        ("git_times_out", "git clone timed out"),
        ("update_has_no_pack", "no pack.yaml found"),
        ("update_has_invalid_pack", "failed validation"),
    ],
)
def test_a_failed_repull_leaves_the_cached_pack_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, message: str
) -> None:
    remote = _pack_repository(tmp_path / "org")
    cache = tmp_path / "cache"
    pull_pack(str(remote), cache_root=cache)
    before = _snapshot(cache)

    if failure == "source_is_gone":
        remote.rename(tmp_path / "moved")
    elif failure == "git_is_not_installed":
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    elif failure == "git_times_out":

        def time_out(command: list[str], **_kwargs: object) -> object:
            raise subprocess.TimeoutExpired(command, timeout=120)

        monkeypatch.setattr(packpull.subprocess, "run", time_out)
    elif failure == "update_has_no_pack":
        (remote / "policies/pack.yaml").unlink()
        _commit(remote, "delete the pack")
    else:
        (remote / "policies/pack.yaml").write_text("policies: []\n", encoding="utf-8")
        _commit(remote, "replace the pack with an invalid one")

    with pytest.raises(PackPullError, match=message):
        pull_pack(str(remote), cache_root=cache)

    assert _snapshot(cache) == before


@pytest.mark.parametrize("previous", ["pulled", "hand_made_directory"])
def test_a_pull_that_cannot_swap_the_new_pack_in_keeps_the_previous_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, previous: str
) -> None:
    remote = _pack_repository(tmp_path / "org")
    cache = tmp_path / "cache"
    if previous == "pulled":
        pull_pack(str(remote), cache_root=cache)
    else:
        (cache / "org").mkdir(parents=True)
        (cache / "org/notes.txt").write_text("local edits\n", encoding="utf-8")
    before = _snapshot(cache)
    entry = cache.resolve() / "org"
    install = os.replace
    failures: list[Path] = []

    def fail_first_install(source: str | Path, destination: str | Path) -> None:
        if Path(destination) == entry and not failures:
            failures.append(Path(destination))
            raise OSError("disk failure")
        install(source, destination)

    monkeypatch.setattr(packpull.os, "replace", fail_first_install)

    # The CLI reports both types as a failed pull.
    with pytest.raises((OSError, PackPullError)):
        pull_pack(str(remote), cache_root=cache)

    assert failures, "the install step was never reached"
    assert _snapshot(cache) == before
    assert pull_pack(str(remote), cache_root=cache).path.is_file()


@pytest.mark.parametrize("stray", ["directory", "file"])
def test_a_pull_replaces_a_cache_entry_that_is_not_a_link(tmp_path: Path, stray: str) -> None:
    remote = _pack_repository(tmp_path / "org")
    cache = tmp_path / "cache"
    cache.mkdir()
    if stray == "directory":
        (cache / "org").mkdir()
        (cache / "org/notes.txt").write_text("stray\n", encoding="utf-8")
    else:
        (cache / "org").write_text("stray\n", encoding="utf-8")

    pulled = pull_pack(str(remote), cache_root=cache)

    assert pulled.path.is_file()
    assert "stray\n" not in _snapshot(cache).values()


def test_a_repull_does_not_delete_what_the_old_entry_linked_to_outside_the_cache(tmp_path: Path) -> None:
    remote = _pack_repository(tmp_path / "org")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "work.txt").write_text("in progress\n", encoding="utf-8")
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "org").symlink_to(checkout, target_is_directory=True)

    pulled = pull_pack(str(remote), cache_root=cache)

    assert pulled.path.is_file()
    assert (checkout / "work.txt").read_text(encoding="utf-8") == "in progress\n"


def test_a_repull_does_not_treat_the_cache_root_as_an_old_pack_entry(tmp_path: Path) -> None:
    remote = _pack_repository(tmp_path / "org")
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "org").symlink_to(cache, target_is_directory=True)

    pulled = pull_pack(str(remote), cache_root=cache)

    assert cache.is_dir()
    assert pulled.path.is_file()
    assert (cache / "org").is_symlink()


@pytest.mark.parametrize("source", ["", "/", "https://example.test/.."])
def test_a_source_that_cannot_name_a_cache_entry_is_rejected_before_anything_is_created(
    tmp_path: Path, source: str
) -> None:
    with pytest.raises(PackPullError, match="name"):
        pull_pack(source, cache_root=tmp_path / "cache")

    assert not (tmp_path / "cache").exists()
