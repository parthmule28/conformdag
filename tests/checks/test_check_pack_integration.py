"""Check pack policy and repository scan integration tests."""

import textwrap
from collections.abc import Callable
from pathlib import Path

from analysis.check_pack_support import TASKFLOW_DAG
from analysis.check_pack_support import evaluate as _evaluate
from conformdag.models import (
    CatchupPolicyConfig,
    DynamicDagFactoryConfig,
    Finding,
    FindingStatus,
    ModuleScopeVariablesConfig,
    RemediationAction,
    ScanReport,
    SensitiveLoggingConfig,
    StartDateFreshnessConfig,
)
from conformdag.policy import load_policy_pack
from conformdag.scan import scan_repository

SECRETS_DAG = '''\
"""DAG with a hardcoded secret."""

from airflow.providers.standard.operators.bash import BashOperator

from airflow.sdk import DAG

DATABASE_PASSWORD = "hunter2"

with DAG(dag_id="secrets", schedule=None) as dag:
    task = BashOperator(task_id="t", bash_command="echo hi")
'''


DYNAMIC_DAG = '''\
"""Module-scope DAG factory loop."""

from airflow.sdk import DAG

for index in range(50):
    DAG(dag_id=f"generated_{index}", schedule=None)
'''


def scan_source(source: str, *, dag_retries: int | None = None, root: Path) -> ScanReport:
    """Scan one source string inside a repository built by ``build_repository``."""
    violations = root / "dags/violations.py"
    if violations.is_file():
        violations.unlink()
    if dag_retries is not None:
        source = (
            "from airflow.decorators import task\n"
            "from airflow import DAG\n"
            "\n"
            f"with DAG(dag_id='scan_source', default_args={{'retries': {dag_retries}}}):\n"
            f"{textwrap.indent(source, '    ')}"
        )
    (root / "dags/scan_source.py").write_text(source, encoding="utf-8")
    return scan_repository(root, root / "policies/pack.yaml")


def retry_finding(report: ScanReport) -> Finding:
    return next(finding for finding in report.findings if finding.policy_id == "AIR-DET-004")


def test_taskflow_retry_bounds_are_enforced(build_repository: Callable[[Path], Path], tmp_path: Path) -> None:
    root = build_repository(tmp_path)
    source = root / "dags" / "taskflow.py"
    source.write_text(TASKFLOW_DAG, encoding="utf-8")

    report = scan_repository(root, root / "policies/pack.yaml")

    retry_findings = [
        finding
        for finding in report.findings
        if finding.policy_id == "AIR-DET-004" and finding.status == FindingStatus.FAIL
    ]
    assert retry_findings, "retry-bounds must catch TaskFlow retries=99"
    fix = retry_findings[0].fix
    assert fix is not None and fix.action == RemediationAction.SET_KWARG


def test_unresolved_taskflow_retries_do_not_mask_dag_defaults(
    build_repository: Callable[[Path], Path], tmp_path: Path
) -> None:
    report = scan_source(
        "@task(retries=RETRIES)\ndef work(): ...\n",
        dag_retries=5,
        root=build_repository(tmp_path),
    )

    assert retry_finding(report).status is FindingStatus.ERROR


def test_unresolved_operator_retries_do_not_silently_pass(
    build_repository: Callable[[Path], Path], tmp_path: Path
) -> None:
    report = scan_source(
        "from airflow.providers.standard.operators.empty import EmptyOperator\n"
        "task = EmptyOperator(task_id='t', retries=UNKNOWN_RETRIES)\n",
        dag_retries=3,
        root=build_repository(tmp_path),
    )

    assert retry_finding(report).status is FindingStatus.ERROR


def test_missing_start_date_fails_the_dag() -> None:
    findings, _ = _evaluate(StartDateFreshnessConfig(), "start-date-freshness", SECRETS_DAG)

    assert len(findings) == 1
    assert findings[0].status is FindingStatus.FAIL
    assert "start_date" in (findings[0].explanation or "")


def test_dynamic_datetime_start_date_does_not_crash() -> None:
    source = (
        "from datetime import datetime\n"
        "YEAR = 2020\n"
        "from airflow.sdk import DAG\n"
        "\n"
        "with DAG(dag_id='dynamic', start_date=datetime(YEAR, 1, 1)) as dag:\n"
        "    pass\n"
    )

    findings, _ = _evaluate(StartDateFreshnessConfig(), "start-date-freshness", source)

    assert len(findings) == 1
    assert findings[0].status is FindingStatus.FAIL


def test_start_date_freshness_catches_stale_and_naive_dates() -> None:
    findings, _ = _evaluate(StartDateFreshnessConfig(), "start-date-freshness", TASKFLOW_DAG)

    assert len(findings) == 1
    explanation = findings[0].explanation or ""
    assert "2023-01-01" in explanation
    assert findings[0].fix is not None
    assert findings[0].fix.action == RemediationAction.MANUAL


def test_catchup_policy_catches_enabled_catchup() -> None:
    findings, _ = _evaluate(CatchupPolicyConfig(), "catchup-policy", TASKFLOW_DAG)

    assert len(findings) == 1
    fix = findings[0].fix
    assert fix is not None
    assert fix.action == RemediationAction.SET_KWARG
    assert fix.kwarg == "catchup"
    assert fix.value == "False"


def test_module_scope_variables_catches_variable_get() -> None:
    findings, _ = _evaluate(
        ModuleScopeVariablesConfig(patterns=["Variable.get"]),
        "module-scope-variables",
        'from airflow.sdk import Variable\nTOKEN = Variable.get("t")\n',
    )

    assert len(findings) == 1
    assert findings[0].fix is not None
    assert findings[0].fix.action == RemediationAction.MOVE_STATEMENT


def test_sensitive_logging_catches_hardcoded_secrets() -> None:
    findings, _ = _evaluate(
        SensitiveLoggingConfig(),
        "sensitive-logging",
        'PASSWORD = "hunter2"\nGREETING = "hello"\n',
    )

    assert len(findings) == 1
    assert "PASSWORD" in (findings[0].explanation or "")


def test_sensitive_logging_custom_patterns_remain_policy_specific() -> None:
    findings, _ = _evaluate(
        SensitiveLoggingConfig(secret_patterns=["vault_marker"]),
        "sensitive-logging",
        'VAULT_MARKER_VALUE = "c15-test-policy-pattern-value"\n',
    )

    assert len(findings) == 1
    assert "VAULT_MARKER_VALUE" in (findings[0].explanation or "")


def test_dynamic_dag_factory_catches_loop_generated_dags() -> None:
    findings, _ = _evaluate(DynamicDagFactoryConfig(), "dynamic-dag-factory", DYNAMIC_DAG)

    assert len(findings) == 1
    assert findings[0].fix is not None
    assert findings[0].fix.action == RemediationAction.MANUAL


def test_allow_catchup_config_suppresses_findings() -> None:
    findings, _ = _evaluate(CatchupPolicyConfig(allow_catchup=True), "catchup-policy", TASKFLOW_DAG)

    assert findings == []


def test_new_checks_flow_through_the_full_scan(build_repository: Callable[[Path], Path], tmp_path: Path) -> None:
    root = build_repository(tmp_path)
    source = root / "dags" / "taskflow.py"
    source.write_text(TASKFLOW_DAG, encoding="utf-8")

    report = scan_repository(root, root / "policies/pack.yaml")

    flagged_policies = {
        finding.policy_id
        for finding in report.findings
        if finding.status == FindingStatus.FAIL and not finding.suppressed
    }
    assert "AIR-DET-001" in flagged_policies
    assert report.complete


def test_org_pack_includes_the_new_check_kinds() -> None:
    pack = load_policy_pack(Path("policies/pack.yaml"), Path("."))
    kinds = {policy.configuration.kind for policy in pack.policies}
    required_kinds = {
        "start-date-freshness",
        "catchup-policy",
        "module-scope-variables",
        "dynamic-dag-factory",
    }

    assert required_kinds <= kinds
    for policy in pack.policies:
        if policy.configuration.kind in required_kinds:
            assert policy.status.value == "ACTIVE"
