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
_LOCK_COUNT = {
    "uv.lock": re.compile(r"`uv\.lock` currently records \*\*(\d+)\*\* resolved Python package records"),
    "frontend/package-lock.json": re.compile(
        r"`frontend/package-lock\.json` currently records \*\*(\d+)\*\* resolved npm package records"
    ),
}


def normalize_package_name(name: str) -> str:
    """Normalize a Python or npm package name for comparison."""
    base = name.split("[", maxsplit=1)[0]
    return re.sub(r"[-_.]+", "-", base).lower()


def _requirement_name(specification: str) -> str:
    match = _PACKAGE_NAME.match(specification)
    if match is None:
        raise ValueError(f"cannot parse package specification {specification!r}")
    return normalize_package_name(match.group(1))


def _section(text: str, heading: str) -> str:
    marker = f"## {heading}"
    start = text.index(marker) + len(marker)
    remainder = text[start:]
    next_heading = re.search(r"\n## ", remainder)
    return remainder[: next_heading.start()] if next_heading else remainder


def _table_records(text: str, heading: str) -> dict[str, tuple[str, ...]]:
    records: dict[str, tuple[str, ...]] = {}
    for line in _section(text, heading).splitlines():
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 2 or not cells[0].startswith("`") or not cells[0].endswith("`"):
            continue
        name = cells[0][1:-1]
        values = tuple(cell[1:-1] if cell.startswith("`") and cell.endswith("`") else cell for cell in cells[1:])
        records[normalize_package_name(name)] = values
    return records


def _requirement_parts(specification: str) -> tuple[str, tuple[str, ...], str]:
    match = _PACKAGE_NAME.match(specification)
    if match is None:
        raise ValueError(f"cannot parse package specification {specification!r}")
    remainder = specification[match.end() :]
    extras: tuple[str, ...] = ()
    if remainder.startswith("["):
        closing = remainder.find("]")
        if closing < 0:
            raise ValueError(f"cannot parse package extras in {specification!r}")
        extras = tuple(sorted(extra.strip() for extra in remainder[1:closing].split(",")))
        remainder = remainder[closing + 1 :]
    return normalize_package_name(match.group(1)), extras, remainder


def _toml_payload(path: Path) -> dict[str, object]:
    return cast(dict[str, object], tomllib.loads(path.read_text(encoding="utf-8")))


def _mapping(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"cannot parse {label}")
    return cast(dict[str, object], value)


def _string_list(value: object, label: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"cannot parse {label}")
    entries = cast(list[object], value)
    if not all(isinstance(entry, str) for entry in entries):
        raise ValueError(f"cannot parse {label}")
    return cast(list[str], entries)


def _string_mapping(value: object, label: str) -> dict[str, str]:
    entries = _mapping(value, label)
    if not all(isinstance(specification, str) for specification in entries.values()):
        raise ValueError(f"cannot parse {label}")
    return cast(dict[str, str], entries)


def _dict_records(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        return []
    entries = cast(list[object], value)
    return [cast(dict[str, object], entry) for entry in entries if isinstance(entry, dict)]


def _string_tuple(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    entries = cast(list[object], value)
    return tuple(sorted(entry for entry in entries if isinstance(entry, str)))


def _python_declarations(root: Path) -> dict[str, tuple[str, str, str]]:
    payload = _toml_payload(root / "pyproject.toml")
    build_system = _mapping(payload.get("build-system"), "pyproject.toml [build-system]")
    project = _mapping(payload.get("project"), "pyproject.toml [project]")
    optional = _mapping(project.get("optional-dependencies"), "pyproject.toml [project.optional-dependencies]")
    groups = _mapping(payload.get("dependency-groups"), "pyproject.toml [dependency-groups]")
    declarations: dict[str, tuple[str, str, str]] = {}
    for specification in _string_list(build_system.get("requires"), "pyproject.toml build requirements"):
        declarations[_requirement_name(specification)] = (specification, "build-system.requires", "development")
    for specification in _string_list(project.get("dependencies"), "pyproject.toml project dependencies"):
        declarations[_requirement_name(specification)] = (specification, "project.dependencies", "runtime")
    for specification in _string_list(optional.get("platform"), "pyproject.toml platform dependencies"):
        declarations[_requirement_name(specification)] = (
            specification,
            "project.optional-dependencies.platform",
            "runtime",
        )
    for specification in _string_list(groups.get("dev"), "pyproject.toml development dependencies"):
        declarations[_requirement_name(specification)] = (specification, "dependency-groups.dev", "development")
    return declarations


def _uv_project(root: Path) -> dict[str, object]:
    payload = _toml_payload(root / "uv.lock")
    for package in _dict_records(payload.get("package")):
        if package.get("name") == "conformdag":
            return package
    raise ValueError("uv.lock has no project package record")


def _entry_names(value: object) -> set[str]:
    return {
        normalize_package_name(name) for entry in _dict_records(value) if isinstance((name := entry.get("name")), str)
    }


def _uv_project_groups(project: dict[str, object]) -> dict[str, set[str]]:
    raw_optional = project.get("optional-dependencies", {})
    optional = cast(dict[str, object], raw_optional) if isinstance(raw_optional, dict) else {}
    raw_dev = project.get("dev-dependencies", {})
    dev = cast(dict[str, object], raw_dev) if isinstance(raw_dev, dict) else {}
    return {
        "project.dependencies": _entry_names(project.get("dependencies")),
        "project.optional-dependencies.platform": _entry_names(optional.get("platform")),
        "dependency-groups.dev": _entry_names(dev.get("dev")),
    }


def _uv_project_requirements(project: dict[str, object]) -> dict[str, tuple[str, tuple[str, ...], str]]:
    metadata_value = project.get("metadata", {})
    metadata = cast(dict[str, object], metadata_value) if isinstance(metadata_value, dict) else {}
    requirements: dict[str, tuple[str, tuple[str, ...], str]] = {}
    for requirement in _dict_records(metadata.get("requires-dist")):
        name_value = requirement.get("name")
        if not isinstance(name_value, str):
            continue
        marker = requirement.get("marker")
        surface = (
            "project.optional-dependencies.platform" if marker == "extra == 'platform'" else "project.dependencies"
        )
        name = normalize_package_name(name_value)
        specifier_value = requirement.get("specifier", "")
        specifier = specifier_value if isinstance(specifier_value, str) else ""
        requirements[name] = (specifier, _string_tuple(requirement.get("extras")), surface)
    raw_requires_dev = metadata.get("requires-dev", {})
    requires_dev = cast(dict[str, object], raw_requires_dev) if isinstance(raw_requires_dev, dict) else {}
    for requirement in _dict_records(requires_dev.get("dev")):
        name_value = requirement.get("name")
        if not isinstance(name_value, str):
            continue
        name = normalize_package_name(name_value)
        specifier_value = requirement.get("specifier", "")
        specifier = specifier_value if isinstance(specifier_value, str) else ""
        requirements[name] = (specifier, _string_tuple(requirement.get("extras")), "dependency-groups.dev")
    return requirements


def _uv_packages(root: Path) -> set[str]:
    payload = _toml_payload(root / "uv.lock")
    return {
        normalize_package_name(name)
        for package in _dict_records(payload.get("package"))
        if isinstance((name := package.get("name")), str)
    }


def _frontend_manifest_declarations(root: Path) -> dict[str, tuple[str, str, str]]:
    payload = cast(
        dict[str, object],
        json.loads((root / "frontend/package.json").read_text(encoding="utf-8")),
    )
    specifications: dict[str, tuple[str, str, str]] = {}
    for scope, surface, classification in (
        ("dependencies", "frontend/package.json dependencies", "runtime"),
        ("devDependencies", "frontend/package.json devDependencies", "development"),
    ):
        for name, specification in _string_mapping(payload.get(scope), f"frontend/package.json {scope}").items():
            specifications[normalize_package_name(name)] = (specification, surface, classification)
    return specifications


def _frontend_lock_declarations(root: Path) -> dict[str, tuple[str, str, str]]:
    payload = cast(
        dict[str, object],
        json.loads((root / "frontend/package-lock.json").read_text(encoding="utf-8")),
    )
    packages = _mapping(payload.get("packages"), "frontend/package-lock.json packages")
    root_package = _mapping(packages.get(""), "frontend/package-lock.json root package")
    specifications: dict[str, tuple[str, str, str]] = {}
    for scope, surface, classification in (
        ("dependencies", "frontend/package.json dependencies", "runtime"),
        ("devDependencies", "frontend/package.json devDependencies", "development"),
    ):
        for name, specification in _string_mapping(
            root_package.get(scope, {}),
            f"frontend/package-lock.json root {scope}",
        ).items():
            specifications[normalize_package_name(name)] = (specification, surface, classification)
    return specifications


def _npm_packages(root: Path) -> set[str]:
    payload = cast(
        dict[str, object],
        json.loads((root / "frontend/package-lock.json").read_text(encoding="utf-8")),
    )
    packages = _mapping(payload.get("packages"), "frontend/package-lock.json packages")
    return {
        normalize_package_name(path.removeprefix("node_modules/"))
        for path in packages
        if path.startswith("node_modules/") and "/node_modules/" not in path
    }


def _mise_tools(root: Path) -> dict[str, str]:
    payload = _toml_payload(root / "mise.toml")
    tools = _mapping(payload.get("tools"), "mise.toml [tools]")
    versions: dict[str, str] = {}
    for name, value in tools.items():
        if isinstance(value, str):
            versions[name] = value
        elif isinstance(value, dict):
            version = _mapping(cast(dict[str, object], value), f"mise.toml tool {name}").get("version")
            if isinstance(version, str):
                versions[name] = version
            else:
                raise ValueError(f"cannot parse mise tool version for {name!r}")
        else:
            raise ValueError(f"cannot parse mise tool version for {name!r}")
    return versions


def _github_actions(root: Path) -> dict[str, tuple[set[str], str]]:
    declarations: dict[str, tuple[set[str], str]] = {}
    workflow_directory = root / ".github/workflows"
    workflows = [*workflow_directory.glob("*.yml"), *workflow_directory.glob("*.yaml")]
    sources = [*sorted(workflows), root / "action.yml"]
    for source in sources:
        for line in source.read_text(encoding="utf-8").splitlines():
            match = re.match(r"^\s*-?\s*uses:\s*([^\s#]+)", line)
            if match is None:
                continue
            action = match.group(1)
            if action.startswith("./"):
                continue
            source_name = source.relative_to(root).as_posix()
            classification = "runtime" if source_name == "action.yml" else "development"
            previous_sources, previous_classification = declarations.get(action, (set(), "development"))
            declarations[action] = (
                previous_sources | {source_name},
                "runtime" if classification == "runtime" or previous_classification == "runtime" else "development",
            )
    return declarations


def _runtime_constraints(root: Path) -> dict[str, str]:
    constraints: dict[str, str] = {}
    for line in (root / "runtime/airflow-3.3.0/constraints.txt").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("--"):
            continue
        match = _CONSTRAINT.match(line)
        if match is None:
            raise ValueError(f"cannot parse runtime constraint {line!r}")
        constraints[normalize_package_name(match.group(1))] = f"=={match.group(2)}"
    return constraints


def _dockerfile_runtime_packages(root: Path) -> dict[str, str]:
    packages: dict[str, str] = {}
    in_upgrade_block = False
    dockerfile = root / "runtime/airflow-3.3.0/Dockerfile"
    for raw_line in dockerfile.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if "python -m pip install --no-cache-dir --upgrade" in line:
            in_upgrade_block = True
            continue
        if not in_upgrade_block:
            continue
        if line.startswith("&&"):
            break
        candidate = line.removesuffix("\\").strip()
        match = _DOCKER_PIN.fullmatch(candidate)
        if match is None:
            raise ValueError(f"cannot parse runtime Dockerfile package {candidate!r}")
        packages[normalize_package_name(match.group(1))] = f"=={match.group(2)}"
    return packages


def _missing(expected: set[str], actual: set[str], label: str) -> list[str]:
    return [f"{label} missing: {name}" for name in sorted(expected - actual)]


def check_dependency_inventory(root: Path) -> list[str]:
    """Return inventory drift issues for a repository root."""
    inventory = (root / "docs/dependency-inventory.md").read_text(encoding="utf-8")
    python_declarations = _python_declarations(root)
    python_records = _table_records(inventory, "Python package declarations")
    issues: list[str] = []
    if set(python_records) != set(python_declarations):
        issues.extend(_missing(set(python_declarations), set(python_records), "Python inventory"))
        issues.extend(_missing(set(python_records), set(python_declarations), "Python declarations"))
    for name in sorted(set(python_records) & set(python_declarations)):
        record = python_records[name]
        specification, surface, classification = python_declarations[name]
        if len(record) < 7:
            issues.append(f"Python inventory row incomplete: {name}")
            continue
        if record[0] != surface:
            issues.append(f"Python install surface drift: {name}")
        if record[1] != classification:
            issues.append(f"Python classification drift: {name}")
        if record[4] != specification:
            issues.append(f"Python specification drift: {name}")
        if not all(record[index] for index in (2, 3, 6)):
            issues.append(f"Python ownership evidence missing: {name}")

    uv_project = _uv_project(root)
    uv_groups = _uv_project_groups(uv_project)
    for surface in (
        "project.dependencies",
        "project.optional-dependencies.platform",
        "dependency-groups.dev",
    ):
        expected_names = {
            name
            for name, (_specification, declared_surface, _classification) in python_declarations.items()
            if declared_surface == surface
        }
        actual_names = uv_groups[surface]
        if expected_names != actual_names:
            issues.extend(_missing(expected_names, actual_names, f"uv.lock {surface}"))
            issues.extend(_missing(actual_names, expected_names, f"pyproject.toml {surface}"))

    expected_uv_requirements: dict[str, tuple[str, tuple[str, ...], str]] = {}
    for specification, surface, _classification in python_declarations.values():
        if surface == "build-system.requires":
            continue
        requirement_name, extras, specifier = _requirement_parts(specification)
        expected_uv_requirements[requirement_name] = (specifier, extras, surface)
    uv_requirements = _uv_project_requirements(uv_project)
    for name in sorted(set(expected_uv_requirements) | set(uv_requirements)):
        if expected_uv_requirements.get(name) != uv_requirements.get(name):
            issues.append(f"uv.lock requirement metadata drift: {name}")

    uv_packages = _uv_packages(root)
    lock_dependencies = set(expected_uv_requirements)
    issues.extend(_missing(lock_dependencies, uv_packages, "uv.lock"))

    frontend_specs = _frontend_manifest_declarations(root)
    frontend_lock_specs = _frontend_lock_declarations(root)
    for name in sorted(set(frontend_specs) | set(frontend_lock_specs)):
        if frontend_specs.get(name) != frontend_lock_specs.get(name):
            issues.append(f"package-lock.json root declaration drift: {name}")
    frontend_records = _table_records(inventory, "Frontend package declarations")
    if set(frontend_records) != set(frontend_specs):
        issues.extend(_missing(set(frontend_specs), set(frontend_records), "Frontend inventory"))
        issues.extend(_missing(set(frontend_records), set(frontend_specs), "Frontend declarations"))
    for name in sorted(set(frontend_records) & set(frontend_specs)):
        record = frontend_records[name]
        specification, surface, classification = frontend_specs[name]
        if len(record) < 7:
            issues.append(f"Frontend inventory row incomplete: {name}")
            continue
        if record[0] != surface:
            issues.append(f"Frontend install surface drift: {name}")
        if record[1] != classification:
            issues.append(f"Frontend classification drift: {name}")
        if record[4] != specification:
            issues.append(f"Frontend specification drift: {name}")
        if not all(record[index] for index in (2, 3, 6)):
            issues.append(f"Frontend ownership evidence missing: {name}")

    npm_packages = _npm_packages(root)
    issues.extend(_missing(set(frontend_specs), npm_packages, "package-lock.json"))

    mise_tools = _mise_tools(root)
    tool_records = _table_records(inventory, "Mise toolchain")
    expected_tools = {normalize_package_name(name): (name, version) for name, version in mise_tools.items()}
    if set(tool_records) != set(expected_tools):
        issues.extend(_missing(set(expected_tools), set(tool_records), "Mise inventory"))
        issues.extend(_missing(set(tool_records), set(expected_tools), "mise.toml tools"))
    for name in sorted(set(tool_records) & set(expected_tools)):
        record = tool_records[name]
        _tool_name, version = expected_tools[name]
        if len(record) < 6:
            issues.append(f"Mise inventory row incomplete: {name}")
            continue
        if record[0] != "mise.toml [tools]":
            issues.append(f"Mise install surface drift: {name}")
        if record[1] != "development":
            issues.append(f"Mise classification drift: {name}")
        if record[4] != version:
            issues.append(f"Mise tool version drift: {name}")
        if not all(record[index] for index in (2, 3, 5)):
            issues.append(f"Mise ownership evidence missing: {name}")

    github_actions = _github_actions(root)
    action_records = _table_records(inventory, "GitHub Actions")
    if set(action_records) != set(github_actions):
        issues.extend(_missing(set(github_actions), set(action_records), "GitHub Actions inventory"))
        issues.extend(_missing(set(action_records), set(github_actions), "GitHub Actions source"))
    for action in sorted(set(action_records) & set(github_actions)):
        record = action_records[action]
        action_sources, classification = github_actions[action]
        if len(record) < 5:
            issues.append(f"GitHub Actions inventory row incomplete: {action}")
            continue
        if record[0] != "GitHub-hosted runner":
            issues.append(f"GitHub Actions install surface drift: {action}")
        if record[1] != classification:
            issues.append(f"GitHub Actions classification drift: {action}")
        if not all(record[index] for index in (2, 3, 4)):
            issues.append(f"GitHub Actions ownership evidence missing: {action}")
        for source in action_sources:
            if source not in record[4]:
                issues.append(f"GitHub Actions evidence drift: {action}")

    runtime_constraints = _runtime_constraints(root)
    dockerfile_packages = _dockerfile_runtime_packages(root)
    runtime_records = _table_records(inventory, "Runtime profile constraints")
    if set(runtime_records) != set(runtime_constraints):
        issues.extend(_missing(set(runtime_constraints), set(runtime_records), "Runtime inventory"))
        issues.extend(_missing(set(runtime_records), set(runtime_constraints), "Runtime constraints"))
    for name in sorted(set(runtime_records) & set(runtime_constraints)):
        record = runtime_records[name]
        if len(record) < 7:
            issues.append(f"Runtime inventory row incomplete: {name}")
            continue
        if record[0] != "runtime/airflow-3.3.0 image":
            issues.append(f"Runtime install surface drift: {name}")
        if record[1] != "runtime":
            issues.append(f"Runtime classification drift: {name}")
        if record[4] != runtime_constraints[name]:
            issues.append(f"Runtime constraint drift: {name}")
        if not all(record[index] for index in (2, 3, 6)):
            issues.append(f"Runtime ownership evidence missing: {name}")
    for name, version in dockerfile_packages.items():
        if runtime_constraints.get(name) != version:
            issues.append(f"Dockerfile runtime package drift: {name}")

    profile = runtime_profile(AirflowProfile.AIRFLOW_3_3_0)
    profile_versions = {"apache-airflow": profile.airflow_profile.value, **profile.provider_versions}
    for name, version in profile_versions.items():
        normalized = normalize_package_name(name)
        if runtime_constraints.get(normalized) != f"=={version}":
            issues.append(f"runtime profile version drift: {name}")

    lock_payload = _toml_payload(root / "uv.lock")
    lock_project = uv_project
    project = _mapping(_toml_payload(root / "pyproject.toml").get("project"), "pyproject.toml [project]")
    project_version = project.get("version")
    if lock_project.get("version") != project_version:
        issues.append("uv.lock project version drift")

    package_lock = cast(
        dict[str, object],
        json.loads((root / "frontend/package-lock.json").read_text(encoding="utf-8")),
    )
    package_lock_packages = _mapping(package_lock.get("packages"), "frontend/package-lock.json packages")
    lock_counts = {
        "uv.lock": len(_dict_records(lock_payload.get("package"))),
        "frontend/package-lock.json": len(package_lock_packages) - 1,
    }
    for source, pattern in _LOCK_COUNT.items():
        match = pattern.search(inventory)
        if match is None or int(match.group(1)) != lock_counts[source]:
            issues.append(f"{source} inventory count drift")
    return issues


def main() -> int:
    """Run the repository dependency inventory check."""
    root = Path(__file__).resolve().parents[1]
    issues = check_dependency_inventory(root)
    if issues:
        print("\n".join(issues), file=sys.stderr)
        return 1
    print("dependency inventory check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
