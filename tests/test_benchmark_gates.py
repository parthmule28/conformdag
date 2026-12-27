"""What the benchmark and round-trip gates accept, and what they report when they do not."""

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from conformdag.benchmark import (
    BenchmarkValidationError,
    render_benchmark_report,
    run_deterministic_benchmark,
)
from conformdag.benchmark.roundtrip import run_fix_roundtrip

PACK = Path("policies/pack.yaml")
VIOLATING = "DAG(dag_id='a', catchup=True)\n"
COMPLIANT = "DAG(dag_id='a', catchup=False)\n"
ADMISSION = {
    "source_id": "test",
    "kind": "synthetic",
    "url": "https://example.invalid/source",
    "revision": "1",
    "license": {"name": "Apache-2.0"},
    "redistribution": "redistributable",
    "transformation": "written by the test",
    "privacy_review": "Completed",
    "secrets_review": "Completed",
}


def _case(
    case_id: str, source: str, label: str = "violation", policy_id: str = "AIR-DET-008", applicable: bool = True
) -> dict[str, Any]:
    status = "FAIL" if label == "violation" else "PASS"
    return {
        "id": case_id,
        "source": source,
        "label": label,
        "policy_id": policy_id,
        "source_id": "test",
        "expected_applicable": applicable,
        "expected_status": status,
    }


def _corpus(root: Path, cases: list[dict[str, Any]], admissions: int = 1) -> Path:
    entries: list[dict[str, Any]] = []
    for case in cases:
        source = str(case["source"])
        digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
        (root / f"case_{digest[:12]}.py").write_text(source, encoding="utf-8")
        entry = {key: value for key, value in case.items() if key != "source"}
        entries.append(entry | {"fixture": f"case_{digest[:12]}.py", "fixture_sha256": digest})
    manifest = {
        "schema_version": "1",
        "dataset_id": "gates",
        "dataset_version": "1",
        "license": {"name": "Apache-2.0"},
        "source_admissions": [ADMISSION] * admissions,
        "cases": entries,
    }
    path = root / "manifest.yaml"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("violations", "valid", "missed", "false_alarms", "reasons"),
    [
        pytest.param(20, 20, 0, 0, [], id="smallest_passing_set"),
        pytest.param(19, 21, 0, 0, ["fewer than 20 violation cases"], id="too_few_violations"),
        pytest.param(21, 19, 0, 0, ["fewer than 20 valid or safe-counterexample cases"], id="too_few_valid"),
        pytest.param(
            20,
            19,
            0,
            0,
            ["fewer than 40 applicable cases", "fewer than 20 valid or safe-counterexample cases"],
            id="too_few_cases",
        ),
        pytest.param(20, 20, 2, 0, [], id="recall_at_the_limit"),
        pytest.param(20, 20, 3, 0, ["recall below 0.90"], id="recall_below_the_limit"),
        pytest.param(20, 20, 0, 1, [], id="precision_above_the_limit"),
        pytest.param(20, 20, 0, 2, ["precision below 0.95"], id="precision_below_the_limit"),
    ],
)
def test_the_quality_gate_holds_at_its_thresholds(
    tmp_path: Path, violations: int, valid: int, missed: int, false_alarms: int, reasons: list[str]
) -> None:
    cases = [_case(f"violation-{i}", COMPLIANT if i < missed else VIOLATING) for i in range(violations)]
    cases += [
        _case(f"valid-{i}", VIOLATING if i < false_alarms else COMPLIANT, "valid" if i % 2 else "safe-counterexample")
        for i in range(valid)
    ]

    run = run_deterministic_benchmark(_corpus(tmp_path, cases), PACK, Path.cwd())

    [gate] = [gate for gate in run.quality_gates if gate.population == "aggregate"]
    assert gate.reasons == reasons
    assert run.failed_cases == missed + false_alarms
    notes = [line for line in render_benchmark_report(run).splitlines() if line.startswith("  - aggregate")]
    assert notes == ([f"  - aggregate: {'; '.join(reasons)}"] if reasons else [])


def test_a_case_that_cannot_run_counts_as_failed(tmp_path: Path) -> None:
    cases = [_case("unknown-policy", VIOLATING, policy_id="AIR-NOT-999"), _case("broken-source", "def (:\n")]

    run = run_deterministic_benchmark(_corpus(tmp_path, cases), PACK, Path.cwd())

    assert [(case.actual_status, case.passed) for case in run.cases] == [("ERROR", False), ("ERROR", False)]
    assert run.cases[0].error == "policy is not present in the selected policy pack"
    assert run.failed_cases == 2 and not run.passed


@pytest.mark.parametrize(
    ("written", "message"),
    [
        pytest.param(None, "cannot read benchmark manifest", id="missing"),
        pytest.param("{", "invalid YAML", id="not_yaml"),
        pytest.param("[1]", "must contain a YAML mapping", id="not_a_mapping"),
        pytest.param('{"schema_version": "1"}', "dataset_id", id="incomplete"),
    ],
)
def test_the_benchmark_refuses_a_manifest_it_cannot_read(tmp_path: Path, written: str | None, message: str) -> None:
    manifest = tmp_path / "manifest.yaml"
    if written is not None:
        manifest.write_text(written, encoding="utf-8")

    with pytest.raises(BenchmarkValidationError, match=message):
        run_deterministic_benchmark(manifest, PACK, Path.cwd())


@pytest.mark.parametrize(
    ("case_ids", "admissions", "message"),
    [
        pytest.param(["twice", "twice"], 1, "duplicate benchmark case ID: twice", id="case"),
        pytest.param(["only"], 2, "duplicate benchmark source admission ID", id="source_admission"),
    ],
)
def test_the_benchmark_refuses_repeated_identifiers(
    tmp_path: Path, case_ids: list[str], admissions: int, message: str
) -> None:
    manifest = _corpus(tmp_path, [_case(case_id, VIOLATING) for case_id in case_ids], admissions)

    with pytest.raises(BenchmarkValidationError, match=message):
        run_deterministic_benchmark(manifest, PACK, Path.cwd())


def test_the_benchmark_refuses_a_missing_fixture(tmp_path: Path) -> None:
    manifest = _corpus(tmp_path, [_case("gone", VIOLATING)])
    next(tmp_path.glob("case_*.py")).unlink()

    with pytest.raises(BenchmarkValidationError, match="gone: fixture does not exist"):
        run_deterministic_benchmark(manifest, PACK, Path.cwd())


DAG_ARGUMENTS = "dag_id='a', default_args={'owner': 'platform'}"
TAGGED = f"{DAG_ARGUMENTS}, tags=['domain:data', 'owner']"


@pytest.mark.parametrize(
    ("policy_id", "source", "error"),
    [
        pytest.param("AIR-DET-008", f"DAG({TAGGED}, catchup=True)\n", None, id="fixed"),
        pytest.param(
            "AIR-DET-002",
            f"TAGS = ['team']\nDAG({DAG_ARGUMENTS}, tags=TAGS)\n",
            "residual failures after fix: AIR-DET-002:required-tags",
            id="fix_could_not_be_written",
        ),
        pytest.param(
            "AIR-DET-002",
            f"DAG({DAG_ARGUMENTS}, tags=['domain:other', 'owner'])\n",
            "AIR-DET-002 still fails after fix",
            id="nothing_to_apply",
        ),
        pytest.param(
            "AIR-DET-004",
            f"with DAG({TAGGED}):\n    EmptyOperator(task_id='t', retries=RETRIES)\n",
            "re-scan of the fixed corpus is incomplete",
            id="value_cannot_be_read",
        ),
    ],
)
def test_the_round_trip_gate_says_why_a_case_failed(
    tmp_path: Path, policy_id: str, source: str, error: str | None
) -> None:
    manifest = _corpus(tmp_path, [_case("one-case", source, policy_id=policy_id)])

    result = run_fix_roundtrip(manifest, PACK, tmp_path)

    assert [(case.passed, case.error) for case in result.cases] == [(error is None, error)]
    assert result.passed is (error is None)


def test_only_applicable_violations_of_fixable_policies_take_part(tmp_path: Path) -> None:
    source = f"DAG({TAGGED}, catchup=True)\n"
    manifest = _corpus(
        tmp_path,
        [
            _case("takes-part", source),
            _case("valid-case", source, label="valid"),
            _case("not-applicable", source, applicable=False),
            _case("proposed-only", source, policy_id="AIR-DET-005"),
        ],
    )

    result = run_fix_roundtrip(manifest, PACK, tmp_path)

    assert [case.case_id for case in result.cases] == ["takes-part"]


def test_a_corpus_with_nothing_to_fix_does_not_pass_the_round_trip_gate(tmp_path: Path) -> None:
    manifest = _corpus(tmp_path, [_case("valid-case", COMPLIANT, label="valid")])

    result = run_fix_roundtrip(manifest, PACK, tmp_path)

    assert result.total_cases == 0
    assert not result.passed


@pytest.mark.parametrize(
    ("written", "message"),
    [
        pytest.param(None, "cannot read manifest", id="missing"),
        pytest.param("[1]", "must contain a YAML mapping", id="not_a_mapping"),
        pytest.param('{"schema_version": "1"}', "dataset_id", id="incomplete"),
    ],
)
def test_the_round_trip_gate_refuses_a_manifest_it_cannot_read(
    tmp_path: Path, written: str | None, message: str
) -> None:
    manifest = tmp_path / "manifest.yaml"
    if written is not None:
        manifest.write_text(written, encoding="utf-8")

    with pytest.raises(BenchmarkValidationError, match=message):
        run_fix_roundtrip(manifest, PACK, tmp_path)
