"""Git-native policy pack distribution: pull, validate, and record resolved refs."""

from __future__ import annotations

import fcntl
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import unquote

from ruamel.yaml import YAML

from conformdag.policy import PolicyValidationError, load_policy_pack
from conformdag.security.filesystem import PathOutsideRootError, resolve_inside

RESERVED_SOURCE_SCHEMES = ("platform://",)
DEFAULT_CACHE_ROOT = Path(".conformdag") / "packs"
GIT_TIMEOUT_SECONDS: Final[int] = 120
PACK_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_SSH_SCHEMES: Final = frozenset({"ssh", "git+ssh", "ssh+git"})
_HOST_AND_PORT: Final = re.compile(r"(\[[^\]]*\]|[^:\[\]]*)(:\d*)?")
_URL_IN_TEXT: Final = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"]+")


class PackPullError(RuntimeError):
    """Raised when a pack cannot be pulled, validated, or recorded."""


@dataclass(frozen=True)
class PulledPack:
    """The result of one explicit pack pull."""

    name: str
    path: Path
    source: str
    resolved_ref: str


def _split_url(source: str) -> tuple[str, str, str] | None:
    """Split a URL into scheme, user information and the rest; ``None`` for a local path or ``host:path``."""
    scheme, separator, rest = source.partition("://")
    if not separator or _transport(scheme) == "file":
        return None
    authority = re.split("[/?#]", rest, maxsplit=1)[0]
    userinfo, at, _ = authority.rpartition("@")
    if not at and not _HOST_AND_PORT.fullmatch(authority):
        # Not host:port, so an unencoded "/", "?" or "#" in the password cut the authority short.
        userinfo, at, _ = rest.rpartition("@")
    return scheme, userinfo, rest[len(userinfo) + len(at) :]


def _transport(scheme: str) -> str:
    return scheme.rsplit("::", 1)[-1].lower()


def _stored_source(source: str) -> str:
    """The source as it is stored and printed: no user name, password, query or fragment.

    SSH keeps the user name, without which the address does not work.
    """
    parts = _split_url(source)
    if parts is None:
        return source
    scheme, userinfo, rest = parts
    user = userinfo.partition(":")[0]
    login = f"{user}@" if user and _transport(scheme) in _SSH_SCHEMES else ""
    return f"{scheme}://{login}{re.split('[?#]', rest, maxsplit=1)[0]}"


def _hide(output: str, source: str) -> str:
    """Take what the stored source leaves out of what git printed about ``source``."""
    parts = _split_url(source)
    if parts is None:
        return output
    scheme, userinfo, rest = parts
    # git's traces write "'" as '\'' and "!" as '\!'. Undo that, or the source and password are not found.
    output = output.replace("'\\''", "'").replace("'\\!'", "!")
    output = output.replace(source, _stored_source(source))
    typed = source.partition("://")[2]
    if not userinfo and ":" in typed.partition("/")[0] and "@" in typed:
        # A port, or a password that begins with digits and holds an unencoded "/": hide it either way.
        output = output.replace(typed.rpartition("@")[0], "[REDACTED]")
    output = _URL_IN_TEXT.sub(lambda found: _stored_source(found.group()), output)
    user, _, password = userinfo.partition(":")
    query = rest.partition("#")[0].partition("?")[2]  # curl's trace shows it outside a URL too
    for secret in {password, unquote(password), query} - {""}:
        output = re.sub(rf"(?<![A-Za-z0-9]){re.escape(secret)}(?![A-Za-z0-9])", "[REDACTED]", output)
    if user and _transport(scheme) not in _SSH_SCHEMES:
        # curl's trace names the user outside a URL. A token is often given as the user name.
        output = output.replace(f"'{user}'", "'[REDACTED]'")
    return output


def _git(*arguments: str, cwd: Path | None = None, env: Mapping[str, str] | None = None, source: str = "") -> str:
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["git", *arguments],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        # The exception holds the command, which can name the source as typed.
        raise PackPullError(f"git {arguments[0]} timed out after {GIT_TIMEOUT_SECONDS} seconds") from None
    except OSError as exc:
        raise PackPullError(f"git {arguments[0]} could not run: {exc}") from exc
    if completed.returncode != 0:
        raise PackPullError(f"git {arguments[0]} failed: {_hide(completed.stderr.strip(), source)}")
    return completed.stdout.strip()


def _clone(source: str, destination: Path) -> None:
    """Clone ``source`` so that the clone records it without its login and query.

    Git is given the stored form, with an ``insteadOf`` rule in the environment that connects to
    ``source`` in its place, so ``source`` itself never reaches the clone.
    """
    stored = _stored_source(source)
    if stored == source:
        _git("clone", "--quiet", "--", source, str(destination), source=source)
        return
    rule = _environment_with_git_setting(f"url.{source}.insteadOf", stored)
    if _git("ls-remote", "--get-url", "--", stored, env=rule, source=source) == source:
        _git("clone", "--quiet", "--", stored, str(destination), env=rule, source=source)
        return
    # git before 2.31 reads no settings from the environment. With no reflog, which would name
    # ``source``, the address of the remote is the only record of it.
    _git("clone", "--quiet", "--config", "core.logAllRefUpdates=false", "--", source, str(destination), source=source)
    _git("remote", "set-url", "--", "origin", stored, cwd=destination, source=source)


def _environment_with_git_setting(key: str, value: str) -> dict[str, str]:
    """This process's environment with one more git setting, as git 2.31 and later read it."""
    count = os.environ.get("GIT_CONFIG_COUNT", "")
    index = int(count) if count.isdigit() else 0
    return {
        **os.environ,
        "GIT_CONFIG_COUNT": str(index + 1),
        f"GIT_CONFIG_KEY_{index}": key,
        f"GIT_CONFIG_VALUE_{index}": value,
    }


def _validate_pack_name(name: str) -> str:
    if not PACK_NAME_PATTERN.fullmatch(name):
        raise PackPullError(
            "pack name must be a single path-safe identifier containing only letters, digits, '.', '_' or '-'"
        )
    return name


def pack_name_from_source(source: str) -> str:
    """Derive the local cache name from a git URL or reject reserved schemes."""
    for scheme in RESERVED_SOURCE_SCHEMES:
        if source.startswith(scheme):
            raise PackPullError(
                f"source scheme {scheme} is reserved for a future platform-backed registry and is not implemented"
            )
    stored = _stored_source(source)
    cleaned = stored.rstrip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[: -len(".git")]
    name = cleaned.rsplit("/", 1)[-1]
    if not name:
        raise PackPullError(f"cannot derive a pack name from source: {stored}")
    return _validate_pack_name(name)


def pull_pack(
    source: str,
    *,
    cache_root: Path | None = None,
    name: str | None = None,
) -> PulledPack:
    """Pull a policy pack from a git URL using ambient git credentials.

    The pack must live inside the pulled repository (pack.yaml at its root or
    under policies/). Provenance and schema validation run before the pull is
    recorded; the resolved commit ref is stored beside the pack and updating
    requires an explicit re-pull. The recorded source holds no user name,
    password or query, except the user name of an SSH address.
    """
    pack_name = pack_name_from_source(source) if name is None else _validate_pack_name(name)
    root = (cache_root or DEFAULT_CACHE_ROOT).resolve()
    root.mkdir(parents=True, exist_ok=True)
    destination = root / pack_name
    staging = Path(tempfile.mkdtemp(prefix=f".{pack_name}-", dir=root))
    installed = False
    try:
        _clone(source, staging)
        ref = _git("rev-parse", "HEAD", cwd=staging)
        try:
            pack_path = _locate_pack(staging)
            load_policy_pack(pack_path, staging)
        except (PackPullError, PolicyValidationError) as exc:
            raise PackPullError(f"pulled pack {pack_name} failed validation: {exc}") from exc
        stored = _stored_source(source)
        _record_ref(staging, stored, ref)
        _install_staged_pack(staging, destination, root, pack_name)
        installed = True
        return PulledPack(name=pack_name, path=_locate_pack(destination), source=stored, resolved_ref=ref)
    finally:
        if not installed and (staging.exists() or staging.is_symlink()):
            _remove_cache_entry(staging)


def _locate_pack(destination: Path) -> Path:
    candidates = [destination / "pack.yaml", destination / "policies" / "pack.yaml"]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise PackPullError(f"no pack.yaml found in the pulled repository at {destination}")


def _remove_cache_entry(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _install_staged_pack(staging: Path, destination: Path, root: Path, pack_name: str) -> None:
    """Atomically publish a staged pack while preserving the previous pointer."""
    lock_path = root / f".{pack_name}.lock"
    with lock_path.open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            _install_staged_pack_locked(staging, destination, root, pack_name)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _install_staged_pack_locked(staging: Path, destination: Path, root: Path, pack_name: str) -> None:
    version = root / f".{pack_name}-version-{uuid.uuid4().hex}"
    link = root / f".{pack_name}-link-{uuid.uuid4().hex}"
    backup: Path | None = None
    old_target: Path | None = None
    swapped = False
    try:
        os.replace(staging, version)
        link.symlink_to(version.name, target_is_directory=True)
        if destination.exists() or destination.is_symlink():
            if destination.is_symlink():
                old_target = destination.resolve(strict=False)
            else:
                backup = Path(tempfile.mkdtemp(prefix=f".{pack_name}-backup-", dir=root))
                _remove_cache_entry(backup)
                os.replace(destination, backup)
        os.replace(link, destination)
        swapped = True
    except OSError:
        if backup is not None and not (destination.exists() or destination.is_symlink()):
            with suppress(OSError):
                os.replace(backup, destination)
        if link.exists() or link.is_symlink():
            with suppress(OSError):
                _remove_cache_entry(link)
        if not swapped and (version.exists() or version.is_symlink()):
            with suppress(OSError):
                _remove_cache_entry(version)
        raise
    finally:
        if link.exists() or link.is_symlink():
            with suppress(OSError):
                _remove_cache_entry(link)
    if backup is not None and (backup.exists() or backup.is_symlink()):
        with suppress(OSError):
            _remove_cache_entry(backup)
    if old_target is not None and old_target != version:
        try:
            old_target = resolve_inside(root, old_target)
        except PathOutsideRootError:
            return
        if old_target == root.resolve():
            return
        with suppress(OSError):
            _remove_cache_entry(old_target)


def _record_ref(destination: Path, source: str, ref: str) -> None:
    manifest = {
        "source": source,
        "resolved_ref": ref,
        "pulled_at": _timestamp(),
    }
    stream = destination / ".conformdag-pull.yaml"
    yaml = YAML()
    with stream.open("w", encoding="utf-8") as handle:
        yaml.dump(manifest, handle)  # pyright: ignore[reportUnknownMemberType]


def _timestamp() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat()
