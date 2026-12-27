"""Importing ConformDAG has no side effects, and its core packages load no framework.

This file is also the script of the fresh interpreter that looks for side effects: ``_probe`` imports
the modules it is given and reports each effect under the module whose body was running.
"""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.machinery
import json
import logging
import os
import re
import signal
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType
from typing import Any, cast

_SRC = Path(__file__).resolve().parents[2] / "src"
# Subtrees outside the import contract, with the reason.
_EXCLUDED = {"conformdag.platform.migrations": "Alembic runs these as scripts; nothing imports them as a library"}

# Audit events that are side effects, matched as prefixes. An "open" counts when it can write.
_EVENTS = (
    "os.mkdir",
    "os.rmdir",
    "os.remove",
    "os.rename",
    "os.link",
    "os.symlink",
    "os.truncate",
    "os.chmod",
    "os.chown",
    "os.utime",
    "os.setxattr",
    "shutil.",
    "tempfile.",
    "subprocess.",
    "os.system",
    "os.exec",
    "os.spawn",
    "os.posix_spawn",
    "os.fork",
    "os.kill",
    "pty.",
    "socket.",
    "sqlite3.",
    "_thread.start",
    "os.chdir",
    "os.putenv",
    "os.unsetenv",
)
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
# The project's own variables and the ones that commonly hold keys.
_WATCHED_VARIABLES = re.compile(
    r"^CONFORMDAG_|API_?KEY|ACCESS_KEY|SECRET|TOKEN|PASSW(OR)?D|CREDENTIAL|DSN|DATABASE_URL", re.IGNORECASE
)


def _state() -> dict[str, object]:
    """What changes without raising an audit event."""
    root = logging.getLogger()
    return {
        "signal handlers": {number: signal.getsignal(number) for number in signal.valid_signals()},
        "sys.path": list(sys.path),
        "root logger": (
            root.level,
            root.disabled,
            list(root.handlers),
            list(root.filters),
            logging.root.manager.disable,
        ),
    }


class _Probe(importlib.abc.MetaPathFinder):
    """Charge each effect to the innermost ConformDAG module whose body is running."""

    def __init__(self) -> None:
        self.effects: list[tuple[str, str, str]] = []
        self.armed = False
        self._running = ["between imports"]
        self._before = _state()

    def record(self, effect: str, detail: str = "") -> None:
        if self.armed:
            self.effects.append((self._running[-1], effect, detail))

    def audit(self, event: str, args: tuple[object, ...]) -> None:
        if event == "open":
            path, _, flags = args
            if not isinstance(path, int) and cast("int", flags) & _WRITE_FLAGS:
                self.record("open for writing", repr(path))
        elif event.startswith(_EVENTS):
            self.record(event)

    def compare(self) -> None:
        now = _state()
        for name, value in now.items():
            if value != self._before[name]:
                self.record(f"{name} changed")
        self._before = now

    def find_spec(
        self, fullname: str, path: Sequence[str] | None, target: ModuleType | None = None, /
    ) -> importlib.machinery.ModuleSpec | None:
        if fullname.partition(".")[0] != "conformdag":
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path, target)
        if spec is None or spec.loader is None:
            return spec
        loader = cast("Any", spec.loader)
        execute = loader.exec_module

        def charged(module: ModuleType) -> None:
            self.compare()  # what changed so far belongs to the importer
            self._running.append(fullname)
            try:
                execute(module)
            finally:
                self.compare()
                self._running.pop()

        loader.exec_module = charged
        return spec


def _watch_variables(probe: _Probe) -> None:
    environ = cast("Any", type(os.environ))
    original = environ.__getitem__

    def read(mapping: object, key: str | bytes) -> object:
        if _WATCHED_VARIABLES.search(os.fsdecode(key)):
            probe.record("read of environment variable", os.fsdecode(key))
        return original(mapping, key)

    environ.__getitem__ = read


def _watch_calls(probe: _Probe, owner: ModuleType | type, name: str, effect: str) -> None:
    original = getattr(owner, name)

    def watched(*args: object, **kwargs: object) -> object:
        probe.record(effect, f"{owner.__name__}.{name}")
        return original(*args, **kwargs)

    setattr(owner, name, watched)


def _probe(source: str, report: str, names: Sequence[str]) -> None:
    """Import ``names`` from ``source`` and write what happened to ``report``. Runs in its own interpreter."""
    import _posixsubprocess

    import httpx
    import psycopg
    import sqlalchemy

    sys.path.insert(0, source)
    probe = _Probe()
    # No audit event covers these: multiprocessing starts processes through fork_exec, psycopg connects
    # from C, and building a client or an engine does not touch anything yet.
    _watch_calls(probe, _posixsubprocess, "fork_exec", "process start")
    for owner in (psycopg, psycopg.Connection, psycopg.AsyncConnection):
        _watch_calls(probe, owner, "connect", "database connection")
    for owner in (httpx.Client, httpx.AsyncClient):
        _watch_calls(probe, owner, "__init__", "client created")
    # create_engine, engine_from_config and create_async_engine all build an Engine through Engine.__init__.
    # A patch on sqlalchemy misses sqlalchemy.engine.create_engine, which is the same function.
    _watch_calls(probe, sqlalchemy.engine.Engine, "__init__", "client created")
    _watch_variables(probe)
    sys.addaudithook(probe.audit)
    sys.meta_path.insert(0, probe)
    probe.armed = True
    try:
        for name in names:
            importlib.import_module(name)
    finally:
        probe.armed = False
        origin = getattr(sys.modules.get("conformdag"), "__file__", None)
        imported = [name for name in names if name in sys.modules]
        found = {"effects": probe.effects, "imported": imported, "origin": origin}
        Path(report).write_text(json.dumps(found), encoding="utf-8")
    os._exit(0)  # a thread that a module started must not keep this interpreter alive


def _module_names(source: Path) -> list[str]:
    names: list[str] = []
    for path in (source / "conformdag").rglob("*.py"):
        parts = path.relative_to(source).with_suffix("").parts
        name = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
        if not any(name == excluded or name.startswith(f"{excluded}.") for excluded in _EXCLUDED):
            names.append(name)
    return sorted(names)


def _fresh_interpreter(*arguments: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    # pytest-cov would trace the child, which triples the time and adds no coverage.
    environment = {
        name: value for name, value in os.environ.items() if not name.startswith(("COV_CORE_", "COVERAGE_PROCESS_"))
    }
    # A module that copies the whole environment reads these two.
    environment |= {"CONFORMDAG_PLATFORM_DSN": "sentinel", "OPENAI_API_KEY": "sentinel"}
    command = [sys.executable, "-I", "-B", *arguments]
    return subprocess.run(command, cwd=cwd, env=environment, capture_output=True, text=True, check=False, timeout=60)


def _run_probe(source: Path, names: list[str], cwd: Path) -> tuple[dict[str, object], subprocess.CompletedProcess[str]]:
    report = cwd / "report.json"
    result = _fresh_interpreter(__file__, str(source), str(report), *names, cwd=cwd)
    assert report.exists(), result.stderr
    return cast("dict[str, object]", json.loads(report.read_text(encoding="utf-8"))), result


_PLANTED = {
    "__init__.py": "",
    "outer.py": """
import logging
import os
import sys

with open(__file__) as source:  # reading is not an effect
    source.read()
os.getenv("CONFORMDAG_PLATFORM_DSN")
sys.path.append("added-by-outer")
import conformdag.inner
logging.basicConfig()
""",
    "inner.py": """
import multiprocessing.util
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading

import httpx
import psycopg
import sqlalchemy
from sqlalchemy.ext.asyncio import create_async_engine

with open("written.txt", "w") as target:
    target.write("x")
os.mkdir("made")
subprocess.run([sys.executable, "-c", ""], check=True)
os.waitpid(multiprocessing.util.spawnv_passfds(sys.executable.encode(), [sys.executable, "-c", ""], []), 0)
threading.Thread().start()
socket.socket().close()
sqlite3.connect(":memory:").close()
for connect in (psycopg.connect, psycopg.Connection.connect):
    try:
        connect("not_an_option=1")  # rejected before anything is sent
    except psycopg.ProgrammingError:
        pass
psycopg.AsyncConnection.connect("not_an_option=1").close()  # a coroutine that never runs
httpx.Client().close()
httpx.AsyncClient()
sqlalchemy.create_engine("sqlite://")
sqlalchemy.engine.create_engine("sqlite://")
create_async_engine("postgresql+psycopg_async://localhost/conformdag")  # nothing is connected
os.environ["ADDED_BY_INNER"] = "fixture-secret-value"
os.environ.get("CONFORMDAG_MODEL_API_KEY")
os.chdir(".")
signal.signal(signal.SIGTERM, lambda *_: None)
sys.path.append("added-by-inner")
""",
}


def test_the_probe_reports_each_effect_under_the_module_that_caused_it(tmp_path: Path) -> None:
    package = tmp_path / "src" / "conformdag"
    package.mkdir(parents=True)
    for file, code in _PLANTED.items():
        (package / file).write_text(code, encoding="utf-8")

    report, result = _run_probe(tmp_path / "src", ["conformdag.outer"], tmp_path)

    assert result.returncode == 0, result.stderr
    effects = cast("list[list[str]]", report["effects"])
    assert not any("fixture-secret-value" in detail for _, _, detail in effects)
    assert {(module.removeprefix("conformdag."), effect) for module, effect, _ in effects} == {
        ("outer", "read of environment variable"),
        ("outer", "sys.path changed"),
        ("outer", "root logger changed"),
        ("inner", "open for writing"),
        ("inner", "os.mkdir"),
        ("inner", "subprocess.Popen"),
        ("inner", "process start"),
        ("inner", "_thread.start_new_thread"),
        ("inner", "socket.__new__"),
        ("inner", "sqlite3.connect"),
        ("inner", "sqlite3.connect/handle"),
        ("inner", "database connection"),
        ("inner", "client created"),
        ("inner", "os.putenv"),
        ("inner", "read of environment variable"),
        ("inner", "os.chdir"),
        ("inner", "signal handlers changed"),
        ("inner", "sys.path changed"),
    }
    # Each watch leaves at least one entry, so that dropping a watch fails here.
    calls = ("process start", "database connection", "client created")
    assert {detail for _, effect, detail in effects if effect in calls} == {
        "_posixsubprocess.fork_exec",
        "psycopg.connect",
        "Connection.connect",
        "AsyncConnection.connect",
        "Client.__init__",
        "AsyncClient.__init__",
        "Engine.__init__",
    }
    # The set above cannot show that all three engine paths were reported, because they share one detail.
    engines = [module for module, _, detail in effects if detail == "Engine.__init__"]
    assert engines == ["conformdag.inner"] * 3


def test_importing_any_module_has_no_side_effects(tmp_path: Path) -> None:
    names = _module_names(_SRC)

    report, result = _run_probe(_SRC, names, tmp_path)

    effects = cast("list[list[str]]", report["effects"])
    listed = [f"  {module}: {effect} {detail}" for module, effect, detail in effects]
    assert not effects, "\n".join(["importing has side effects:", *listed])
    assert result.returncode == 0, result.stderr
    assert report["origin"] == str(_SRC / "conformdag" / "__init__.py")
    assert report["imported"] == names


_FRAMEWORKS = (
    "alembic",
    "coverage",
    "fastapi",
    "httpx",
    "pip",
    "pip_audit",
    "psycopg",
    "pytest",
    "pytest_cov",
    "pytest_mock",
    "ruff",
    "sqlalchemy",
    "starlette",
    "typer",
    "uvicorn",
)
_LIGHT = (
    "conformdag",
    "conformdag.security",
    "conformdag.models",
    "conformdag.analysis",
    "conformdag.checks",
    "conformdag.policy",
    "conformdag.reporting",
    "conformdag.gates",
    "conformdag.baselines",
    "conformdag.runtime",
)
# These reach the semantic provider, which imports httpx.
_OVER_THE_PROVIDER = ("conformdag.semantic", "conformdag.scan", "conformdag.fixing", "conformdag.application")
_PRINT_LOADED = """
import importlib, json, sys
source, frameworks, *packages = sys.argv[1:]
sys.path.insert(0, source)
loaded = {}
for package in packages:
    importlib.import_module(package)
    loaded[package] = sorted(set(frameworks.split()) & sys.modules.keys())
print(json.dumps(loaded))
"""


def _assert_loaded_after_each(packages: Sequence[str], frameworks: list[str], cwd: Path) -> None:
    """Import ``packages`` in order in one fresh interpreter and check what is loaded after each.

    A loaded module stays loaded, so nothing any of them pulls in is missed, and the first package
    that shows a framework is the one that pulls it in.
    """
    arguments = ("-c", _PRINT_LOADED, str(_SRC), " ".join(_FRAMEWORKS), *packages)
    result = _fresh_interpreter(*arguments, cwd=cwd)
    assert result.returncode == 0, result.stderr
    loaded = cast("dict[str, list[str]]", json.loads(result.stdout.splitlines()[-1]))
    in_order = [f"  {package}: {', '.join(found) or 'none'}" for package, found in loaded.items()]
    message = "\n".join(["frameworks loaded after each import:", *in_order])
    assert loaded == dict.fromkeys(packages, frameworks), message


def test_core_packages_load_no_framework(tmp_path: Path) -> None:
    _assert_loaded_after_each(_LIGHT, [], tmp_path)


def test_packages_over_the_semantic_provider_load_httpx_and_no_other_framework(tmp_path: Path) -> None:
    _assert_loaded_after_each(_OVER_THE_PROVIDER, ["httpx"], tmp_path)


if __name__ == "__main__":
    _probe(sys.argv[1], sys.argv[2], sys.argv[3:])
