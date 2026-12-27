"""Verify dependency inventory coverage against repository source of truth."""

from __future__ import annotations

import json
import re
import sys
import tomllib
from pathlib import Path
from typing import cast

from conformdag.models import AirflowProfile
from conformdag.runtime import runtime_profile

_PACKAGE_NAME = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")
_CONSTRAINT = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^]]+\])?==(.+)$")
_DOCKER_PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^]]+\])?==([^\s\\]+)$")
_ACTION_COMMIT = re.compile(r"^[0-9a-f]{40}$", re.IGNORECASE)
_ACTION_VERSION = re.compile(r"^(?:v\d+(?:\.\d+)*(?:[-+][A-Za-z0-9.-]+)?|release/v\d+(?:\.\d+)*)$")
_LOCK_COUNT = {
    "uv.lock": re.compile(r"`uv\.lock` currently records \*\*(\d+)\*\* resolved Python package records"),
    "frontend/package-lock.json": re.compile(
        r"`frontend/package-lock\.json` currently records \*\*(\d+)\*\* resolved npm package records"
    ),
}


def normalize_package_name(name: str) -> str:
    """Normalize a Python or npm package name for comparison."""
    return re.sub(r"[-_.]+", "-", name.split("[", maxsplit=1)[0]).lower()


def _requirement_name(specification: str) -> str:
    match = _PACKAGE_NAME.match(specification)
    if match is None:
        raise ValueError(f"cannot parse package specification {specification!r}")
    return normalize_package_name(match.group(1))


def _toml(path: Path) -> dict[str, object]:
    return cast(dict[str, object], tomllib.loads(path.read_text(encoding="utf-8")))


def _mapping(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"cannot parse {label}")
    return cast(dict[str, object], value)


def _section(text: str, heading: str) -> str:
    remainder = text.split(f"## {heading}", maxsplit=1)[1]
    next_heading = re.search(r"(?m)^## ", remainder)
    return remainder[: next_heading.start()] if next_heading else remainder


def _table_records(text: str, heading: str) -> dict[str, dict[str, str]]:
    records: dict[str, dict[str, str]] = {}
    header: list[str] | None = None
    for line in _section(text, heading).splitlines():
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if header is None:
            header = cells
            continue
        if not cells[0].startswith("`") or not cells[0].endswith("`"):
            continue
        name = normalize_package_name(cells[0][1:-1])
        records[name] = {
            column: value[1:-1] if value.startswith("`") and value.endswith("`") else value
            for column, value in zip(header, cells, strict=False)
        }
    return records


def _python_declarations(root: Path) -> dict[str, tuple[str, str, str]]:
    payload = _toml(root / "pyproject.toml")
    build = _mapping(payload.get("build-system"), "pyproject.toml [build-system]")
    project = _mapping(payload.get("project"), "pyproject.toml [project]")
    optional = _mapping(project.get("optional-dependencies"), "pyproject.toml optional dependencies")
    groups = _mapping(payload.get("dependency-groups"), "pyproject.toml dependency groups")
    declarations: dict[str, tuple[str, str, str]] = {}

    def add(specification: str, surface: str, classification: str) -> None:
        declarations[_requirement_name(specification)] = (surface, classification, specification)

    for specification in cast(list[str], build.get("requires", [])):
        add(specification, "build-system.requires", "development")
    for specification in cast(list[str], project.get("dependencies", [])):
        add(specification, "project.dependencies", "runtime")
    for specification in cast(list[str], optional.get("platform", [])):
        add(specification, "project.optional-dependencies.platform", "runtime")
    for specification in cast(list[str], groups.get("dev", [])):
        add(specification, "dependency-groups.dev", "development")
    return declarations


def _frontend_declarations(root: Path, filename: str) -> dict[str, tuple[str, str, str]]:
    payload = cast(dict[str, object], json.loads((root / filename).read_text(encoding="utf-8")))
    if filename.endswith("package-lock.json"):
        packages = _mapping(payload.get("packages"), f"{filename} packages")
        payload = _mapping(packages.get(""), f"{filename} root package")
    declarations: dict[str, tuple[str, str, str]] = {}
    for scope, surface, classification in (
        ("dependencies", "frontend/package.json dependencies", "runtime"),
        ("devDependencies", "frontend/package.json devDependencies", "development"),
    ):
        for name, specification in _mapping(payload.get(scope, {}), f"{filename} {scope}").items():
            if not isinstance(specification, str):
                raise ValueError(f"cannot parse {filename} {scope}")
            declarations[normalize_package_name(name)] = (surface, classification, specification)
    return declarations


def _lock_packages(root: Path) -> tuple[set[str], int, object]:
    packages = cast(list[object], _toml(root / "uv.lock").get("package", []))
    records = [cast(dict[str, object], item) for item in packages if isinstance(item, dict)]
    names = {normalize_package_name(name) for record in records if isinstance((name := record.get("name")), str)}
    project = next((record for record in records if record.get("name") == "conformdag"), {})
    return names, len(records), project.get("version")


def _npm_packages(root: Path) -> tuple[set[str], int]:
    payload = cast(dict[str, object], json.loads((root / "frontend/package-lock.json").read_text(encoding="utf-8")))
    packages = _mapping(payload.get("packages"), "frontend/package-lock.json packages")
    names = {
        normalize_package_name(path.removeprefix("node_modules/"))
        for path in packages
        if path.startswith("node_modules/") and "/node_modules/" not in path
    }
    return names, len(packages) - 1


def _mise_tools(root: Path) -> set[str]:
    return {normalize_package_name(name) for name in _mapping(_toml(root / "mise.toml").get("tools"), "mise tools")}


def _github_actions(root: Path) -> set[str]:
    directory = root / ".github/workflows"
    sources = [*directory.glob("*.yml"), *directory.glob("*.yaml"), root / "action.yml"]
    actions: set[str] = set()
    for source in sources:
        for line in source.read_text(encoding="utf-8").splitlines():
            match = re.match(r"^\s*-?\s*uses:\s*([^\s#]+)", line)
            if match is None or match.group(1).startswith("./"):
                continue
            actions.add(normalize_package_name(match.group(1).split("@", maxsplit=1)[0]))
    return actions


def _github_action_ref_issues(root: Path) -> list[str]:
    directory = root / ".github/workflows"
    sources = [*directory.glob("*.yml"), *directory.glob("*.yaml"), root / "action.yml"]
    references: dict[tuple[str, str], set[str]] = {}
    issues: list[str] = []
    for source in sources:
        for line in source.read_text(encoding="utf-8").splitlines():
            match = re.match(r"^\s*-?\s*uses:\s*([^\s#]+)(?:\s+#\s*(\S.*))?$", line)
            if match is None:
                continue
            action_ref, version = match.groups()
            if action_ref.startswith("./"):
                continue
            action, separator, reference = action_ref.partition("@")
            if not separator or _ACTION_COMMIT.fullmatch(reference) is None:
                issues.append(f"GitHub Actions commit pin missing: {action}")
                continue
            if version is None or _ACTION_VERSION.fullmatch(version.strip()) is None:
                issues.append(f"GitHub Actions version comment missing: {action}")
                continue
            references.setdefault((action, version.strip()), set()).add(reference.lower())

    for (action, version), commits in sorted(references.items()):
        if len(commits) > 1:
            issues.append(f"GitHub Actions ref drift: {action} {version}")
    return issues


def _runtime_constraints(root: Path) -> dict[str, str]:
    constraints: dict[str, str] = {}
    path = root / "runtime/airflow-3.3.0/constraints.txt"
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "--")):
            continue
        match = _CONSTRAINT.match(line)
        if match is None:
            raise ValueError(f"cannot parse runtime constraint {line!r}")
        constraints[normalize_package_name(match.group(1))] = f"=={match.group(2)}"
    return constraints


def _dockerfile_runtime_packages(root: Path) -> dict[str, str]:
    packages: dict[str, str] = {}
    in_upgrade_block = False
    path = root / "runtime/airflow-3.3.0/Dockerfile"
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if "python -m pip install --no-cache-dir --upgrade" in line:
            in_upgrade_block = True
            continue
        if not in_upgrade_block:
            continue
        if line.startswith("&&"):
            break
        match = _DOCKER_PIN.fullmatch(line.removesuffix("\\").strip())
        if match is None:
            raise ValueError(f"cannot parse runtime Dockerfile package {line!r}")
        packages[normalize_package_name(match.group(1))] = f"=={match.group(2)}"
    return packages


def _missing(expected: set[str], actual: set[str], label: str) -> list[str]:
    return [f"{label} missing: {name}" for name in sorted(expected - actual)]


def _compare_inventory(
    records: dict[str, dict[str, str]],
    declarations: dict[str, tuple[str, ...]],
    label: str,
    fields: tuple[tuple[str, int, str], ...] = (),
) -> list[str]:
    expected, actual = set(declarations), set(records)
    issues = _missing(expected, actual, f"{label} inventory")
    issues.extend(_missing(actual, expected, f"{label} source"))
    for name in sorted(expected & actual):
        for column, index, check in fields:
            if records[name].get(column) != declarations[name][index]:
                issues.append(f"{label} {check} drift: {name}")
    return issues


def check_dependency_inventory(root: Path) -> list[str]:
    """Return inventory drift issues for a repository root."""
    inventory = (root / "docs/dependency-inventory.md").read_text(encoding="utf-8")
    issues: list[str] = []
    package_fields = (
        ("Install surface", 0, "install surface"),
        ("Classification", 1, "classification"),
        ("Declared specification", 2, "specification"),
    )
    python = _python_declarations(root)
    issues.extend(
        _compare_inventory(_table_records(inventory, "Python package declarations"), python, "Python", package_fields)
    )
    frontend = _frontend_declarations(root, "frontend/package.json")
    issues.extend(
        _compare_inventory(
            _table_records(inventory, "Frontend package declarations"), frontend, "Frontend", package_fields
        )
    )

    uv_names, uv_count, uv_version = _lock_packages(root)
    issues.extend(
        _missing(
            set(python) - {name for name, row in python.items() if row[0] == "build-system.requires"},
            uv_names,
            "uv.lock",
        )
    )
    project = _mapping(_toml(root / "pyproject.toml").get("project"), "pyproject.toml project")
    if project.get("version") != uv_version:
        issues.append("uv.lock project version drift")

    frontend_lock = _frontend_declarations(root, "frontend/package-lock.json")
    for name in sorted(set(frontend) | set(frontend_lock)):
        if frontend.get(name) != frontend_lock.get(name):
            issues.append(f"package-lock.json root declaration drift: {name}")
    npm_names, npm_count = _npm_packages(root)
    issues.extend(_missing(set(frontend), npm_names, "package-lock.json"))

    tools = dict.fromkeys(_mise_tools(root), ())
    issues.extend(_compare_inventory(_table_records(inventory, "Mise toolchain"), tools, "Mise"))
    actions = dict.fromkeys(_github_actions(root), ())
    issues.extend(_compare_inventory(_table_records(inventory, "GitHub Actions"), actions, "GitHub Actions"))
    issues.extend(_github_action_ref_issues(root))

    constraints = _runtime_constraints(root)
    runtime = {name: (value,) for name, value in constraints.items()}
    issues.extend(
        _compare_inventory(
            _table_records(inventory, "Runtime profile constraints"),
            runtime,
            "Runtime",
            (("Constraint", 0, "constraint"),),
        )
    )
    for name, version in _dockerfile_runtime_packages(root).items():
        if constraints.get(name) != version:
            issues.append(f"Dockerfile runtime package drift: {name}")
    profile = runtime_profile(AirflowProfile.AIRFLOW_3_3_0)
    profile_versions = {"apache-airflow": profile.airflow_profile.value, **profile.provider_versions}
    for name, version in profile_versions.items():
        if constraints.get(normalize_package_name(name)) != f"=={version}":
            issues.append(f"runtime profile version drift: {name}")

    lock_counts = {"uv.lock": uv_count, "frontend/package-lock.json": npm_count}
    for source, pattern in _LOCK_COUNT.items():
        match = pattern.search(inventory)
        if match is None or int(match.group(1)) != lock_counts[source]:
            issues.append(f"{source} inventory count drift")
    return issues


def main() -> int:
    """Run the repository dependency inventory check."""
    issues = check_dependency_inventory(Path(__file__).resolve().parents[1])
    if issues:
        print("\n".join(issues), file=sys.stderr)
        return 1
    print("dependency inventory check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
