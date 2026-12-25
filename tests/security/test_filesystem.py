"""Keeping a path inside a directory, with links followed."""

from __future__ import annotations

from pathlib import Path

import pytest

from conformdag.security.filesystem import PathOutsideRootError, passes_through, resolve_inside


@pytest.fixture(name="layout")
def layout_fixture(tmp_path: Path) -> Path:
    """Return a directory holding ``repo``, its sibling ``repo-other`` and ``outside``."""
    for directory in ("repo/inner", "repo-other", "outside"):
        (tmp_path / directory).mkdir(parents=True)
    for file in ("repo/inner/file.txt", "repo-other/file.txt", "outside/file.txt"):
        (tmp_path / file).write_text("text\n", encoding="utf-8")
    return tmp_path


def _link(link: Path, target: str | Path) -> Path:
    link.symlink_to(target)
    return link


@pytest.mark.parametrize("path", ["inner/file.txt", "inner/../inner/file.txt", "missing/file.txt", "."])
def test_a_path_that_stays_inside_resolves(layout: Path, path: str) -> None:
    assert resolve_inside(layout / "repo", Path(path)) == (layout / "repo" / path).resolve()


def test_absolute_paths_and_links_that_stay_inside_resolve(layout: Path) -> None:
    root = layout / "repo"
    target = root / "inner" / "file.txt"
    _link(root / "file-link", "inner/file.txt")
    _link(root / "folder-link", root / "inner")

    assert resolve_inside(root, target) == target
    assert resolve_inside(root, Path("file-link")) == target
    assert resolve_inside(root, Path("folder-link/file.txt")) == target


def _way_out(layout: Path, shape: str, name: str) -> Path:
    """Build one way out of ``repo`` that ends at ``outside/<name>``, or at the sibling's ``<name>``."""
    root = layout / "repo"
    outside = layout / "outside"
    if shape == "dot-dot":
        return Path("../outside") / name
    if shape == "absolute":
        return outside / name
    if shape == "sibling-prefix":
        return Path("../repo-other") / name
    if shape == "file-link":
        _link(root / "way", f"../outside/{name}")
        return Path("way")
    if shape == "folder-link":
        _link(root / "way", outside)
        return Path("way") / name
    if shape == "chain":
        _link(root / "last", outside / name)
        _link(root / "middle", "last")
        _link(root / "way", "middle")
        return Path("way")
    _link(root / "back", "inner")
    _link(root / "way", f"back/../../outside/{name}")
    return Path("way")


@pytest.mark.parametrize(
    "shape", ["dot-dot", "absolute", "sibling-prefix", "file-link", "folder-link", "chain", "link-then-dot-dot"]
)
def test_every_way_out_is_refused_whether_or_not_the_target_exists(layout: Path, shape: str) -> None:
    path = _way_out(layout, shape, "file.txt")
    with pytest.raises(PathOutsideRootError) as existing:
        resolve_inside(layout / "repo", path)

    (layout / "outside" / "file.txt").unlink()
    (layout / "repo-other" / "file.txt").unlink()
    with pytest.raises(ValueError) as missing:
        resolve_inside(layout / "repo", path)

    assert str(missing.value) == str(existing.value)


def test_a_link_loop_is_the_same_error(layout: Path) -> None:
    root = layout / "repo"
    _link(root / "one", "two")
    _link(root / "two", "one")

    with pytest.raises(PathOutsideRootError):
        resolve_inside(root, Path("one"))
    with pytest.raises(PathOutsideRootError):
        resolve_inside(root, Path("one/file.txt"))


def test_a_root_reached_through_a_linked_parent_is_the_same_directory(layout: Path, tmp_path: Path) -> None:
    alias = _link(tmp_path / "alias", layout)
    target = (layout / "repo" / "inner" / "file.txt").resolve()

    assert resolve_inside(alias / "repo", Path("inner/file.txt")) == target
    assert resolve_inside(alias / "repo", alias / "repo" / "inner" / "file.txt") == target
    assert resolve_inside(alias / "repo", target) == target
    assert resolve_inside(layout / "repo", alias / "repo" / "inner" / "file.txt") == target
    assert passes_through(alias / "repo", target)
    assert not passes_through(alias / "repo", alias / "outside" / "file.txt")


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("repo/inner/file.txt", True),
        ("repo/inner/missing.txt", True),
        ("repo-other/file.txt", False),
        ("outside/file.txt", False),
        ("repo/../outside/file.txt", False),
        ("repo/inner/../../outside/file.txt", False),
        # Links stored in the root decide where these go, so the root is on the way.
        ("repo/out/file.txt", True),
        ("repo/out/../file.txt", True),
        ("into-repo-then-out/file.txt", True),
        # A link stored outside that ends in the root.
        ("into-repo/file.txt", True),
        # A link stored outside that stays outside.
        ("elsewhere/file.txt", False),
    ],
)
def test_passes_through_says_whether_the_root_decides_where_a_path_goes(
    layout: Path, path: str, expected: bool
) -> None:
    _link(layout / "repo" / "out", "../outside")
    _link(layout / "into-repo", "repo/inner")
    _link(layout / "into-repo-then-out", "repo/out")
    _link(layout / "elsewhere", "outside")

    assert passes_through(layout / "repo", layout / path) is expected
