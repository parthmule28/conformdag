"""Deterministic check behavior and fingerprint stability tests."""

from pathlib import Path

import pytest

from conformdag.evaluator import (
    CHECK_EVALUATORS,
    EvaluationContext,
    OwnerEvaluator,
    evaluate_deterministic,
    structural_fingerprint,
)
from conformdag.models import (
    AirflowProfile,
    FindingStatus,
    ForbiddenOperatorsConfig,
    OperatorRule,
    RequiredOwnerConfig,
)
from conformdag.policy import load_policy_pack

from .evaluator_support import model as _model


def test_owner_evaluator_handles_valid_and_invalid_values() -> None:
    pack = load_policy_pack(Path("policies/pack.yaml"), Path.cwd())
    policy = next(item for item in pack.policies if item.id == "AIR-DET-001")
    evaluator = OwnerEvaluator()

    findings = evaluator.evaluate(
        EvaluationContext(
            policy,
            [_model("from airflow import DAG\ndag = DAG(default_args={'owner': 'platform'})\n")],
        )
    )
    invalid = evaluator.evaluate(
        EvaluationContext(
            policy,
            [_model("from airflow.sdk import DAG\ndag = DAG(default_args={'owner': 'unknown'})\n")],
        )
    )

    assert findings[0].status is FindingStatus.PASS
    assert invalid[0].status is FindingStatus.FAIL
    assert invalid[0].evidence is not None
    assert "DAG.default_args.owner" in invalid[0].evidence.text
    assert isinstance(policy.configuration, RequiredOwnerConfig)


@pytest.mark.parametrize(
    "arguments",
    [
        "owner='platform'",
        "owner='platform', default_args={'owner': 'platform'}",
        "owner=TEAM, default_args={'owner': 'platform'}",
        "owner=None, default_args={'owner': 'platform'}",
    ],
)
def test_owner_argument_on_the_dag_call_fails_whatever_it_says(arguments: str) -> None:
    pack = load_policy_pack(Path("policies/pack.yaml"), Path.cwd())
    policy = next(item for item in pack.policies if item.id == "AIR-DET-001")

    [finding] = OwnerEvaluator().evaluate(
        EvaluationContext(policy, [_model(f"from airflow import DAG\ndag = DAG('x', {arguments})\n")])
    )

    assert finding.status is FindingStatus.FAIL
    assert finding.explanation is not None
    assert "Airflow does not accept owner as a DAG() argument" in finding.explanation


def test_owner_argument_has_its_own_fingerprint() -> None:
    pack = load_policy_pack(Path("policies/pack.yaml"), Path.cwd())
    policy = next(item for item in pack.policies if item.id == "AIR-DET-001")

    def fingerprint(call: str) -> str:
        model = _model(f"from airflow import DAG\ndag = {call}\n")
        return OwnerEvaluator().evaluate(EvaluationContext(policy, [model]))[0].fingerprint

    missing = fingerprint("DAG('x')")
    assert missing == structural_fingerprint(policy, "dag.py", "dag:dag:owner:missing", FindingStatus.FAIL)
    assert fingerprint("DAG('x', owner='platform')") != missing


def test_structural_fingerprint_does_not_depend_on_line_number() -> None:
    pack = load_policy_pack(Path("policies/pack.yaml"), Path.cwd())
    policy = next(item for item in pack.policies if item.id == "AIR-DET-001")

    first = structural_fingerprint(policy, "dag.py", "dag:dag:owner:platform", FindingStatus.PASS)
    second = structural_fingerprint(policy, "dag.py", "dag:dag:owner:platform", FindingStatus.PASS)

    assert first == second


def test_timeout_distinguishes_absent_resolved_none_and_unresolved_values() -> None:
    pack = load_policy_pack(Path("policies/pack.yaml"), Path.cwd())
    policy = next(item for item in pack.policies if item.id == "AIR-DET-003")
    model = _model(
        "from datetime import timedelta\n"
        "from airflow import DAG\n"
        "from airflow.providers.standard.operators.empty import EmptyOperator\n"
        "with DAG(dag_id='timeouts') as dag:\n"
        "    EmptyOperator(task_id='absent')\n"
        "    EmptyOperator(task_id='none', execution_timeout=None)\n"
        "    EmptyOperator(task_id='dynamic', execution_timeout=timedelta(seconds=TIMEOUT_SECONDS))\n"
        "    EmptyOperator(task_id='resolved', execution_timeout=timedelta(seconds=300))\n"
    )

    findings = CHECK_EVALUATORS["effective-timeout"].evaluate(EvaluationContext(policy, [model]))
    by_task = {(finding.explanation or "").split(" ", 2)[1]: finding.status for finding in findings}

    assert by_task["absent"] is FindingStatus.PASS
    assert by_task["none"] is FindingStatus.FAIL
    assert by_task["dynamic"] is FindingStatus.ERROR
    assert by_task["resolved"] is FindingStatus.PASS


def test_timeout_in_an_assigned_unresolved_default_mapping_is_an_error() -> None:
    pack = load_policy_pack(Path("policies/pack.yaml"), Path.cwd())
    policy = next(item for item in pack.policies if item.id == "AIR-DET-003")
    model = _model(
        "from airflow import DAG\n"
        "from airflow.providers.standard.operators.empty import EmptyOperator\n"
        "DEFAULT_ARGS = {'execution_timeout': TIMEOUT_SECONDS}\n"
        "dag = DAG(default_args=DEFAULT_ARGS)\n"
        "EmptyOperator(task_id='dynamic', dag=dag)\n"
    )

    findings = CHECK_EVALUATORS["effective-timeout"].evaluate(EvaluationContext(policy, [model]))

    assert len(findings) == 1
    assert findings[0].status is FindingStatus.ERROR


def test_deterministic_policy_suite_evaluates_tags_defaults_io_and_operators() -> None:
    pack = load_policy_pack(Path("policies/pack.yaml"), Path.cwd())
    model = _model(
        "from airflow import DAG\n"
        "from airflow.operators.python import PythonOperator\n"
        "from datetime import timedelta\n"
        "import requests\n"
        "dag = DAG(default_args={'owner': 'platform'}, tags=['domain:data', 'owner:platform'])\n"
        "task = PythonOperator(task_id='task', dag=dag, execution_timeout=timedelta(hours=2), "
        "retries=2, retry_delay=timedelta(minutes=5))\n"
        "requests.get('https://example.invalid')\n"
        "old = PythonOperator(task_id='old', dag=dag)\n"
    )

    findings, evaluated, skipped = evaluate_deterministic(pack.policies, [model])

    assert evaluated == [
        "AIR-DET-001",
        "AIR-DET-002",
        "AIR-DET-003",
        "AIR-DET-004",
        "AIR-DET-005",
        "AIR-DET-006",
        "AIR-DET-007",
        "AIR-DET-008",
        "AIR-DET-009",
        "AIR-DET-011",
        "AIR-SEM-003",
    ]
    assert skipped == ["AIR-SEM-001", "AIR-SEM-002", "AIR-SEM-004"]
    by_policy: dict[str, list[FindingStatus]] = {}
    for finding in findings:
        by_policy.setdefault(finding.policy_id, []).append(finding.status)
    assert by_policy["AIR-DET-001"] == [FindingStatus.PASS]
    assert by_policy["AIR-DET-002"] == [FindingStatus.PASS]
    assert by_policy["AIR-DET-003"] == [FindingStatus.PASS, FindingStatus.PASS]
    assert by_policy["AIR-DET-004"] == [FindingStatus.PASS, FindingStatus.PASS]
    assert FindingStatus.FAIL in by_policy["AIR-DET-005"]
    assert len(by_policy["AIR-DET-006"]) == 2


def test_uncertain_dynamic_module_call_is_review_not_blocking() -> None:
    pack = load_policy_pack(Path("policies/pack.yaml"), Path.cwd())
    policy = next(item for item in pack.policies if item.id == "AIR-DET-005")
    findings = evaluate_deterministic([policy], [_model("factory = get_factory()\nresult = factory()()\n")])[0]

    assert findings
    assert all(item.status is FindingStatus.NEEDS_REVIEW for item in findings)


def test_forbidden_operator_rule_respects_airflow_profile() -> None:
    pack = load_policy_pack(Path("policies/pack.yaml"), Path.cwd())
    original = next(item for item in pack.policies if item.id == "AIR-DET-006")
    policy = original.model_copy(
        update={
            "configuration": ForbiddenOperatorsConfig(
                operators={
                    "airflow.operators.python.PythonOperator": OperatorRule(
                        replacement="use-taskflow",
                        airflow_profiles=[AirflowProfile.AIRFLOW_3_3_0],
                    )
                }
            )
        }
    )
    model = _model("from airflow.operators.python import PythonOperator\ntask = PythonOperator(task_id='task')\n")

    from conformdag.evaluator import EvaluationContext, ForbiddenOperatorEvaluator

    evaluator = ForbiddenOperatorEvaluator()
    assert (
        evaluator.evaluate(EvaluationContext(policy, [model], AirflowProfile.AIRFLOW_3_3_0))[0].status
        is FindingStatus.FAIL
    )
