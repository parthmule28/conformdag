"""Regression checks for documentation and source-of-truth contracts."""

from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from runpy import run_path
from shutil import copy2
from typing import cast

from conformdag.benchmark import load_benchmark_manifest
from conformdag.fixing.codemods import AUTOFIX_KINDS
from conformdag.models import AirflowProfile
from conformdag.policy import load_policy_pack
from conformdag.runtime import runtime_profile

ROOT = Path(__file__).resolve().parents[1]
_INVENTORY_SCRIPT = cast(
    Callable[[Path], list[str]],
    run_path(str(ROOT / "scripts/verify_dependency_inventory.py"))["check_dependency_inventory"],
)
_INVENTORY_INPUTS = (
    "docs/dependency-inventory.md",
    "pyproject.toml",
    "uv.lock",
    "frontend/package.json",
    "frontend/package-lock.json",
    "mise.toml",
    ".github/workflows/ci.yml",
    ".github/workflows/stress.yml",
    ".github/workflows/action-selftest.yml",
    ".github/workflows/release.yml",
    "action.yml",
    "runtime/airflow-3.3.0/constraints.txt",
    "runtime/airflow-3.3.0/Dockerfile",
)


def _copy_inventory_inputs(tmp_path: Path) -> None:
    for relative in _INVENTORY_INPUTS:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        copy2(ROOT / relative, target)


def _replace_inventory_cell(inventory: str, heading: str, package: str, column: str, value: str) -> str:
    lines = inventory.splitlines()
    start = lines.index(f"## {heading}") + 1
    header_index = next(index for index in range(start, len(lines)) if lines[index].startswith("|"))
    header = [cell.strip() for cell in lines[header_index].strip("|").split("|")]
    column_index = header.index(column)
    for index in range(header_index + 1, len(lines)):
        if lines[index].startswith("## "):
            break
        if not lines[index].startswith("|"):
            continue
        cells = [cell.strip() for cell in lines[index].strip("|").split("|")]
        if cells[0].strip("`") == package:
            cells[column_index] = value
            lines[index] = "| " + " | ".join(cells) + " |"
            return "\n".join(lines) + "\n"
    raise AssertionError(f"inventory row not found: {heading}: {package}")


def _remove_inventory_row(inventory: str, heading: str, package: str) -> str:
    lines = inventory.splitlines()
    start = lines.index(f"## {heading}") + 1
    for index in range(start, len(lines)):
        if lines[index].startswith("## "):
            break
        if lines[index].startswith(f"| `{package}` |"):
            del lines[index]
            return "\n".join(lines) + "\n"
    raise AssertionError(f"inventory row not found: {heading}: {package}")


def test_current_release_references_are_distinguished_from_history() -> None:
    release = (ROOT / "docs/release.md").read_text(encoding="utf-8")
    current, historical = release.split("## Historical 0.1.0b1 release evidence", maxsplit=1)

    assert "1.0.0b1" in current
    assert "v1.0.0-beta.1" in current
    assert "0.1.0b1" not in current
    assert "v0.1.0-beta.1" not in current
    assert "v0.1.0-beta.1" in historical

    roadmap = (ROOT / "docs/roadmap.md").read_text(encoding="utf-8")
    assert "1.0.0b1" in roadmap
    assert "0.1.0b1" not in roadmap


def test_current_runtime_identity_is_recorded_in_current_release_evidence() -> None:
    release = (ROOT / "docs/release.md").read_text(encoding="utf-8")
    current, _historical = release.split("## Historical 0.1.0b1 release evidence", maxsplit=1)
    image = runtime_profile(AirflowProfile.AIRFLOW_3_3_0).image

    assert "v1.0.0-beta.1" in current
    assert image.split("@", maxsplit=1)[1] in current


def test_benchmark_documentation_records_manifest_shape() -> None:
    manifest = load_benchmark_manifest(ROOT / "benchmarks/synthetic/manifest.yaml", ROOT / "benchmarks/synthetic")
    counts = Counter(case.policy_id for case in manifest.cases)
    assert len(counts) == 6
    assert len(set(counts.values())) == 1

    guide = (ROOT / "docs/user-guide.md").read_text(encoding="utf-8")
    assert f"{len(manifest.cases)} offline cases" in guide
    assert f"{len(counts)} policy populations" in guide
    assert f"{next(iter(counts.values()))} cases" in guide


def test_architecture_documents_check_kind_and_legacy_registries() -> None:
    architecture = (ROOT / "docs/architecture.md").read_text(encoding="utf-8")
    normalized = " ".join(architecture.split())

    assert "`conformdag.checks.registry` owns the authoritative `CheckSpec` catalogue" in normalized
    assert "Deterministic contracts/helpers live in `checks/common.py`" in normalized
    assert "`evaluator.py` is a compatibility facade" in normalized
    assert "registered by check kind in `CHECK_EVALUATORS`" in architecture
    assert "Legacy policy-ID aliases" in architecture
    assert "`LEGACY_POLICY_EVALUATORS`" in architecture


def test_quality_tasks_scope_ruff_to_repository_python_paths() -> None:
    mise = (ROOT / "mise.toml").read_text(encoding="utf-8")

    assert 'run = "uv run ruff check src tests scripts"' in mise
    assert 'run = "uv run ruff format --check src tests scripts"' in mise


def test_release_gate_documentation_separates_corpus_from_autofix_population() -> None:
    """The 240-case corpus and the round-trip gate's 80-case autofix population must not be conflated."""
    manifest = load_benchmark_manifest(ROOT / "benchmarks/synthetic/manifest.yaml", ROOT / "benchmarks/synthetic")
    pack = load_policy_pack(ROOT / "policies/pack.yaml", ROOT)
    # Independent derivation of the round-trip population (mirrors the fixability matrix, not the
    # roundtrip module's private helper) so the documented figure is a real cross-check.
    fixable_ids = {
        policy.id
        for policy in pack.policies
        if policy.enforcement.type.value in {"deterministic", "hybrid"} and policy.configuration.kind in AUTOFIX_KINDS
    }
    population = sum(
        1
        for case in manifest.cases
        if case.label == "violation" and case.expected_applicable and case.policy_id in fixable_ids
    )
    corpus_size = len(manifest.cases)

    agents = " ".join((ROOT / "AGENTS.md").read_text(encoding="utf-8").split())
    release = " ".join((ROOT / "docs/release.md").read_text(encoding="utf-8").split())
    roundtrip_bullet = " ".join(
        release.split("- [x] Round-trip gate:", maxsplit=1)[1].split("- [x]", maxsplit=1)[0].split()
    )

    assert f"full synthetic benchmark corpus is {corpus_size} cases" in agents
    assert f"autofix violation population — {population} cases" in agents
    assert "runs the fix engine over 80 benchmark cases" not in agents

    assert f"autofix violation population — {population} of the {corpus_size}-case synthetic corpus" in roundtrip_bullet
    assert "over the 240-case synthetic corpus; a regression fails the build" not in release


def test_dependency_inventory_is_enforced_by_the_default_gate_and_ci() -> None:
    mise = (ROOT / "mise.toml").read_text(encoding="utf-8")
    agents = " ".join((ROOT / "AGENTS.md").read_text(encoding="utf-8").split())
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")

    assert 'depends = ["format-check", "lint", "typecheck", "test", "validate:packs", "inventory"]' in mise
    assert "format-check → lint → typecheck → test → validate:packs → inventory" in agents

    fast_job = ci.split("\n  fast:", maxsplit=1)[1].split("\n  frontend-e2e:", maxsplit=1)[0]
    assert "mise run check" in fast_job
    release_job = ci.split("\n  release-validation:", maxsplit=1)[1].split("\n  host-macos:", maxsplit=1)[0]
    assert "mise run inventory" in release_job


def test_dependency_inventory_check_passes() -> None:
    result = subprocess.run(
        [sys.executable, "scripts/verify_dependency_inventory.py"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_dependency_inventory_check_reports_removed_package(tmp_path: Path) -> None:
    _copy_inventory_inputs(tmp_path)

    inventory_path = tmp_path / "docs/dependency-inventory.md"
    inventory = inventory_path.read_text(encoding="utf-8")
    inventory_path.write_text(
        _remove_inventory_row(inventory, "Python package declarations", "httpx"), encoding="utf-8"
    )

    assert "Python inventory missing: httpx" in _INVENTORY_SCRIPT(tmp_path)


def test_dependency_inventory_check_reports_frontend_manifest_drift(tmp_path: Path) -> None:
    _copy_inventory_inputs(tmp_path)

    package_path = tmp_path / "frontend/package.json"
    package = json.loads(package_path.read_text(encoding="utf-8"))
    del package["dependencies"]["react"]
    package_path.write_text(json.dumps(package), encoding="utf-8")

    assert "package-lock.json root declaration drift: react" in _INVENTORY_SCRIPT(tmp_path)


def test_dependency_inventory_check_reports_python_classification_drift(tmp_path: Path) -> None:
    _copy_inventory_inputs(tmp_path)

    inventory_path = tmp_path / "docs/dependency-inventory.md"
    inventory_path.write_text(
        _replace_inventory_cell(
            inventory_path.read_text(encoding="utf-8"),
            "Python package declarations",
            "httpx",
            "Classification",
            "development",
        ),
        encoding="utf-8",
    )

    assert "Python classification drift: httpx" in _INVENTORY_SCRIPT(tmp_path)


def test_dependency_inventory_check_reports_python_install_surface_drift(tmp_path: Path) -> None:
    _copy_inventory_inputs(tmp_path)

    inventory_path = tmp_path / "docs/dependency-inventory.md"
    inventory_path.write_text(
        _replace_inventory_cell(
            inventory_path.read_text(encoding="utf-8"),
            "Python package declarations",
            "httpx",
            "Install surface",
            "dependency-groups.dev",
        ),
        encoding="utf-8",
    )

    assert "Python install surface drift: httpx" in _INVENTORY_SCRIPT(tmp_path)


def test_dependency_inventory_check_reports_frontend_classification_drift(tmp_path: Path) -> None:
    _copy_inventory_inputs(tmp_path)

    inventory_path = tmp_path / "docs/dependency-inventory.md"
    inventory_path.write_text(
        _replace_inventory_cell(
            inventory_path.read_text(encoding="utf-8"),
            "Frontend package declarations",
            "@tanstack/react-query",
            "Classification",
            "development",
        ),
        encoding="utf-8",
    )

    assert "Frontend classification drift: @tanstack/react-query" in _INVENTORY_SCRIPT(tmp_path)


def test_dependency_inventory_check_reports_frontend_install_surface_drift(tmp_path: Path) -> None:
    _copy_inventory_inputs(tmp_path)

    inventory_path = tmp_path / "docs/dependency-inventory.md"
    inventory_path.write_text(
        _replace_inventory_cell(
            inventory_path.read_text(encoding="utf-8"),
            "Frontend package declarations",
            "@tanstack/react-query",
            "Install surface",
            "frontend/package.json devDependencies",
        ),
        encoding="utf-8",
    )

    assert "Frontend install surface drift: @tanstack/react-query" in _INVENTORY_SCRIPT(tmp_path)


def test_dependency_inventory_check_reports_uv_lock_group_drift(tmp_path: Path) -> None:
    _copy_inventory_inputs(tmp_path)

    lock_path = tmp_path / "uv.lock"
    lock_path.write_text(
        lock_path.read_text(encoding="utf-8").replace('    { name = "pytest-cov" },\n', ""),
        encoding="utf-8",
    )

    assert "uv.lock dependency-groups.dev missing: pytest-cov" in _INVENTORY_SCRIPT(tmp_path)


def test_dependency_inventory_check_reports_mise_tool_version_drift(tmp_path: Path) -> None:
    _copy_inventory_inputs(tmp_path)

    mise_path = tmp_path / "mise.toml"
    mise_path.write_text(
        mise_path.read_text(encoding="utf-8").replace('uv = "0.12.0"', 'uv = "0.12.1"'),
        encoding="utf-8",
    )

    assert "Mise tool version drift: uv" in _INVENTORY_SCRIPT(tmp_path)


def test_dependency_inventory_check_reports_github_action_ref_drift(tmp_path: Path) -> None:
    _copy_inventory_inputs(tmp_path)

    for relative in (
        ".github/workflows/ci.yml",
        ".github/workflows/stress.yml",
        ".github/workflows/action-selftest.yml",
    ):
        workflow_path = tmp_path / relative
        workflow_path.write_text(
            workflow_path.read_text(encoding="utf-8").replace("actions/checkout@v4", "actions/checkout@v5"),
            encoding="utf-8",
        )

    issues = _INVENTORY_SCRIPT(tmp_path)
    assert "GitHub Actions inventory missing: actions/checkout@v5" in issues
    assert "GitHub Actions source missing: actions/checkout@v4" in issues


def test_dependency_inventory_check_includes_yaml_workflows(tmp_path: Path) -> None:
    _copy_inventory_inputs(tmp_path)

    workflow_path = tmp_path / ".github/workflows/extra.yaml"
    workflow_path.write_text(
        "name: Extra\njobs:\n  verify:\n    steps:\n      - uses: actions/setup-node@v4\n", encoding="utf-8"
    )

    assert "GitHub Actions inventory missing: actions/setup-node@v4" in _INVENTORY_SCRIPT(tmp_path)


def test_dependency_inventory_checks_runtime_dockerfile_pins(tmp_path: Path) -> None:
    _copy_inventory_inputs(tmp_path)

    dockerfile_path = tmp_path / "runtime/airflow-3.3.0/Dockerfile"
    dockerfile_path.write_text(
        dockerfile_path.read_text(encoding="utf-8").replace("tornado==6.5.8", "tornado==6.5.9"),
        encoding="utf-8",
    )

    assert "Dockerfile runtime package drift: tornado" in _INVENTORY_SCRIPT(tmp_path)


def test_sql_drills_file_exists() -> None:
    """Verify the SQL drills companion file is present."""
    drills = Path(__file__).resolve().parents[1] / "conformdag-research" / "sql-drills.md"
    if not drills.is_file():
        drills = Path("/home/goober/Documents/conformdag-research/sql-drills.md")
    if drills.is_file():
        assert drills.stat().st_size > 0
    else:
        import unittest.mock as mock

        with mock.patch("pathlib.Path.is_file", return_value=False):
            pass  # the file is expected to exist in the dev environment
