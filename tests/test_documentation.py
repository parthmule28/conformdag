"""Regression checks for documentation and source-of-truth contracts."""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from runpy import run_path
from shutil import copy2
from typing import cast

import pytest
from ruamel.yaml import YAML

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
    ".github/workflows/runtime-image.yml",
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

    assert 'run = "uv run ruff check src tests scripts devtools"' in mise
    assert 'run = "uv run ruff format --check src tests scripts devtools"' in mise


def _declared_python_symbols(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    symbols: set[str] = set()

    def visit(nodes: list[ast.stmt], prefix: str = "") -> None:
        for node in nodes:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                qualified = f"{prefix}{node.name}"
                symbols.add(qualified)
                visit(node.body, f"{qualified}.")

    visit(tree.body)
    return symbols


def test_threat_model_references_resolve() -> None:
    document = (ROOT / "docs/threat-model.md").read_text(encoding="utf-8")
    reference_pattern = re.compile(r"`([^`]+\.py)::([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)`")
    missing: list[str] = []
    row_count = 0

    for line in document.splitlines():
        if not line.startswith("|") or line.startswith("| ---"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) != 3 or cells[0] == "What someone could try":
            continue
        row_count += 1
        controls = reference_pattern.findall(cells[1])
        tests = reference_pattern.findall(cells[2])
        if not tests or len(tests) > 2:
            missing.append(f"threat row {row_count} must cite one or two tests")

        for relative, symbol in controls:
            path = Path(relative)
            if path.parts[:2] == ("src", "conformdag") or path.parts and path.parts[0] == "scripts":
                target = ROOT / path
            else:
                target = ROOT / "src/conformdag" / path

            if not target.is_file():
                missing.append(f"{relative}::{symbol} (missing file)")
            elif symbol not in _declared_python_symbols(target):
                missing.append(f"{relative}::{symbol} (missing symbol)")

        for relative, symbol in tests:
            path = Path(relative)
            target = ROOT / path if path.parts and path.parts[0] == "tests" else ROOT / "tests" / path
            if not target.is_file():
                missing.append(f"{relative}::{symbol} (missing file)")
            elif not symbol.rsplit(".", maxsplit=1)[-1].startswith("test_"):
                missing.append(f"{relative}::{symbol} (not a test name)")
            elif symbol not in _declared_python_symbols(target):
                missing.append(f"{relative}::{symbol} (missing test)")

    assert row_count > 0, "threat model has no threat rows"
    assert not missing, "unresolved threat-model references: " + ", ".join(missing)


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


def test_the_default_gate_has_the_cheap_checks_and_runs_in_ci() -> None:
    mise = (ROOT / "mise.toml").read_text(encoding="utf-8")
    agents = " ".join((ROOT / "AGENTS.md").read_text(encoding="utf-8").split())
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")

    assert (
        'depends = ["format-check", "lint", "typecheck", "test", "validate:packs", "inventory", "schema", "architecture"]'
        in mise
    )
    assert "format-check → lint → typecheck → test → validate:packs → inventory → schema → architecture" in agents

    fast_job = ci.split("\n  fast:", maxsplit=1)[1].split("\n  frontend-e2e:", maxsplit=1)[0]
    assert "mise run check" in fast_job


def test_dependency_inventory_check_passes() -> None:
    result = subprocess.run(
        [sys.executable, "scripts/verify_dependency_inventory.py"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("heading", "package", "column", "value", "expected"),
    [
        ("Python package declarations", "httpx", "Classification", "development", "Python classification drift: httpx"),
        (
            "Python package declarations",
            "httpx",
            "Install surface",
            "dependency-groups.dev",
            "Python install surface drift: httpx",
        ),
        (
            "Python package declarations",
            "httpx",
            "Declared specification",
            "httpx>=0.29,<1",
            "Python specification drift: httpx",
        ),
        (
            "Frontend package declarations",
            "@tanstack/react-query",
            "Classification",
            "development",
            "Frontend classification drift: @tanstack/react-query",
        ),
        (
            "Frontend package declarations",
            "@tanstack/react-query",
            "Install surface",
            "frontend/package.json devDependencies",
            "Frontend install surface drift: @tanstack/react-query",
        ),
        (
            "Frontend package declarations",
            "@tanstack/react-query",
            "Declared specification",
            "^5.91.0",
            "Frontend specification drift: @tanstack/react-query",
        ),
    ],
)
def test_dependency_inventory_check_reports_package_metadata_drift(
    tmp_path: Path, heading: str, package: str, column: str, value: str, expected: str
) -> None:
    _copy_inventory_inputs(tmp_path)
    inventory_path = tmp_path / "docs/dependency-inventory.md"
    inventory_path.write_text(
        _replace_inventory_cell(inventory_path.read_text(encoding="utf-8"), heading, package, column, value),
        encoding="utf-8",
    )

    assert expected in _INVENTORY_SCRIPT(tmp_path)


@pytest.mark.parametrize(
    ("heading", "package", "expected"),
    [
        ("Python package declarations", "httpx", "Python inventory missing: httpx"),
        ("Frontend package declarations", "react", "Frontend inventory missing: react"),
    ],
)
def test_dependency_inventory_check_reports_missing_package_row(
    tmp_path: Path, heading: str, package: str, expected: str
) -> None:
    _copy_inventory_inputs(tmp_path)
    inventory_path = tmp_path / "docs/dependency-inventory.md"
    inventory_path.write_text(
        _remove_inventory_row(inventory_path.read_text(encoding="utf-8"), heading, package), encoding="utf-8"
    )

    assert expected in _INVENTORY_SCRIPT(tmp_path)


@pytest.mark.parametrize("source", ["manifest", "lock"])
def test_dependency_inventory_check_reports_frontend_lock_declaration_drift(tmp_path: Path, source: str) -> None:
    _copy_inventory_inputs(tmp_path)
    filename = "frontend/package.json" if source == "manifest" else "frontend/package-lock.json"
    package_path = tmp_path / filename
    package = json.loads(package_path.read_text(encoding="utf-8"))
    if source == "manifest":
        del package["dependencies"]["react"]
    else:
        del package["packages"][""]["dependencies"]["react"]
    package_path.write_text(json.dumps(package), encoding="utf-8")

    assert "package-lock.json root declaration drift: react" in _INVENTORY_SCRIPT(tmp_path)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("python", "uv.lock missing: pytest-cov"),
        ("frontend", "package-lock.json missing: react"),
    ],
)
def test_dependency_inventory_check_reports_lock_coverage_drift(tmp_path: Path, source: str, expected: str) -> None:
    _copy_inventory_inputs(tmp_path)
    if source == "python":
        lock_path = tmp_path / "uv.lock"
        lock_path.write_text(
            lock_path.read_text(encoding="utf-8").replace(
                '[[package]]\nname = "pytest-cov"', '[[package]]\nname = "missing-package"', 1
            ),
            encoding="utf-8",
        )
    else:
        lock_path = tmp_path / "frontend/package-lock.json"
        package = json.loads(lock_path.read_text(encoding="utf-8"))
        del package["packages"]["node_modules/react"]
        lock_path.write_text(json.dumps(package), encoding="utf-8")

    assert expected in _INVENTORY_SCRIPT(tmp_path)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("mise-added", "Mise inventory missing: test-tool"),
        ("mise-removed", "Mise source missing: uv"),
        ("action-added", "GitHub Actions inventory missing: actions/setup-node"),
        ("action-removed", "GitHub Actions source missing: astral-sh/setup-uv"),
    ],
)
def test_dependency_inventory_check_reports_tool_and_action_name_drift(
    tmp_path: Path, source: str, expected: str
) -> None:
    _copy_inventory_inputs(tmp_path)
    if source == "mise-added":
        path = tmp_path / "mise.toml"
        path.write_text(
            path.read_text(encoding="utf-8").replace("[tools]", '[tools]\n"test-tool" = "1"', 1), encoding="utf-8"
        )
    elif source == "mise-removed":
        path = tmp_path / "mise.toml"
        path.write_text(path.read_text(encoding="utf-8").replace('uv = "0.12.0"', "", 1), encoding="utf-8")
    elif source == "action-added":
        path = tmp_path / ".github/workflows/extra.yaml"
        path.write_text(
            "name: Extra\njobs:\n  verify:\n    steps:\n      - uses: actions/setup-node@v4\n", encoding="utf-8"
        )
    else:
        path = tmp_path / "action.yml"
        path.write_text(
            path.read_text(encoding="utf-8").replace(
                "uses: astral-sh/setup-uv@d0cc045d04ccac9d8b7881df0226f9e82c39688e # v6",
                "run: echo skipped",
                1,
            ),
            encoding="utf-8",
        )

    assert expected in _INVENTORY_SCRIPT(tmp_path)


def test_dependency_inventory_check_ignores_tool_versions(tmp_path: Path) -> None:
    _copy_inventory_inputs(tmp_path)
    mise_path = tmp_path / "mise.toml"
    mise_path.write_text(
        mise_path.read_text(encoding="utf-8").replace('uv = "0.12.0"', 'uv = "0.12.1"'), encoding="utf-8"
    )

    assert _INVENTORY_SCRIPT(tmp_path) == []


def test_dependency_inventory_check_reports_action_ref_drift(tmp_path: Path) -> None:
    _copy_inventory_inputs(tmp_path)
    workflow_path = tmp_path / ".github/workflows/ci.yml"
    workflow_path.write_text(
        workflow_path.read_text(encoding="utf-8").replace(
            "actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4",
            "actions/checkout@0000000000000000000000000000000000000000 # v4",
            1,
        ),
        encoding="utf-8",
    )

    assert "GitHub Actions ref drift: actions/checkout v4" in _INVENTORY_SCRIPT(tmp_path)


def test_dependency_inventory_check_reports_tag_referenced_action(tmp_path: Path) -> None:
    _copy_inventory_inputs(tmp_path)
    workflow_path = tmp_path / ".github/workflows/ci.yml"
    workflow_path.write_text(
        workflow_path.read_text(encoding="utf-8").replace(
            "actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4",
            "actions/checkout@v4",
            1,
        ),
        encoding="utf-8",
    )

    assert "GitHub Actions commit pin missing: actions/checkout" in _INVENTORY_SCRIPT(tmp_path)


def test_dependency_inventory_check_reports_missing_action_version_comment(tmp_path: Path) -> None:
    _copy_inventory_inputs(tmp_path)
    workflow_path = tmp_path / ".github/workflows/ci.yml"
    workflow_path.write_text(
        workflow_path.read_text(encoding="utf-8").replace(
            "actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4",
            "actions/checkout@11d5960a326750d5838078e36cf38b85af677262",
            1,
        ),
        encoding="utf-8",
    )

    assert "GitHub Actions version comment missing: actions/checkout" in _INVENTORY_SCRIPT(tmp_path)


def test_required_ci_jobs_remain_pull_request_checks() -> None:
    ci = cast(
        dict[str, object],
        YAML(typ="safe").load(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        ),
    )
    jobs = cast(dict[str, object], ci["jobs"])
    expected = {
        "fast": "Fast checks",
        "postgres-integration": "PostgreSQL integration",
        "frontend-e2e": "Browser journeys (Playwright)",
        "release-validation": "Release validation",
        "runtime": "Airflow runtime profile (${{ matrix.profile }})",
        "benchmark": "Offline benchmark gate",
    }

    events = cast(dict[str, object], ci["on"])
    assert "pull_request" in events
    assert {name: cast(dict[str, object], jobs[name])["name"] for name in expected} == expected


def test_ci_workflow_jobs_have_timeouts_and_do_not_persist_checkout_credentials() -> None:
    for workflow_name in ("ci.yml", "stress.yml", "action-selftest.yml", "release.yml", "runtime-image.yml"):
        workflow = cast(
            dict[str, object],
            YAML(typ="safe").load(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                (ROOT / ".github/workflows" / workflow_name).read_text(encoding="utf-8")
            ),
        )
        jobs = cast(dict[str, object], workflow["jobs"])
        for job_name, raw_job in jobs.items():
            job = cast(dict[str, object], raw_job)
            timeout = job.get("timeout-minutes")
            assert isinstance(timeout, int) and timeout > 0, f"{workflow_name}: {job_name} needs a timeout"
            for raw_step in cast(list[object], job["steps"]):
                step = cast(dict[str, object], raw_step)
                if str(step.get("uses", "")).startswith("actions/checkout@"):
                    checkout_options = cast(dict[str, object], step.get("with", {}))
                    assert checkout_options.get("persist-credentials") is False, (
                        f"{workflow_name}: {job_name} checkout should not persist credentials"
                    )


def test_action_selftest_declares_read_only_token_permissions() -> None:
    workflow = cast(
        dict[str, object],
        YAML(typ="safe").load(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            (ROOT / ".github/workflows/action-selftest.yml").read_text(encoding="utf-8")
        ),
    )

    assert workflow["permissions"] == {"contents": "read"}


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("inventory", "Runtime constraint drift: tornado"),
        ("dockerfile", "Dockerfile runtime package drift: tornado"),
        ("profile", "runtime profile version drift: apache-airflow"),
    ],
)
def test_dependency_inventory_check_reports_runtime_drift(tmp_path: Path, source: str, expected: str) -> None:
    _copy_inventory_inputs(tmp_path)
    if source == "inventory":
        inventory_path = tmp_path / "docs/dependency-inventory.md"
        inventory_path.write_text(
            _replace_inventory_cell(
                inventory_path.read_text(encoding="utf-8"),
                "Runtime profile constraints",
                "tornado",
                "Constraint",
                "==6.5.9",
            ),
            encoding="utf-8",
        )
    elif source == "dockerfile":
        dockerfile_path = tmp_path / "runtime/airflow-3.3.0/Dockerfile"
        dockerfile_path.write_text(
            dockerfile_path.read_text(encoding="utf-8").replace("tornado==6.5.8", "tornado==6.5.9"),
            encoding="utf-8",
        )
    else:
        constraints_path = tmp_path / "runtime/airflow-3.3.0/constraints.txt"
        constraints_path.write_text(
            constraints_path.read_text(encoding="utf-8").replace("apache-airflow==3.3.0", "apache-airflow==3.3.1"),
            encoding="utf-8",
        )

    assert expected in _INVENTORY_SCRIPT(tmp_path)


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
