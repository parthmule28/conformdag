"""Fix engine tests: payloads, codemods, the verification loop, and the CLI."""

import ast
from collections.abc import Callable
from pathlib import Path
from runpy import run_path
from typing import Literal, cast

import pytest
from typer.testing import CliRunner

from conformdag.analysis import SourceFile, SourceModel, analyze_source
from conformdag.checks.registry import (
    AUTOFIX_KINDS as CATALOG_AUTOFIX_KINDS,
)
from conformdag.checks.registry import (
    MANUAL_KINDS as CATALOG_MANUAL_KINDS,
)
from conformdag.checks.registry import (
    PROPOSED_ONLY_KINDS as CATALOG_PROPOSED_ONLY_KINDS,
)
from conformdag.cli import app
from conformdag.evaluator import CHECK_EVALUATORS, EvaluationContext
from conformdag.fixing import run_fix
from conformdag.fixing.codemods import (
    AUTOFIX_KINDS,
    MANUAL_KINDS,
    PROPOSED_ONLY_KINDS,
    CodemodRefusal,
    fix_move_statement,
    fix_owner,
    fix_retry_bounds,
    fix_tags,
    generate_spans,
    timedelta_import_span,
)
from conformdag.fixing.specs import EditSpan, apply_spans
from conformdag.models import (
    AirflowProfile,
    EnforcementConfig,
    EnforcementType,
    ExecutionTimeoutConfig,
    Finding,
    FindingLocation,
    FindingStatus,
    LifecycleStatus,
    Ownership,
    Policy,
    PolicyConfiguration,
    PolicySource,
    RemediationAction,
    RemediationPayload,
    RemediationTarget,
    RequiredOwnerConfig,
    RequiredTagsConfig,
    RetryBoundsConfig,
    RunIssue,
    ScanReport,
    Severity,
)
from conformdag.scan import scan_repository

# Pytest also loads a platform conftest, so resolve the root test data by filename.
VIOLATIONS_PY = cast("str", run_path(str(Path(__file__).with_name("conftest.py")))["VIOLATIONS_PY"])


def test_fixability_matrix_is_explicit_for_every_known_kind() -> None:
    assert AUTOFIX_KINDS is CATALOG_AUTOFIX_KINDS
    assert PROPOSED_ONLY_KINDS is CATALOG_PROPOSED_ONLY_KINDS
    assert MANUAL_KINDS is CATALOG_MANUAL_KINDS
    assert (
        frozenset({"required-owner", "required-tags", "execution-timeout", "retry-bounds", "catchup-policy"})
        == AUTOFIX_KINDS
    )
    assert frozenset({"top-level-io"}) == PROPOSED_ONLY_KINDS
    assert (
        frozenset(
            {
                "forbidden-operators",
                "idempotence",
                "orchestration-boundary",
                "sensitive-logging",
                "approved-abstractions",
                "ruff-air",
                "start-date-freshness",
                "module-scope-variables",
                "dynamic-dag-factory",
            }
        )
        == MANUAL_KINDS
    )
    assert not AUTOFIX_KINDS & PROPOSED_ONLY_KINDS
    assert not AUTOFIX_KINDS & MANUAL_KINDS
    assert "forbidden-operators" in MANUAL_KINDS
    assert "top-level-io" in PROPOSED_ONLY_KINDS
    assert "operator-allow-list" not in MANUAL_KINDS
    assert "module-scope-io" not in PROPOSED_ONLY_KINDS


def test_catchup_policy_codemod_replaces_catchup_kwarg() -> None:
    source = "from airflow import DAG\ndag = DAG(dag_id='x', catchup=True)\n"
    payload = RemediationPayload(
        fix_kind="catchup-policy",
        action=RemediationAction.SET_KWARG,
        kwarg="catchup",
        target=RemediationTarget(line=2, column=0, enclosing="dag", node="dag-call"),
        value="False",
    )

    generated = generate_spans(source, payload)

    assert generated is not None
    spans, needs_import = generated
    assert len(spans) == 1
    assert needs_import is False
    updated = apply_spans(source, spans)
    assert "catchup=False" in updated
    assert "catchup=True" not in updated


def test_findings_carry_remediation_payloads(build_repository: Callable[[Path], Path], tmp_path: Path) -> None:
    root = build_repository(tmp_path)

    report = scan_repository(root, root / "policies/pack.yaml")

    payloads = {
        finding.policy_id: finding.fix
        for finding in report.findings
        if finding.fix is not None and finding.status.value == "FAIL"
    }
    owner = payloads["AIR-DET-001"]
    assert owner.action is RemediationAction.ADD_OWNER
    assert owner.kwarg == "default_args"
    assert owner.value == "analytics"
    assert owner.target is not None and owner.target.node == "dag-call"
    tags = payloads["AIR-DET-002"]
    assert tags.action is RemediationAction.ADD_TAGS
    assert tags.value == '["domain:analytics", "owner"]'
    timeout = payloads["AIR-DET-003"]
    assert timeout.action is RemediationAction.SET_KWARG
    assert timeout.kwarg == "execution_timeout"
    assert timeout.value == "86400"
    retry = payloads["AIR-DET-004"]
    assert retry.action is RemediationAction.SET_KWARG
    assert retry.kwarg == "retries"
    assert retry.value == "5"


def test_dry_run_writes_nothing_and_prints_verified_diff(
    build_repository: Callable[[Path], Path], tmp_path: Path
) -> None:
    root = build_repository(tmp_path)
    before = (root / "dags/violations.py").read_text(encoding="utf-8")

    outcome = run_fix(root, root / "policies/pack.yaml")

    assert (root / "dags/violations.py").read_text(encoding="utf-8") == before
    assert len(outcome.patches) == 1
    patch = outcome.patches[0]
    assert patch.path == "dags/violations.py"
    assert "-        retries=9," in patch.diff
    assert "+        retries=5," in patch.diff
    assert 'default_args={"owner": "analytics"}' in patch.updated
    assert "timedelta(seconds=86400)" in patch.updated
    assert 'tags=["domain:analytics", "owner:analytics"]' in patch.updated
    assert outcome.clean
    assert outcome.verification_report is not None
    residual_policies = [
        finding.policy_id for finding in outcome.verification_report.findings if finding.status.value == "FAIL"
    ]
    assert residual_policies == ["AIR-DET-007"]


def test_apply_writes_verified_patches_and_rescan_is_clean(
    build_repository: Callable[[Path], Path], tmp_path: Path
) -> None:
    root = build_repository(tmp_path)

    outcome = run_fix(root, root / "policies/pack.yaml", apply=True)

    assert outcome.applied_files == ["dags/violations.py"]
    updated = (root / "dags/violations.py").read_text(encoding="utf-8")
    assert 'default_args={"owner": "analytics"}' in updated
    assert "retries=5" in updated
    report = scan_repository(root, root / "policies/pack.yaml")
    failing = {finding.policy_id for finding in report.findings if finding.status.value == "FAIL"}
    assert not failing & {"AIR-DET-001", "AIR-DET-003", "AIR-DET-004"}


def test_codemods_are_byte_identical_across_runs(build_repository: Callable[[Path], Path], tmp_path: Path) -> None:
    first = build_repository(tmp_path / "first")
    second = build_repository(tmp_path / "second")

    first_outcome = run_fix(first, first / "policies/pack.yaml")
    second_outcome = run_fix(second, second / "policies/pack.yaml")
    assert [patch.diff for patch in first_outcome.patches] == [patch.diff for patch in second_outcome.patches]


def test_forbidden_operators_are_reported_not_fixable(build_repository: Callable[[Path], Path], tmp_path: Path) -> None:
    root = build_repository(tmp_path)
    (root / "dags/forbidden.py").write_text(
        "from airflow.operators.python import PythonOperator\n"
        "\n"
        "with DAG(dag_id='forbidden', schedule=None) as dag:\n"
        "    task = PythonOperator(task_id='task', python_callable=lambda: None)\n",
        encoding="utf-8",
    )

    outcome = run_fix(root, root / "policies/pack.yaml")

    manual = [item for item in outcome.not_fixable if item.policy_id == "AIR-DET-006"]
    assert len(manual) == 1
    assert manual[0].fix_kind == "forbidden-operators"
    assert manual[0].reason == "not auto-fixable; apply the replacement guidance"


def test_proposed_move_is_never_applied(build_repository: Callable[[Path], Path], tmp_path: Path) -> None:
    root = build_repository(tmp_path)
    (root / "dags/module_io.py").write_text(
        "import boto3\n"
        "from airflow.sdk import DAG\n"
        "from airflow.providers.standard.operators.python import PythonOperator\n"
        "\n"
        "CLIENT = boto3.client('s3')\n"
        "\n"
        "\n"
        "def _fetch():\n"
        "    return CLIENT.get_object(Bucket='x', Key='y')\n"
        "\n"
        "\n"
        "with DAG(dag_id='module_io', schedule=None) as dag:\n"
        "    fetch = PythonOperator(task_id='fetch', python_callable=_fetch)\n",
        encoding="utf-8",
    )

    outcome = run_fix(root, root / "policies/pack.yaml", apply=True)

    assert [move.path for move in outcome.proposed_moves] == ["dags/module_io.py"]
    assert outcome.proposed_moves[0].policy_id == "AIR-DET-005"
    updated = (root / "dags/module_io.py").read_text(encoding="utf-8")
    assert "CLIENT = boto3.client('s3')" in updated
    ast.parse(updated)


def test_proposed_move_requires_following_task_function(
    build_repository: Callable[[Path], Path], tmp_path: Path
) -> None:
    root = build_repository(tmp_path)
    (root / "dags/no_helper.py").write_text(
        "import boto3\n"
        "from airflow.sdk import DAG\n"
        "\n"
        "CLIENT = boto3.client('s3')\n"
        "\n"
        "with DAG(dag_id='no_helper', schedule=None) as dag:\n"
        "    pass\n",
        encoding="utf-8",
    )

    outcome = run_fix(root, root / "policies/pack.yaml")

    assert outcome.proposed_moves == []
    assert any(item.policy_id == "AIR-DET-005" and item.path == "dags/no_helper.py" for item in outcome.not_fixable)


def test_timedelta_import_is_inserted_when_missing(build_repository: Callable[[Path], Path], tmp_path: Path) -> None:
    root = build_repository(tmp_path)
    source = root / "dags/violations.py"
    source.write_text(VIOLATIONS_PY, encoding="utf-8")

    outcome = run_fix(root, root / "policies/pack.yaml", apply=True)

    updated = source.read_text(encoding="utf-8")
    assert "from datetime import timedelta\n" in updated
    assert "timedelta(seconds=86400)" in updated
    ast.parse(updated)
    assert outcome.clean


def test_report_schema_stays_backward_compatible(build_repository: Callable[[Path], Path], tmp_path: Path) -> None:
    root = build_repository(tmp_path)
    report = scan_repository(root, root / "policies/pack.yaml")
    legacy_payload = report.model_dump(mode="json")
    for finding in legacy_payload["findings"]:
        finding.pop("fix", None)
    legacy_payload["report_version"] = "1"

    legacy = ScanReport.model_validate(legacy_payload)

    assert legacy.report_version == "1"
    assert all(finding.fix is None for finding in legacy.findings)
    assert ScanReport.model_validate(report.model_dump(mode="json")).report_version == "2"


def test_cli_fix_dry_run_keeps_sources_intact(build_repository: Callable[[Path], Path], tmp_path: Path) -> None:
    root = build_repository(tmp_path)

    result = CliRunner().invoke(
        app,
        ["fix", "--path", str(root), "--policy-pack", str(root / "policies/pack.yaml")],
    )

    assert result.exit_code == 0
    assert "fix dry-run: 1 verified patch(es)" in result.stderr
    assert "--- a/dags/violations.py" in result.stdout
    assert 'default_args={"owner": "analytics"}' in result.stdout


def test_cli_fix_apply_writes_and_exits_zero_when_clean(
    build_repository: Callable[[Path], Path], tmp_path: Path
) -> None:
    root = build_repository(tmp_path)

    result = CliRunner().invoke(
        app,
        [
            "fix",
            "--path",
            str(root),
            "--policy-pack",
            str(root / "policies/pack.yaml"),
            "--apply",
        ],
    )

    assert result.exit_code == 0
    assert "applied: dags/violations.py" in result.stderr
    assert 'default_args={"owner": "analytics"}' in (root / "dags/violations.py").read_text(encoding="utf-8")


def _policy(config: PolicyConfiguration, check: str, policy_id: str = "AIR-TST-001") -> Policy:
    return Policy(
        id=policy_id,
        title="Test policy",
        version="1.0.0",
        status=LifecycleStatus.ACTIVE,
        severity=Severity.HIGH,
        airflow_profiles=[AirflowProfile.AIRFLOW_3_3_0],
        ownership=Ownership(owner="platform"),
        source=PolicySource(
            document=Path("standards/dags.md"),
            section="Standards",
            content_hash="a" * 64,
        ),
        invariant="Test invariant.",
        enforcement=EnforcementConfig(type=EnforcementType.DETERMINISTIC, deterministic_checks=[check]),
        configuration=config,
    )


def _model(source: str) -> SourceModel:
    source_file = SourceFile(
        path=Path("dags/unit.py"),
        relative_path="dags/unit.py",
        content=source,
        content_hash="0" * 64,
    )
    model, issue = analyze_source(source_file)
    assert issue is None
    return cast(SourceModel, model)


def _single_finding(config: PolicyConfiguration, check: str, source: str) -> RemediationPayload | None:
    policy = _policy(config, check)
    context = EvaluationContext(policy, [_model(source)])
    findings = CHECK_EVALUATORS[check].evaluate(context)
    failing = [finding for finding in findings if finding.status.value == "FAIL"]
    assert failing, "expected a FAIL finding"
    return failing[0].fix


OWNER_SOURCE = "from airflow import DAG\ndag = DAG(dag_id='x')\n"
TAGS_SOURCE = "from airflow import DAG\ndag = DAG(dag_id='x', tags=['a'])\n"
TIMEOUT_SOURCE = (
    "from airflow import DAG\n"
    "from airflow.providers.standard.operators.empty import EmptyOperator\n"
    "with DAG(dag_id='x') as dag:\n"
    "    task = EmptyOperator(task_id='t', execution_timeout=60)\n"
)


def test_owner_payload_is_manual_without_allowed_values() -> None:
    payload = _single_finding(RequiredOwnerConfig(), "effective-owner", OWNER_SOURCE)

    assert payload is not None and payload.action is RemediationAction.MANUAL
    assert payload.hint is not None and "no allowed values" in payload.hint


def test_owner_payload_is_manual_with_pattern_only() -> None:
    payload = _single_finding(RequiredOwnerConfig(allowed_pattern="team-[a-z]+"), "effective-owner", OWNER_SOURCE)

    assert payload is not None and payload.action is RemediationAction.MANUAL
    assert payload.hint is not None and "pattern" in payload.hint


def test_owner_payload_sets_existing_owner() -> None:
    source = "from airflow import DAG\ndag = DAG(dag_id='x', owner='unknown')\n"
    payload = _single_finding(RequiredOwnerConfig(allowed_values=["platform"]), "effective-owner", source)

    assert payload is not None and payload.action is RemediationAction.SET_KWARG
    assert payload.value == "platform"
    spans = fix_owner(source, payload)
    assert spans is not None
    assert apply_spans(source, spans) == (
        'from airflow import DAG\ndag = DAG(dag_id=\'x\', default_args={"owner": "platform"})\n'
    )


@pytest.mark.parametrize(
    ("arguments", "value"),
    [
        ("owner='platform'", "platform"),
        ("owner='nobody'", "analytics"),
        ("owner=TEAM", "analytics"),
        ("owner='platform', default_args={'owner': 'analytics'}", "platform"),
        ("owner='nobody', default_args={'owner': 'platform'}", "platform"),
    ],
)
def test_owner_payload_keeps_an_approved_owner_the_source_already_names(arguments: str, value: str) -> None:
    payload = _single_finding(
        RequiredOwnerConfig(allowed_values=["analytics", "platform"]),
        "effective-owner",
        f"from airflow import DAG\ndag = DAG('x', {arguments})\n",
    )

    assert payload is not None and payload.action is RemediationAction.SET_KWARG
    assert payload.kwarg == "default_args"
    assert payload.value == value
    assert payload.hint == f'sets "owner": "{value}" in the default_args of this DAG and removes DAG(owner=...)'


def test_owner_payload_keeps_an_argument_that_matches_the_pattern() -> None:
    config = RequiredOwnerConfig(allowed_pattern="team-[a-z]+")

    matching = _single_finding(config, "effective-owner", "from airflow import DAG\nDAG('x', owner='team-data')\n")
    other = _single_finding(config, "effective-owner", "from airflow import DAG\nDAG('x', owner='nobody')\n")

    assert matching is not None and matching.value == "team-data"
    assert other is not None and other.action is RemediationAction.MANUAL
    assert other.hint is not None and "move a compliant owner into default_args" in other.hint


def test_tags_payload_is_manual_for_disallowed_values() -> None:
    payload = _single_finding(
        RequiredTagsConfig(required_keys=["domain"], allowed_values={"domain": ["data"]}),
        "tags",
        "from airflow import DAG\ndag = DAG(dag_id='x', tags=['domain:nope'])\n",
    )

    assert payload is not None and payload.action is RemediationAction.MANUAL


def test_timeout_payload_is_manual_without_bounds() -> None:
    source = (
        "from airflow import DAG\n"
        "from airflow.providers.standard.operators.empty import EmptyOperator\n"
        "with DAG(dag_id='x') as dag:\n"
        "    task = EmptyOperator(task_id='t')\n"
    )
    payload = _single_finding(ExecutionTimeoutConfig(), "effective-timeout", source)

    assert payload is not None and payload.action is RemediationAction.MANUAL


def test_timeout_payload_clamps_to_max() -> None:
    payload = _single_finding(
        ExecutionTimeoutConfig(min_seconds=1, max_seconds=30), "effective-timeout", TIMEOUT_SOURCE
    )

    assert payload is not None and payload.action is RemediationAction.SET_KWARG
    assert payload.value == "30"


def test_retry_payload_is_manual_for_non_numeric_retries() -> None:
    source = (
        "from airflow import DAG\n"
        "from airflow.providers.standard.operators.empty import EmptyOperator\n"
        "with DAG(dag_id='x') as dag:\n"
        "    task = EmptyOperator(task_id='t', retries='many')\n"
    )
    payload = _single_finding(RetryBoundsConfig(max_retries=5), "retry-bounds", source)

    assert payload is not None and payload.action is RemediationAction.MANUAL


def test_retry_payload_clamps_delay_only() -> None:
    source = (
        "from datetime import timedelta\n"
        "from airflow import DAG\n"
        "from airflow.providers.standard.operators.empty import EmptyOperator\n"
        "with DAG(dag_id='x') as dag:\n"
        "    task = EmptyOperator(task_id='t', retries=2, retry_delay=timedelta(seconds=7200))\n"
    )
    payload = _single_finding(RetryBoundsConfig(max_retries=5, max_delay_seconds=3600), "retry-bounds", source)

    assert payload is not None
    assert payload.action is RemediationAction.SET_KWARG
    assert payload.kwarg == "retry_delay"
    assert payload.value == "3600"
    spans = fix_retry_bounds(source, payload)
    assert spans is not None


def test_retry_payload_adds_missing_retries_when_zero_forbidden() -> None:
    source = (
        "from airflow import DAG\n"
        "from airflow.providers.standard.operators.empty import EmptyOperator\n"
        "with DAG(dag_id='x') as dag:\n"
        "    task = EmptyOperator(task_id='t')\n"
    )
    payload = _single_finding(RetryBoundsConfig(max_retries=5, allow_zero_retries=False), "retry-bounds", source)

    assert payload is not None
    assert payload.action is RemediationAction.ADD_KWARG
    assert payload.kwarg == "retries"
    assert payload.value == "1"


TASKFLOW_RETRY_SOURCE = '''\
"""TaskFlow DAG with a retry violation."""

from datetime import timedelta

from airflow.sdk import DAG, task

with DAG(dag_id="taskflow_retry", schedule=None) as dag:

    @task(retries=99)
    def extract():
        return 1
'''


def test_taskflow_retry_autofix_round_trip(
    build_repository: Callable[[Path], Path],
    tmp_path: Path,
) -> None:
    root = build_repository(tmp_path)
    (root / "dags/violations.py").unlink()
    source = root / "dags/taskflow.py"
    source.write_text(TASKFLOW_RETRY_SOURCE, encoding="utf-8")

    report = scan_repository(root, root / "policies/pack.yaml")
    finding = next(
        item for item in report.findings if item.policy_id == "AIR-DET-004" and item.status is FindingStatus.FAIL
    )
    assert finding.fix is not None
    assert finding.fix.action is RemediationAction.SET_KWARG
    from conformdag.fixing import engine as engine_module

    is_autofix_target = cast("Callable[[Finding], bool]", engine_module.__dict__["_is_autofix_target"])
    assert is_autofix_target(finding)

    generated = generate_spans(TASKFLOW_RETRY_SOURCE, finding.fix)
    assert generated is not None
    spans, needs_import = generated
    assert needs_import is False
    updated = apply_spans(TASKFLOW_RETRY_SOURCE, spans)
    assert "retries=5" in updated
    assert "retries=99" not in updated
    assert "def extract():" in updated
    assert "return 1" in updated
    ast.parse(updated)

    outcome = run_fix(root, root / "policies/pack.yaml", apply=True)

    assert outcome.applied_files == ["dags/taskflow.py"]
    assert "retries=5" in source.read_text(encoding="utf-8")
    final = scan_repository(root, root / "policies/pack.yaml")
    residual_retries = [
        item for item in final.findings if item.policy_id == "AIR-DET-004" and item.status is FindingStatus.FAIL
    ]
    assert residual_retries == []


def test_owner_codemod_returns_none_without_dag_call() -> None:
    payload = RemediationPayload(
        fix_kind="required-owner",
        action=RemediationAction.ADD_OWNER,
        kwarg="owner",
        value="platform",
        target=None,
    )

    assert fix_owner("x = 1\n", payload) is None
    assert fix_owner("x = 1\n", payload.model_copy(update={"value": None})) is None


def _owner_payload(value: str = "platform") -> RemediationPayload:
    return RemediationPayload(
        fix_kind="required-owner",
        action=RemediationAction.ADD_OWNER,
        kwarg="default_args",
        value=value,
        target=RemediationTarget(line=2, column=0, enclosing="dag", node="dag-call"),
    )


def _with_owner(body: str, value: str = "platform") -> str:
    source = f"from airflow import DAG\n{body}\n"
    line = next(number for number, text in enumerate(source.split("\n"), 1) if "DAG(" in text)
    payload = _owner_payload(value).model_copy(
        update={"target": RemediationTarget(line=line, column=0, enclosing="dag", node="dag-call")}
    )
    spans = fix_owner(source, payload)
    assert spans is not None
    updated = apply_spans(source, spans)
    ast.parse(updated)
    return updated.removeprefix("from airflow import DAG\n").removesuffix("\n")


@pytest.mark.parametrize("value", ['bad"owner', "back\\slash", "two\nlines", "line\u2028separator", "Équipe 数据"])
def test_owner_codemod_writes_a_double_quoted_literal_for_any_value(value: str) -> None:
    updated = _with_owner("dag = DAG('x')", value)

    call = cast("ast.Call", cast("ast.Assign", ast.parse(updated).body[0]).value)
    assert ast.literal_eval(call.keywords[0].value) == {"owner": value}
    assert updated.startswith("""dag = DAG('x', default_args={"owner": \"""")
    assert updated.isprintable()


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            "dag = DAG('x', owner='a', catchup=False)",
            """dag = DAG('x', default_args={"owner": "platform"}, catchup=False)""",
        ),
        (
            "dag = DAG('x', owner='a', default_args={'retries': 1})",
            """dag = DAG('x', default_args={'retries': 1, "owner": "platform"})""",
        ),
        (
            "dag = DAG('x', default_args={'owner': 'platform'}, owner='a', catchup=False)",
            "dag = DAG('x', default_args={'owner': 'platform'}, catchup=False)",
        ),
        (
            "dag = DAG('x', default_args={'owner': 'platform'}, owner='a',)",
            "dag = DAG('x', default_args={'owner': 'platform'},)",
        ),
        (
            "dag = DAG(\n    'x',\n    default_args={},\n    owner='a',  # team\n)",
            """dag = DAG(\n    'x',\n    default_args={"owner": "platform"},\n    # team\n)""",
        ),
        (
            "dag = DAG(\n    'x',\n    default_args={'owner': ('b')},\n    owner='a'\n)",
            """dag = DAG(\n    'x',\n    default_args={'owner': ("platform")},\n\n)""",
        ),
        (
            "ARGS = {}\ndag = DAG('x', default_args=ARGS, owner='a')",
            """ARGS = {"owner": "platform"}\ndag = DAG('x', default_args=ARGS)""",
        ),
    ],
)
def test_owner_codemod_moves_the_dag_argument_into_default_args(body: str, expected: str) -> None:
    assert _with_owner(body) == expected


def test_owner_codemod_replaces_the_right_text_after_non_ascii_text_on_the_line() -> None:
    body = "dag = DAG('é数据', default_args={'é数据': 'é', 'owner': 'a'}, owner='é数据', catchup=False)"

    assert _with_owner(body) == "dag = DAG('é数据', default_args={'é数据': 'é', 'owner': \"platform\"}, catchup=False)"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            "dag = DAG(\n    'x',\n    schedule=None,  # by hand\n)",
            """dag = DAG(\n    'x',\n    schedule=None,  # by hand\n    default_args={"owner": "platform"})""",
        ),
        (
            "dag = DAG(\n    'x',\n    default_args={\n        'retries': 2  # transient\n    },\n)",
            """dag = DAG(\n    'x',\n    default_args={\n        'retries': 2,  # transient\n"""
            """        "owner": "platform"},\n)""",
        ),
        (
            "dag = DAG('x', schedule=None,  # by hand\n)",
            """dag = DAG('x', schedule=None,  # by hand\n    default_args={"owner": "platform"})""",
        ),
    ],
)
def test_owner_codemod_keeps_a_trailing_comment_beside_its_value(body: str, expected: str) -> None:
    assert _with_owner(body) == expected


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("dag = DAG('x', owner=TEAM)", r"DAG\(owner=\.\.\.\) is computed"),
        ("dag = DAG('x', default_args={'owner': TEAM})", r'default_args\["owner"\] is computed'),
        ("dag = DAG('x', default_args={'owner': 'a', **BASE})", 'after "owner"'),
        ("dag = DAG('x', default_args=None)", "not a dict literal"),
        ("ARGS: dict = {}\ndag = DAG('x', default_args=ARGS)", "not one plain dict literal"),
        ("ARGS = {}\nARGS = {}\ndag = DAG('x', default_args=ARGS)", "not one plain dict literal"),
        ("from shared import ARGS\ndag = DAG('x', default_args=ARGS)", "not one plain dict literal"),
        ("ARGS = {}\nfrom shared import *\ndag = DAG('x', default_args=ARGS)", "not one plain dict literal"),
        ("ARGS = {}\ndef f(ARGS): pass\ndag = DAG('x', default_args=ARGS)", "not one plain dict literal"),
        ("ARGS = {}\ndef f():\n    global ARGS\ndag = DAG('x', default_args=ARGS)", "not one plain dict literal"),
        (
            "ARGS = {}\nmatch x:\n    case {**ARGS}: pass\ndag = DAG('x', default_args=ARGS)",
            "not one plain dict literal",
        ),
        ("ARGS = {**BASE}\ndag = DAG('x', default_args=ARGS)", "the check cannot read its entries"),
    ],
)
def test_owner_codemod_refuses_what_it_cannot_edit_safely(body: str, reason: str) -> None:
    with pytest.raises(CodemodRefusal, match=reason):
        fix_owner(f"{body}\n", _owner_payload().model_copy(update={"target": None}))


def _fix_owner_of(body: str, dag_line: int, value: str) -> str:
    source = f"{body}\n"
    payload = _owner_payload(value).model_copy(
        update={"target": RemediationTarget(line=dag_line, column=0, enclosing=f"dag@{dag_line}", node="dag-call")}
    )
    spans = fix_owner(source, payload)
    assert spans is not None
    return apply_spans(source, spans).removesuffix("\n")


@pytest.mark.parametrize(
    "body",
    [
        "ARGS = {}\nDAG('x', default_args=ARGS)\nTaskGroup('g', default_args=ARGS)",
        "ARGS = {}\nDAG('x', default_args=ARGS)\nEmptyOperator(task_id='t', default_args=ARGS)",
    ],
)
def test_owner_codemod_refuses_a_name_that_something_other_than_a_dag_receives(body: str) -> None:
    with pytest.raises(CodemodRefusal, match="only DAG calls"):
        _fix_owner_of(body, 2, "platform")


@pytest.mark.parametrize(
    "body",
    [
        "ARGS = {'owner': 'platform'}\nDAG('a', default_args=ARGS)\nDAG('b', default_args=ARGS, owner='analytics')",
        "ARGS = {}\nDAG('a', default_args=ARGS)\nDAG('b', default_args=ARGS, owner='analytics')",
        "ARGS = {}\nDAG('a', default_args=ARGS, owner='platform')\nDAG('b', default_args=ARGS, owner='analytics')",
    ],
)
def test_owner_codemod_refuses_shared_default_args_when_the_dags_ask_for_different_owners(body: str) -> None:
    with pytest.raises(CodemodRefusal, match="do not ask for the same owner"):
        _fix_owner_of(body, 3, "analytics")


def test_owner_codemod_edits_shared_default_args_once_when_the_dags_agree() -> None:
    body = "ARGS = {}\nDAG('a', default_args=ARGS, owner='platform')\nDAG('b', default_args=ARGS, owner='platform')"

    first = _fix_owner_of(body, 2, "platform")
    second = _fix_owner_of(first, 3, "platform")

    assert second == "ARGS = {\"owner\": \"platform\"}\nDAG('a', default_args=ARGS)\nDAG('b', default_args=ARGS)"


def test_owner_codemod_removes_the_argument_without_touching_an_already_correct_shared_dict() -> None:
    body = "ARGS = {'owner': 'platform'}\nDAG('a', default_args=ARGS)\nDAG('b', default_args=ARGS, owner='bad')"

    assert _fix_owner_of(body, 3, "platform") == body.replace(", owner='bad'", "")


@pytest.mark.parametrize("body", ["DAGS = [DAG('a'), DAG('b')]", "a, b = DAG('a'), DAG('b')"])
def test_owner_codemod_refuses_when_two_dag_calls_match_the_finding(body: str) -> None:
    with pytest.raises(CodemodRefusal, match="more than one DAG call"):
        _fix_owner_of(body, 1, "platform")


@pytest.mark.parametrize(
    ("fix_kind", "kwarg", "value", "node"),
    [
        pytest.param("required-owner", "default_args", "platform", "dag-call", id="owner"),
        pytest.param("required-tags", "tags", '["x"]', "dag-call", id="tags"),
        pytest.param("catchup-policy", "catchup", "False", "dag-call", id="catchup"),
        pytest.param("execution-timeout", "execution_timeout", "60", "task-call", id="timeout"),
        pytest.param("retry-bounds", "retries", "5", "task-call", id="retries"),
    ],
)
def test_no_codemod_edits_a_call_that_is_not_on_the_reported_line(
    fix_kind: str, kwarg: str, value: str, node: Literal["dag-call", "task-call"]
) -> None:
    source = (
        "from airflow import DAG\n\nwith DAG('a', catchup=True):\n    BashOperator(task_id='t', retries=50)\n\n"
        "    @task(retries=50)\n    def flow():\n        pass\n"
    )
    payload = RemediationPayload(
        fix_kind=fix_kind,
        action=RemediationAction.ADD_OWNER if fix_kind == "required-owner" else RemediationAction.ADD_KWARG,
        kwarg=kwarg,
        value=value,
        target=RemediationTarget(line=2, enclosing="t" if node == "task-call" else "a", node=node),
    )

    assert generate_spans(source, payload) is None


def test_tags_codemod_extends_existing_list_and_rejects_non_list() -> None:
    source = "from airflow import DAG\ndag = DAG(dag_id='x', tags=['a'])\n"
    payload = RemediationPayload(
        fix_kind="required-tags",
        action=RemediationAction.ADD_TAGS,
        kwarg="tags",
        value='["b", "c"]',
    )

    spans = fix_tags(source, payload)
    assert spans is not None
    with pytest.raises(CodemodRefusal, match="not a list literal"):
        fix_tags("from airflow import DAG\ndag = DAG(dag_id='x', tags=TAGS)\n", payload)
    bad_value = fix_tags(source, payload.model_copy(update={"value": "not-json"}))
    assert bad_value is None


def test_tags_codemod_fills_empty_list() -> None:
    source = "from airflow import DAG\ndag = DAG(dag_id='x', tags=[])\n"
    payload = RemediationPayload(
        fix_kind="required-tags", action=RemediationAction.ADD_TAGS, kwarg="tags", value='["b"]'
    )

    spans = fix_tags(source, payload)

    assert spans is not None and len(spans) == 1


def test_timedelta_import_span_positions() -> None:
    with_import = "from datetime import timedelta\nx = 1\n"
    assert timedelta_import_span(with_import).start_line == 2
    docstring_only = '"""Doc."""\nx = 1\n'
    assert timedelta_import_span(docstring_only).start_line == 2
    shebang_only = "#!/usr/bin/env python\nx = 1\n"
    assert timedelta_import_span(shebang_only).start_line == 2
    plain = "x = 1\n"
    assert timedelta_import_span(plain).start_line == 1
    for source, line in (
        ('"""d"""\nfrom __future__ import annotations\nimport os\nx = 1\n', 4),
        ('"""d"""\nfrom a import b; X = 1\ny = 2\n', 3),
        ("from a import b; x = timedelta(1)\n", 1),
        ("X = 1\nimport os\nimport sys\n\nimport json\n", 6),
        ("import os\n\n\n@dag\ndef f():\n    pass\n", 2),
        ("@dag\ndef f():\n    pass\n", 1),
        ("# about x\nx = timedelta(1)\nimport os\n", 2),
    ):
        assert timedelta_import_span(source).start_line == line, source


def test_move_statement_handles_last_line_and_invalid_targets() -> None:
    source = "import boto3\n\nCLIENT = boto3.client('s3')\n\n\ndef _fetch():\n    return 1\n"
    payload = RemediationPayload(
        fix_kind="top-level-io",
        action=RemediationAction.MOVE_STATEMENT,
        target=None,
    )

    assert fix_move_statement(source, payload) is None
    positioned = RemediationPayload(
        fix_kind="top-level-io",
        action=RemediationAction.MOVE_STATEMENT,
        target=RemediationTarget(line=3, column=0, enclosing="boto3.client", node="statement"),
    )
    spans = fix_move_statement(source, positioned)
    assert spans is not None
    last_line = "import boto3\nCLIENT = boto3.client('s3')"
    assert fix_move_statement(last_line, positioned) is None


def test_generate_spans_returns_none_for_unknown_kind_and_failed_codemod() -> None:
    payload = RemediationPayload(fix_kind="no-such-kind", action=RemediationAction.ADD_KWARG, value="1")

    assert generate_spans("x = 1\n", payload) is None
    no_value = RemediationPayload(fix_kind="required-owner", action=RemediationAction.ADD_OWNER, kwarg="owner")
    assert generate_spans(OWNER_SOURCE, no_value) is None


def test_run_fix_returns_empty_outcome_for_clean_repository(
    build_repository: Callable[[Path], Path], tmp_path: Path
) -> None:
    root = build_repository(tmp_path)
    (root / "dags/violations.py").unlink()
    (root / "dags/clean.py").write_text(
        "from datetime import timedelta\n"
        "from airflow import DAG\n"
        "from airflow.providers.standard.operators.empty import EmptyOperator\n"
        "dag = DAG(dag_id='clean', default_args={'owner': 'platform'}, tags=['domain:data', 'owner'])\n"
        "task = EmptyOperator(\n"
        "    task_id='t', retries=2,\n"
        "    execution_timeout=timedelta(seconds=300), retry_delay=timedelta(seconds=60)\n"
        ")\n",
        encoding="utf-8",
    )

    outcome = run_fix(root, root / "policies/pack.yaml")

    assert outcome.patches == []
    assert outcome.residuals == []
    assert outcome.verification_report is None
    assert outcome.clean


def test_generation_failure_becomes_residual(build_repository: Callable[[Path], Path], tmp_path: Path) -> None:
    root = build_repository(tmp_path)
    (root / "dags/var_tags.py").write_text(
        "from airflow import DAG\nTAGS = ['a']\ndag = DAG(dag_id='var', tags=TAGS)\n",
        encoding="utf-8",
    )

    outcome = run_fix(root, root / "policies/pack.yaml")

    residual = next((item for item in outcome.residuals if item.path == "dags/var_tags.py"), None)
    assert residual is not None
    assert residual.fix_kind == "required-tags"
    assert residual.iterations == 1


def test_apply_spans_rejects_overlapping_and_out_of_range_edits() -> None:
    source = "alpha\nbeta\n"
    overlapping = [
        EditSpan(1, 0, 1, 5, "ALPHA"),
        EditSpan(1, 3, 1, 5, "HA"),
    ]
    with pytest.raises(ValueError, match="overlapping edit spans"):
        apply_spans(source, overlapping)
    out_of_range = [EditSpan(9, 0, 9, 0, "x")]
    with pytest.raises(ValueError, match="outside source"):
        apply_spans(source, out_of_range)


def test_patch_candidates_converts_overlapping_spans_into_residuals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from conformdag.fixing import engine as engine_module

    original = {"dags/a.py": "line one\nline two\n"}
    finding = Finding(
        policy_id="AIR-TST-001",
        policy_version="1.0.0",
        status=FindingStatus.FAIL,
        severity=Severity.HIGH,
        enforcement=EnforcementType.DETERMINISTIC,
        location=FindingLocation(file=Path("dags/a.py"), start_line=1),
        fingerprint="f" * 64,
        fix=RemediationPayload(
            fix_kind="x",
            action=RemediationAction.SET_KWARG,
            target=RemediationTarget(line=1, column=0, node="dag-call"),
            value="False",
        ),
    )

    def generate_overlapping_spans(_source: str, _payload: RemediationPayload) -> tuple[list[EditSpan], bool]:
        return (
            [
                EditSpan(1, 0, 1, 8, "replaced"),
                EditSpan(1, 3, 1, 4, "overlap"),
            ],
            False,
        )

    monkeypatch.setattr(engine_module, "generate_spans", generate_overlapping_spans)

    def import_span(_source: str) -> EditSpan:
        return EditSpan(1, 0, 1, 0, "")

    monkeypatch.setattr(engine_module, "timedelta_import_span", import_span)

    patch_candidates = cast(
        "Callable[[dict[str, str], dict[str, str], dict[str, list[Finding]]], tuple[dict[str, str], list[tuple[str, Finding, str]]]]",
        engine_module.__dict__["_patch_candidates"],
    )
    candidates, refusals = patch_candidates(original, {}, {"dags/a.py": [finding]})

    assert candidates == {}
    [(_, refused, reason)] = refusals
    assert refused.policy_id == "AIR-TST-001"
    assert "overlap" in reason


def test_patch_candidates_deduplicates_identical_spans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from conformdag.fixing import engine as engine_module

    original = {"dags/a.py": "from airflow import DAG\ndag = DAG()\n"}
    finding = Finding(
        policy_id="AIR-TST-001",
        policy_version="1.0.0",
        status=FindingStatus.FAIL,
        severity=Severity.HIGH,
        enforcement=EnforcementType.DETERMINISTIC,
        location=FindingLocation(file=Path("dags/a.py"), start_line=2),
        fingerprint="f" * 64,
        fix=RemediationPayload(
            fix_kind="x",
            action=RemediationAction.ADD_OWNER,
            target=RemediationTarget(line=2, column=0, enclosing="dag", node="dag-call"),
            value="platform",
        ),
    )
    span = EditSpan(2, 10, 2, 10, "owner='platform'")

    def generate_duplicate_spans(_source: str, _payload: RemediationPayload) -> tuple[list[EditSpan], bool]:
        return [span, span], False

    monkeypatch.setattr(engine_module, "generate_spans", generate_duplicate_spans)

    def import_span(_source: str) -> EditSpan:
        return EditSpan(1, 0, 1, 0, "")

    monkeypatch.setattr(engine_module, "timedelta_import_span", import_span)

    patch_candidates = cast(
        "Callable[[dict[str, str], dict[str, str], dict[str, list[Finding]]], tuple[dict[str, str], list[tuple[str, Finding, str]]]]",
        engine_module.__dict__["_patch_candidates"],
    )
    candidates, refusals = patch_candidates(original, {}, {"dags/a.py": [finding]})

    assert not refusals
    assert candidates["dags/a.py"].count("owner='platform'") == 1


def test_patch_candidates_converts_distinct_insertions_at_same_offset_into_residuals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from conformdag.fixing import engine as engine_module

    original = {"dags/a.py": "from airflow import DAG\ndag = DAG()\n"}
    finding = Finding(
        policy_id="AIR-TST-001",
        policy_version="1.0.0",
        status=FindingStatus.FAIL,
        severity=Severity.HIGH,
        enforcement=EnforcementType.DETERMINISTIC,
        location=FindingLocation(file=Path("dags/a.py"), start_line=2),
        fingerprint="f" * 64,
        fix=RemediationPayload(
            fix_kind="x",
            action=RemediationAction.ADD_OWNER,
            target=RemediationTarget(line=2, column=0, enclosing="dag", node="dag-call"),
            value="platform",
        ),
    )

    def generate_colliding_spans(_source: str, _payload: RemediationPayload) -> tuple[list[EditSpan], bool]:
        return [
            EditSpan(2, 10, 2, 10, ", owner='platform'"),
            EditSpan(2, 10, 2, 10, ", tags=['domain:data']"),
        ], False

    monkeypatch.setattr(engine_module, "generate_spans", generate_colliding_spans)

    def import_span(_source: str) -> EditSpan:
        return EditSpan(1, 0, 1, 0, "")

    monkeypatch.setattr(engine_module, "timedelta_import_span", import_span)

    patch_candidates = cast(
        "Callable[[dict[str, str], dict[str, str], dict[str, list[Finding]]], tuple[dict[str, str], list[tuple[str, Finding, str]]]]",
        engine_module.__dict__["_patch_candidates"],
    )
    candidates, refusals = patch_candidates(original, {}, {"dags/a.py": [finding]})

    assert candidates == {}
    [(_, _, reason)] = refusals
    assert "conflicting edit spans" in reason


def test_patch_candidates_applies_findings_sequentially_with_distinct_anchors() -> None:
    from conformdag.fixing import engine as engine_module

    original = {"dags/a.py": "from airflow import DAG\ndag = DAG(dag_id='x')\n"}
    owner_finding = Finding(
        policy_id="AIR-TST-001",
        policy_version="1.0.0",
        status=FindingStatus.FAIL,
        severity=Severity.HIGH,
        enforcement=EnforcementType.DETERMINISTIC,
        location=FindingLocation(file=Path("dags/a.py"), start_line=2),
        fingerprint="f" * 64,
        fix=RemediationPayload(
            fix_kind="required-owner",
            action=RemediationAction.ADD_OWNER,
            kwarg="owner",
            target=RemediationTarget(line=2, column=0, enclosing="dag", node="dag-call"),
            value="platform",
        ),
    )
    tags_finding = Finding(
        policy_id="AIR-TST-002",
        policy_version="1.0.0",
        status=FindingStatus.FAIL,
        severity=Severity.HIGH,
        enforcement=EnforcementType.DETERMINISTIC,
        location=FindingLocation(file=Path("dags/a.py"), start_line=2),
        fingerprint="e" * 64,
        fix=RemediationPayload(
            fix_kind="required-tags",
            action=RemediationAction.ADD_TAGS,
            kwarg="tags",
            target=RemediationTarget(line=2, column=0, enclosing="dag", node="dag-call"),
            value='["domain:data"]',
        ),
    )

    patch_candidates = cast(
        "Callable[[dict[str, str], dict[str, str], dict[str, list[Finding]]], tuple[dict[str, str], list[tuple[str, Finding, str]]]]",
        engine_module.__dict__["_patch_candidates"],
    )
    candidates, refusals = patch_candidates(original, {}, {"dags/a.py": [owner_finding, tags_finding]})

    assert not refusals
    assert candidates == {
        "dags/a.py": (
            'from airflow import DAG\ndag = DAG(dag_id=\'x\', default_args={"owner": "platform"}, tags=["domain:data"])\n'
        )
    }


def test_patch_candidates_converts_codemod_parse_failures_into_residuals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from conformdag.fixing import engine as engine_module

    original = {"dags/a.py": "from airflow import DAG\ndag = DAG()\n"}
    finding = Finding(
        policy_id="AIR-TST-001",
        policy_version="1.0.0",
        status=FindingStatus.FAIL,
        severity=Severity.HIGH,
        enforcement=EnforcementType.DETERMINISTIC,
        location=FindingLocation(file=Path("dags/a.py"), start_line=2),
        fingerprint="f" * 64,
        fix=RemediationPayload(
            fix_kind="x",
            action=RemediationAction.ADD_OWNER,
            target=RemediationTarget(line=2, column=0, enclosing="dag", node="dag-call"),
            value="platform",
        ),
    )

    def generate_parse_error(_source: str, _payload: RemediationPayload) -> tuple[list[EditSpan], bool]:
        raise SyntaxError("cannot assign to customer_table")

    monkeypatch.setattr(engine_module, "generate_spans", generate_parse_error)

    def import_span(_source: str) -> EditSpan:
        return EditSpan(1, 0, 1, 0, "")

    monkeypatch.setattr(engine_module, "timedelta_import_span", import_span)

    patch_candidates = cast(
        "Callable[[dict[str, str], dict[str, str], dict[str, list[Finding]]], tuple[dict[str, str], list[tuple[str, Finding, str]]]]",
        engine_module.__dict__["_patch_candidates"],
    )
    candidates, refusals = patch_candidates(original, {}, {"dags/a.py": [finding]})

    assert candidates == {}
    [(_, _, reason)] = refusals
    assert reason == "codemod could not parse the current source; make the change by hand"

    def generate_nothing(_source: str, _payload: RemediationPayload) -> None:
        return None

    monkeypatch.setattr(engine_module, "generate_spans", generate_nothing)
    _, [(_, _, reason)] = patch_candidates(original, {}, {"dags/a.py": [finding]})

    assert reason == "no edit fits the reported call; make the change by hand"


def test_patch_candidates_converts_equal_coordinate_replacements_into_residuals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from conformdag.fixing import engine as engine_module

    original = {"dags/a.py": "line one\nline two\n"}
    finding = Finding(
        policy_id="AIR-TST-001",
        policy_version="1.0.0",
        status=FindingStatus.FAIL,
        severity=Severity.HIGH,
        enforcement=EnforcementType.DETERMINISTIC,
        location=FindingLocation(file=Path("dags/a.py"), start_line=1),
        fingerprint="f" * 64,
        fix=RemediationPayload(
            fix_kind="x",
            action=RemediationAction.SET_KWARG,
            target=RemediationTarget(line=1, column=0, node="dag-call"),
            value="False",
        ),
    )

    def generate_equal_range_spans(_source: str, _payload: RemediationPayload) -> tuple[list[EditSpan], bool]:
        return [
            EditSpan(1, 0, 1, 8, "replaced-a"),
            EditSpan(1, 0, 1, 8, "replaced-b"),
        ], False

    monkeypatch.setattr(engine_module, "generate_spans", generate_equal_range_spans)

    def import_span(_source: str) -> EditSpan:
        return EditSpan(1, 0, 1, 0, "")

    monkeypatch.setattr(engine_module, "timedelta_import_span", import_span)

    patch_candidates = cast(
        "Callable[[dict[str, str], dict[str, str], dict[str, list[Finding]]], tuple[dict[str, str], list[tuple[str, Finding, str]]]]",
        engine_module.__dict__["_patch_candidates"],
    )
    candidates, refusals = patch_candidates(original, {}, {"dags/a.py": [finding]})

    assert candidates == {}
    [(_, _, reason)] = refusals
    assert "conflicting edit spans" in reason


def test_apply_spans_rejects_distinct_zero_width_insertions_at_same_offset() -> None:
    spans = [EditSpan(1, 3, 1, 3, ', owner="a"'), EditSpan(1, 3, 1, 3, ', owner="b"')]
    with pytest.raises(ValueError, match="conflicting edit spans"):
        apply_spans("DAG()\n", spans)


def test_apply_spans_rejects_distinct_replacements_sharing_a_range() -> None:
    spans = [EditSpan(1, 0, 1, 5, "ALPHA"), EditSpan(1, 0, 1, 5, "OMEGA")]
    with pytest.raises(ValueError, match="conflicting edit spans"):
        apply_spans("alpha\n", spans)


def test_apply_spans_deduplicates_identical_spans() -> None:
    span = EditSpan(1, 3, 1, 3, ", owner='a'")

    assert apply_spans("DAG()\n", [span, span]) == "DAG, owner='a'()\n"


def test_incomplete_verification_never_applies(
    build_repository: Callable[[Path], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from conformdag.fixing import engine as engine_module

    root = build_repository(tmp_path)
    before = (root / "dags/violations.py").read_text(encoding="utf-8")
    real_scan = engine_module.scan_repository

    def scan_that_fails_on_the_copy(repository: Path, policy_pack: Path | None = None) -> ScanReport:
        report = real_scan(repository, policy_pack)
        if repository == root.resolve():
            return report
        issue = RunIssue(code="EVALUATOR_ERROR", message="boom", phase="evaluation", fatal=True)
        return report.model_copy(update={"complete": False, "issues": [*report.issues, issue]})

    monkeypatch.setattr(engine_module, "scan_repository", scan_that_fails_on_the_copy)

    outcome = run_fix(root, root / "policies/pack.yaml", apply=True)

    assert outcome.applied_files == []
    assert outcome.residuals
    assert outcome.verification_report is not None
    assert outcome.verification_report.complete is False
    assert {residual.reason for residual in outcome.residuals} == {
        "the patched copy's scan is incomplete: EVALUATOR_ERROR; make the change by hand"
    }
    assert all(residual.iterations == 1 for residual in outcome.residuals)
    assert (root / "dags/violations.py").read_text(encoding="utf-8") == before


def test_apply_verified_refuses_unparsable_content(tmp_path: Path) -> None:
    from conformdag.fixing import engine as engine_module

    apply_verified = cast(
        "Callable[[Path, dict[str, str], dict[str, object]], list[str]]",
        engine_module.__dict__["_apply_verified"],
    )

    with pytest.raises(ValueError, match="unparsable"):
        apply_verified(tmp_path, {"dags/bad.py": "def broken(:\n"}, {})

    assert list(tmp_path.rglob("*")) == []


def test_scan_patched_copy_keeps_verified_paths_inside_its_temporary_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import nullcontext
    from unittest.mock import patch

    from conformdag.fixing import engine as engine_module
    from conformdag.models import ProjectConfig

    stage = tmp_path / "stage"
    stage.mkdir()
    outside = tmp_path / "outside.py"

    def fake_scan(_repository: Path, _policy_pack: Path | None = None) -> ScanReport:
        return cast(ScanReport, object())

    monkeypatch.setattr(engine_module, "scan_repository", fake_scan)
    scan_patched_copy = cast(
        "Callable[[ProjectConfig, Path, dict[str, bytes]], ScanReport]",
        engine_module.__dict__["_scan_patched_copy"],
    )
    with (
        patch.object(engine_module.tempfile, "TemporaryDirectory", return_value=nullcontext(str(stage))),
        pytest.raises(ValueError, match="outside the directory"),
    ):
        scan_patched_copy(ProjectConfig(), tmp_path / "pack.yaml", {"../outside.py": b"value = 1\n"})

    assert not outside.exists()


def test_apply_verified_does_not_follow_a_source_replaced_by_an_external_symlink(tmp_path: Path) -> None:
    from conformdag.fixing import engine as engine_module

    root = tmp_path / "repository"
    (root / "dags").mkdir(parents=True)
    outside = tmp_path / "outside.py"
    outside.write_bytes(b"value = 1\n")
    source_path = root / "dags/source.py"
    source_path.write_bytes(b"value = 1\n")
    source_path.unlink()
    source_path.symlink_to(outside)
    make_source = cast("Callable[[bytes, str, str], object]", engine_module.__dict__["_Source"])
    source = make_source(b"value = 1\n", "utf-8", "value = 1\n")
    apply_verified = cast(
        "Callable[[Path, dict[str, str], dict[str, object]], list[str]]",
        engine_module.__dict__["_apply_verified"],
    )

    applied = apply_verified(root, {"dags/source.py": "value = 2\n"}, {"dags/source.py": source})

    assert applied == []
    assert outside.read_bytes() == b"value = 1\n"


def test_apply_verified_keeps_an_internal_source_link_and_writes_its_target(tmp_path: Path) -> None:
    from conformdag.fixing import engine as engine_module

    root = tmp_path / "repository"
    (root / "dags").mkdir(parents=True)
    target = root / "dags/target.py"
    target.write_bytes(b"value = 1\n")
    link = root / "dags/source.py"
    link.symlink_to(target)
    make_source = cast("Callable[[bytes, str, str], object]", engine_module.__dict__["_Source"])
    source = make_source(b"value = 1\n", "utf-8", "value = 1\n")
    apply_verified = cast(
        "Callable[[Path, dict[str, str], dict[str, object]], list[str]]",
        engine_module.__dict__["_apply_verified"],
    )

    applied = apply_verified(root, {"dags/source.py": "value = 2\n"}, {"dags/source.py": source})

    assert applied == ["dags/source.py"]
    assert link.is_symlink()
    assert target.read_bytes() == b"value = 2\n"


def test_apply_verified_leaves_a_source_that_changed_after_scan_alone(tmp_path: Path) -> None:
    from conformdag.fixing import engine as engine_module

    root = tmp_path / "repository"
    (root / "dags").mkdir(parents=True)
    target = root / "dags/source.py"
    target.write_bytes(b"value = 3\n")
    make_source = cast("Callable[[bytes, str, str], object]", engine_module.__dict__["_Source"])
    source = make_source(b"value = 1\n", "utf-8", "value = 1\n")
    apply_verified = cast(
        "Callable[[Path, dict[str, str], dict[str, object]], list[str]]",
        engine_module.__dict__["_apply_verified"],
    )

    applied = apply_verified(root, {"dags/source.py": "value = 2\n"}, {"dags/source.py": source})

    assert applied == []
    assert target.read_bytes() == b"value = 3\n"


def test_apply_quotes_generated_owner_literals_safely(
    build_repository: Callable[[Path], Path],
    tmp_path: Path,
) -> None:
    root = build_repository(tmp_path)
    pack_path = root / "policies/pack.yaml"
    pack_text = pack_path.read_text(encoding="utf-8")
    pack_path.write_text(
        pack_text.replace(
            "allowed_values: [platform, data-engineering, analytics]",
            "allowed_values: ['bad\"owner']",
            1,
        ),
        encoding="utf-8",
    )

    outcome = run_fix(root, pack_path, apply=True)

    assert outcome.applied_files == ["dags/violations.py"]
    updated = (root / "dags/violations.py").read_text(encoding="utf-8")
    assert 'default_args={"owner": "bad\\"owner"}' in updated
    ast.parse(updated)


_OWNED = 'default_args={"owner": "analytics"}'
_TAGGED = 'tags=["domain:data", "owner:platform"]'


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param(
            f'from airflow.sdk import DAG\ndag = DAG("é数据", {_TAGGED}, description="Tägliche Übersicht")\n',
            f'from airflow.sdk import DAG\ndag = DAG("é数据", {_TAGGED}, description="Tägliche Übersicht", {_OWNED})\n',
            id="non-ascii-before-an-insert",
        ),
        pytest.param(
            "from airflow.sdk import DAG\n"
            f'dag = DAG("é", default_args={{"é": "é", "owner": "nobody"}}, owner="数据", {_TAGGED})\n',
            f'from airflow.sdk import DAG\ndag = DAG("é", default_args={{"é": "é", "owner": "analytics"}}, {_TAGGED})\n',
            id="non-ascii-before-a-replacement-and-a-removal",
        ),
        pytest.param(
            f'from airflow.sdk import DAG\n\f\ndag = DAG("a", {_TAGGED})\n',
            f'from airflow.sdk import DAG\n\f\ndag = DAG("a", {_TAGGED}, {_OWNED})\n',
            id="form-feed",
        ),
        pytest.param(
            f'from airflow.sdk import DAG\r\ndag = DAG(\r\n    "é", {_TAGGED}, description="für"\r\n)\r\n',
            f'from airflow.sdk import DAG\r\ndag = DAG(\r\n    "é", {_TAGGED}, description="für", {_OWNED}\r\n)\r\n',
            id="crlf",
        ),
        pytest.param(
            f'\ufefffrom airflow.sdk import DAG; dag = DAG("é", {_TAGGED})\r\n',
            f'\ufefffrom airflow.sdk import DAG; dag = DAG("é", {_TAGGED}, {_OWNED})\r\n',
            id="byte-order-mark",
        ),
    ],
)
def test_owner_fix_lands_in_place_whatever_the_file_is_written_like(
    build_repository: Callable[[Path], Path], tmp_path: Path, before: str, after: str
) -> None:
    root = build_repository(tmp_path)
    target = root / "dags/violations.py"
    target.write_bytes(before.encode("utf-8"))

    outcome = run_fix(root, root / "policies/pack.yaml", apply=True)

    assert outcome.residuals == []
    assert target.read_bytes() == after.encode("utf-8")


@pytest.mark.parametrize(
    "body",
    [
        "DAGS = [DAG('team-data'), DAG('b')]",
        "dag = DAG('x', owner=TEAMS['team-data'])",
        "dag = DAG('x', owner='team-data', **KW)",
        "dag = DAG('x', owner='team-data', default_args=build())",
        "ARGS = build()\ndag = DAG('x', owner='team-data', default_args=ARGS)",
        "ARGS = {}\nDAG('a', default_args=ARGS)\nDAG('b', default_args=ARGS, owner='team-data')",
        "ARGS = {**BASE}\ndag = DAG('x', owner='team-data', default_args=ARGS)",
        "dag = DAG('x', owner='team-data', default_args={'owner': 'a', **BASE})",
        "dag = DAG('x', owner='team-data', default_args={'owner': TEAM})",
    ],
)
def test_owner_refusal_does_not_repeat_an_owner_written_in_the_source(body: str) -> None:
    line = 3 if body.startswith("ARGS = {}\nDAG") else 2 if body.startswith("ARGS") else 1
    payload = _owner_payload("team-data").model_copy(
        update={"target": RemediationTarget(line=line, column=0, enclosing=f"dag@{line}", node="dag-call")}
    )

    with pytest.raises(CodemodRefusal) as refusal:
        fix_owner(f"{body}\n", payload)

    assert "team-data" not in str(refusal.value)
    assert '"owner"' in str(refusal.value)


def test_apply_leaves_a_shared_default_args_alone_when_another_dag_passes_with_a_different_owner(
    build_repository: Callable[[Path], Path], tmp_path: Path
) -> None:
    root = build_repository(tmp_path)
    source = (
        "from airflow import DAG\n"
        "ARGS = {'owner': 'platform'}\n"
        "first = DAG('a', default_args=ARGS, tags=['domain:data', 'owner:platform'])\n"
        "second = DAG('b', default_args=ARGS, tags=['domain:data', 'owner:platform'], owner='analytics')\n"
    )
    (root / "dags/violations.py").write_text(source, encoding="utf-8")

    outcome = run_fix(root, root / "policies/pack.yaml", apply=True)

    assert (root / "dags/violations.py").read_text(encoding="utf-8") == source
    [residual] = outcome.residuals
    assert "do not ask for the same owner" in residual.reason


def test_cli_fix_apply_reports_residual_with_exit_one(build_repository: Callable[[Path], Path], tmp_path: Path) -> None:
    root = build_repository(tmp_path)
    (root / "dags/var_tags.py").write_text(
        "from airflow import DAG\nTAGS = ['a']\ndag = DAG(dag_id='var', tags=TAGS)\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        app,
        [
            "fix",
            "--path",
            str(root),
            "--policy-pack",
            str(root / "policies/pack.yaml"),
            "--apply",
        ],
    )

    assert result.exit_code == 1
    assert "residual: AIR-DET-002 dags/var_tags.py" in result.stderr
