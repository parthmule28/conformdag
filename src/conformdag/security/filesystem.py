"""Keeping filesystem paths inside a directory, with links followed."""

from __future__ import annotations

import os
from pathlib import Path

_MAX_LINKS = 40


class PathOutsideRootError(ValueError):
    """A path does not lead to a place inside the directory it must stay in."""


def _follow(path: Path, root: Path | None) -> tuple[Path | None, bool]:
    """Resolve an absolute path one link at a time.

    Return the real path, or ``None`` when there are too many links, and whether a link stored in ``root``
    was followed. Parts that do not exist are kept as written, so a missing target resolves like a present one.
    """
    real = Path(os.sep)
    pending = list(reversed(path.parts[1:]))
    through_root = False
    links = 0
    while pending:
        name = pending.pop()
        if name == "..":
            real = real.parent
            continue
        candidate = real / name
        if not os.path.islink(candidate):
            real = candidate
            continue
        links += 1
        if links > _MAX_LINKS:
            return None, through_root
        through_root = through_root or (root is not None and real.is_relative_to(root))
        target = Path(os.readlink(candidate))
        if target.is_absolute():
            real = Path(os.sep)
            pending.extend(reversed(target.parts[1:]))
        else:
            pending.extend(reversed(target.parts))
    return real, through_root


def resolve_inside(root: Path, path: Path) -> Path:
    """Return the real path of ``path``, taken from ``root``, or raise when it is not inside ``root``.

    A relative ``path`` is taken from ``root``; an absolute one that is inside is accepted.
    Too many links, as in a link loop, raise the same error.
    """
    real_root, _ = _follow(Path.cwd() / root, None)
    real, _ = _follow(Path.cwd() / root / path, None)
    if real_root is None or real is None or not real.is_relative_to(real_root):
        raise PathOutsideRootError("path leads outside the directory it must stay in")
    return real


def passes_through(root: Path, path: Path) -> bool:
    """Say whether what ``root`` holds takes part in deciding where ``path`` leads.

    True when ``path`` ends inside ``root``, or when resolving it follows a link stored there.
    A relative ``path`` is taken from the working directory, not from ``root``.
    """
    real_root, _ = _follow(Path.cwd() / root, None)
    if real_root is None:
        return False
    real, through_root = _follow(Path.cwd() / path, real_root)
    return through_root or (real is not None and real.is_relative_to(real_root))
