"""Fail when code under ``src/conformdag`` imports across a forbidden layer.

Usage: python scripts/verify_architecture.py [root]

Exit 0 when clean, 1 on violations, 2 on bad input. Files are parsed, never executed. Calls to
``import_module`` and ``__import__`` are followed only when the module name is an absolute literal.

The layers come from docs/consolidation/architecture-rules.md and ADR 0004.
"""

from __future__ import annotations

import argparse
import ast
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

PACKAGE: Final = "conformdag"
FRAMEWORKS: Final = frozenset({"alembic", "docker", "fastapi", "httpx", "sqlalchemy", "starlette", "typer", "uvicorn"})

# The layer of each top-level module or package. `platform` is classified one level deeper.
LAYERS: Final[dict[str, str]] = {
    "__init__": "package",
    "agent": "agent",
    "analysis": "analysis",
    "application": "application",
    "baselines": "gates",
    "benchmark": "tooling",
    "benchmark_semantic": "tooling",
    "bundled": "policy",
    "checks": "checks",
    "cli": "cli",
    "compat": "compat",
    "config": "config",
    "evaluator": "checks",
    "fixing": "application",
    "gates": "gates",
    "models": "models",
    "packpull": "policy",
    "platform": "platform",
    "platform.aggregates": "platform.services",
    "platform.app": "platform.app",
    "platform.contracts": "platform.contracts",
    "platform.db": "platform.persistence",
    "platform.demo": "platform.demo",
    "platform.domain": "platform.domain",
    "platform.hosts": "platform.hosts",
    "platform.logging": "platform.logging",
    "platform.migrations": "platform.persistence",
    "platform.packs": "platform.services",
    "platform.persistence": "platform.persistence",
    "platform.routes": "platform.routes",
    "platform.runner": "platform.runner",
    "platform.services": "platform.services",
    "platform.worker": "platform.worker",
    "platform.workspace": "platform.services",
    "policy": "policy",
    "reference": "cli",
    "reporting": "reporting",
    "roundtrip": "tooling",
    "ruff_adapter": "checks",
    "runtime": "runtime",
    "scan": "scan",
    "security": "security",
    "semantic": "semantic",
    "semantic_evaluator": "semantic",
}


def _forbid(*layers: str, allow: Sequence[str] = ()) -> frozenset[str]:
    """Build one rule row: these layers, plus every framework that is not in ``allow``."""
    return frozenset(layers) | (FRAMEWORKS - frozenset(allow))


_EVERY_LAYER: Final = frozenset(LAYERS.values()) - {"package"}
_TRANSPORTS: Final = ("agent", "cli", "platform")
# Dependencies point inward, so the core imports neither the application nor anything above it.
_OUTWARD: Final = (*_TRANSPORTS, "application", "tooling")
_ABOVE_CONFIG_AND_GATES: Final = ("analysis", "checks", "policy", "reporting", "runtime", "scan", "semantic")

# Inside the platform: what no platform module imports, and the groups its rows are built from.
_NOT_FROM_PLATFORM: Final = ("agent", "cli", "tooling")
_EVALUATION: Final = ("analysis", "checks", "runtime", "scan", "semantic")
_HTTP: Final = ("platform.app", "platform.contracts", "platform.routes")
_ENTRY_POINTS: Final = ("platform.demo", "platform.runner", "platform.worker")

# Layer -> forbidden targets. A target is a layer or a framework. "platform" covers its sub-layers.
RULES: Final[dict[str, frozenset[str]]] = {
    # Runs on every import of the package.
    "package": _forbid(*_EVERY_LAYER),
    # Foundations.
    "models": _forbid(*_EVERY_LAYER - {"models"}),
    "security": _forbid(*_EVERY_LAYER - {"models", "security"}),
    "compat": _forbid(*_EVERY_LAYER - {"models", "compat"}),
    "config": _forbid(*_OUTWARD, *_ABOVE_CONFIG_AND_GATES),
    "gates": _forbid(*_OUTWARD, *_ABOVE_CONFIG_AND_GATES),
    # Core. Beyond _OUTWARD, a row lists what the layer must not own or what would close a cycle.
    "analysis": _forbid(*_OUTWARD, "checks", "policy", "reporting", "runtime", "scan", "semantic"),
    "checks": _forbid(*_OUTWARD, "policy", "runtime", "scan", "semantic"),
    "policy": _forbid(*_OUTWARD, "runtime", "scan", "semantic"),
    "reporting": _forbid(*_OUTWARD, "runtime", "scan", "semantic"),
    "runtime": _forbid(*_OUTWARD, "scan", "semantic", allow=("docker",)),
    "semantic": _forbid(*_OUTWARD, "runtime", "scan", allow=("httpx",)),
    "scan": _forbid(*_OUTWARD),
    # Application and the adapters around it.
    "application": _forbid(*_TRANSPORTS, "tooling"),
    "tooling": _forbid(*_TRANSPORTS),
    "agent": _forbid("cli", "platform", "tooling", allow=("httpx",)),
    "cli": _forbid(allow=("sqlalchemy", "typer", "uvicorn")),
    # Platform.
    "platform": _forbid(*_EVERY_LAYER),
    "platform.domain": _forbid(*_EVERY_LAYER - {"models", "platform.domain"}),
    "platform.hosts": _forbid(*_EVERY_LAYER - {"platform.hosts"}, allow=("starlette",)),
    "platform.logging": _forbid(*_EVERY_LAYER - {"models", "security", "platform.logging"}),
    "platform.persistence": _forbid(
        *_NOT_FROM_PLATFORM, *_EVALUATION, *_HTTP, *_ENTRY_POINTS, "platform.services", allow=("alembic", "sqlalchemy")
    ),
    "platform.services": _forbid(*_NOT_FROM_PLATFORM, *_EVALUATION, *_HTTP, *_ENTRY_POINTS, allow=("sqlalchemy",)),
    "platform.contracts": _forbid(
        *_NOT_FROM_PLATFORM,
        *_EVALUATION,
        *_ENTRY_POINTS,
        "platform.app",
        "platform.persistence",
        "platform.routes",
        "platform.services",
    ),
    "platform.routes": _forbid(
        *_NOT_FROM_PLATFORM, *_EVALUATION, *_ENTRY_POINTS, "platform.persistence", allow=("fastapi", "starlette")
    ),
    "platform.app": _forbid(
        *_NOT_FROM_PLATFORM, *_EVALUATION, *_ENTRY_POINTS, allow=("fastapi", "sqlalchemy", "starlette", "uvicorn")
    ),
    # The runner hands the workflow a parse cache, so analysis is open to it. A second scan path is not.
    "platform.runner": _forbid(
        *_NOT_FROM_PLATFORM,
        *_HTTP,
        "checks",
        "scan",
        "semantic",
        "platform.demo",
        "platform.worker",
        allow=("sqlalchemy",),
    ),
    # The worker starts the runner as a process and owns no finding or gate semantics.
    "platform.worker": _forbid(
        *_NOT_FROM_PLATFORM,
        *_EVALUATION,
        *_HTTP,
        "gates",
        "policy",
        "reporting",
        "platform.demo",
        "platform.runner",
        allow=("sqlalchemy",),
    ),
    "platform.demo": _forbid(*_NOT_FROM_PLATFORM, allow=("sqlalchemy",)),
}


@dataclass(frozen=True)
class AllowedImport:
    """One import that breaks a rule on purpose."""

    importer: str
    imported: str
    reason: str


EXCEPTIONS: Final[tuple[AllowedImport, ...]] = (
    AllowedImport(
        "conformdag.compat.cli",
        "conformdag.cli.policy",
        "The historical `explain` alias forwards to its CLI implementation, imported only when called.",
    ),
    AllowedImport(
        "conformdag.platform.routes.overview",
        "conformdag.platform.persistence.models",
        "The route reads the shared `utcnow` clock. It imports no row type and runs no query.",
    ),
)


def _layer(module: str) -> str | None:
    """Return the layer of a ``conformdag`` module, or None when no layer claims it."""
    parts = module.split(".")[1:] or ["__init__"]
    return LAYERS.get(".".join(parts[: 2 if parts[0] == "platform" else 1]))


def _literal_import(call: ast.Call) -> str | None:
    """Return ``x`` for ``import_module("x")`` or ``__import__("x")``, also spelled ``name="x"``, else None."""
    match call.func, [*call.args, *(keyword.value for keyword in call.keywords if keyword.arg == "name")]:
        case (
            ast.Name(id="import_module" | "__import__") | ast.Attribute(attr="import_module" | "__import__"),
            [ast.Constant(value=str(name)), *_],
        ):
            return name
        case _:
            return None


def _imports(tree: ast.Module, module: str, path: str, known: frozenset[str]) -> Iterator[tuple[int, str]]:
    """Yield ``(line, imported module)`` for every import in one file, at any depth."""
    package = module.split(".")
    if not path.endswith("/__init__.py"):
        package = package[:-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from ((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level > len(package):
                raise ValueError(f"{path}:{node.lineno}: relative import beyond the top-level package")
            anchor = package[: len(package) - node.level + 1] if node.level else []
            base = ".".join([*anchor, *([node.module] if node.module else [])])
            for alias in node.names:
                submodule = f"{base}.{alias.name}"
                yield node.lineno, submodule if submodule in known else base
        elif isinstance(node, ast.Call) and (target := _literal_import(node)) is not None:
            yield node.lineno, target


def _broken_rule(layer: str, target: str) -> str | None:
    """Return the rule that ``layer`` breaks by importing ``target``, or None."""
    forbidden = RULES[layer]
    top = target.partition(".")[0]
    if top == PACKAGE:
        # A target in no layer is reported at its own file.
        target_layer = _layer(target)
        if target_layer is None:
            return None
        for candidate in (target_layer, target_layer.partition(".")[0]):
            if candidate in forbidden:
                return f"{layer} must not import {candidate}"
    elif top in FRAMEWORKS and top in forbidden:
        importers = ", ".join(sorted(name for name, row in RULES.items() if top not in row))
        return f"only {importers} may import {top}"
    return None


def check(root: Path, exceptions: Sequence[AllowedImport] = EXCEPTIONS) -> list[str]:
    """Return one line per violation under ``root``, ordered by path and line.

    Raises OSError or ValueError when the tree cannot be read and parsed.
    """
    source = root / "src"
    if not (source / PACKAGE / "__init__.py").is_file():
        raise ValueError(f"no package at {(source / PACKAGE).as_posix()}")
    files: dict[str, Path] = {}
    for path in (source / PACKAGE).rglob("*.py"):
        parts = path.relative_to(source).with_suffix("").parts
        files[".".join(parts[:-1] if parts[-1] == "__init__" else parts)] = path
    # Every module and every package above one, because `platform/migrations` has no `__init__.py`.
    known = frozenset(
        ".".join(parts[:size]) for parts in (name.split(".") for name in files) for size in range(1, len(parts) + 1)
    )
    allowed = {(entry.importer, entry.imported) for entry in exceptions}
    used: set[tuple[str, str]] = set()
    found: set[tuple[str, int, str]] = set()

    for module, path in files.items():
        shown = path.relative_to(root).as_posix()
        try:
            tree = ast.parse(path.read_bytes())
        except SyntaxError as exc:
            raise ValueError(f"{shown}:{exc.lineno}: {exc.msg}") from exc
        imports = list(_imports(tree, module, shown, known))
        layer = _layer(module)
        if layer is None:
            rule = f"every module under src/{PACKAGE} belongs to a layer"
            found.add((shown, 1, f"{module} is in no layer (rule: {rule})"))
            continue
        for line, target in imports:
            broken = _broken_rule(layer, target)
            if broken is None:
                continue
            if (module, target) in allowed:
                used.add((module, target))
            else:
                found.add((shown, line, f"{layer} imports {target} (rule: {broken})"))

    lines = [f"{shown}:{line}: {message}" for shown, line, message in sorted(found)]
    lines.extend(
        f"stale exception: {importer} -> {imported} suppresses no violation; remove it"
        for importer, imported in sorted(allowed - used)
    )
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    """Run the check and return the process exit code."""
    parser = argparse.ArgumentParser(description="Check import layering under src/conformdag.")
    parser.add_argument("root", nargs="?", default=".", type=Path, help="repository root (default: current directory)")
    root: Path = parser.parse_args(argv).root
    try:
        violations = check(root)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if violations:
        print(*violations, sep="\n", file=sys.stderr)
        return 1
    print("architecture check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
