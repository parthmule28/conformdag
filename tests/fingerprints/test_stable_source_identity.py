"""Finding identities follow the source subject instead of its line."""

import ast
import hashlib
import json
import random
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from conformdag.analysis import SourceFile, analyze_source
from conformdag.checks.evaluate import evaluate_deterministic
from conformdag.fixing import run_fix
from conformdag.models import (
    EnforcementConfig,
    EnforcementType,
    Finding,
    LifecycleStatus,
    Ownership,
    Policy,
    PolicySource,
    RuffAirConfig,
    Severity,
    Suppression,
)
from conformdag.policy import load_policy_pack
from conformdag.reporting import apply_suppressions
from conformdag.scan import scan_repository
from reporting.fixtures import fixed_suppression


def _policy(policy_id: str) -> Policy:
    pack = load_policy_pack(Path("policies/pack.yaml"), Path.cwd())
    return next(policy for policy in pack.policies if policy.id == policy_id)


def _findings(source: str, policy_id: str) -> list[Finding]:
    source_file = SourceFile(
        Path("dags/sample.py"),
        "dags/sample.py",
        source,
        f"source-{len(source)}",
    )
    model, issue = analyze_source(source_file)
    assert issue is None
    assert model is not None
    policy = _policy(policy_id)
    findings, _, _ = evaluate_deterministic([policy], [model])
    return findings


def _ruff_policy() -> Policy:
    return Policy.model_construct(
        id="AIR-TST-RUFF",
        title="Ruff test policy",
        version="1.0.0",
        status=LifecycleStatus.ACTIVE,
        severity=Severity.MEDIUM,
        airflow_profiles=[],
        ownership=Ownership(owner="platform"),
        source=PolicySource(
            document=Path("standards/dag-authoring.md"),
            section="Execution safety",
            version="1",
            content_hash="a" * 64,
        ),
        invariant="Ruff rule is reported.",
        safe_path="Review the Ruff rule.",
        enforcement=EnforcementConfig(type=EnforcementType.DETERMINISTIC, deterministic_checks=["ruff-air"]),
        configuration=RuffAirConfig(rules=["AIR002"]),
    )


def _all_findings(source: str) -> list[Finding]:
    source_file = SourceFile(Path("dags/sample.py"), "dags/sample.py", source, f"source-{len(source)}")
    model, issue = analyze_source(source_file)
    assert issue is None
    assert model is not None
    request_line = next(
        line_number for line_number, line in enumerate(source.splitlines(), start=1) if line.startswith("requests.get(")
    )
    violation = {
        "filename": "/repo/dags/sample.py",
        "location": {"row": request_line, "column": 1},
        "code": "AIR002",
        "message": f"fixture violation at line {request_line}",
    }
    pack = load_policy_pack(Path("policies/pack.yaml"), Path.cwd())
    findings, _, _ = evaluate_deterministic(
        [*pack.policies, _ruff_policy()],
        [model],
        repository_root=Path("/repo"),
        ruff_violations=[violation],
    )
    return findings


def _identity_fingerprints(
    policy_id: str,
    source: str,
    ruff_message: str = "fixture violation",
) -> list[str]:
    source_file = SourceFile(Path("dags/sample.py"), "dags/sample.py", source, f"source-{len(source)}")
    model, issue = analyze_source(source_file)
    assert issue is None
    assert model is not None
    if policy_id != "AIR-TST-RUFF":
        return [finding.fingerprint for finding in _findings(source, policy_id)]
    row = next(line_number for line_number, line in enumerate(source.splitlines(), start=1) if "make_id(" in line)
    findings, _, _ = evaluate_deterministic(
        [_ruff_policy()],
        [model],
        repository_root=Path("/repo"),
        ruff_violations=[
            {
                "filename": "/repo/dags/sample.py",
                "location": {"row": row, "column": 1},
                "code": "AIR002",
                "message": ruff_message,
            }
        ],
    )
    return [finding.fingerprint for finding in findings]


def _finding_in_function(source: str, policy_id: str, function_name: str) -> Finding:
    lines = source.splitlines()
    function_start = next(
        line_number for line_number, line in enumerate(lines, start=1) if line == f"def {function_name}():"
    )
    next_function = next(
        (
            line_number
            for line_number, line in enumerate(lines[function_start:], start=function_start + 1)
            if line.startswith("def ")
        ),
        len(lines) + 1,
    )
    return next(
        finding
        for finding in _findings(source, policy_id)
        if finding.location.start_line is not None and function_start < finding.location.start_line < next_function
    )


def _finding_in_group(source: str, group_name: str) -> Finding:
    lines = source.splitlines()
    group_start = next(
        line_number
        for line_number, line in enumerate(lines, start=1)
        if f"group_id='{group_name}'" in line or f'group_id="{group_name}"' in line
    )
    next_group = next(
        (
            line_number
            for line_number, line in enumerate(lines[group_start:], start=group_start + 1)
            if "group_id=" in line
        ),
        len(lines) + 1,
    )
    return next(
        finding
        for finding in _findings(source, "AIR-DET-004")
        if finding.location.start_line is not None and group_start < finding.location.start_line < next_group
    )


def _insert_unrelated_source(seed: int | None) -> str:
    source = """from datetime import datetime, timezone
from airflow.sdk import DAG, TaskGroup, dag, task
from airflow.models import Variable
from airflow.operators.python import PythonOperator
from airflow.sensors.base import BaseSensorOperator
import requests

API_PASSWORD = "first-value"

with DAG("first", start_date=datetime(2020, 1, 1, tzinfo=timezone.utc), catchup=True, tags=[]) as dag:
    with TaskGroup(group_id="load"):
        PythonOperator(task_id="shared", retries=99, execution_timeout=1)
        PythonOperator(task_id="shared", retries=99, execution_timeout=1)
        BaseSensorOperator(task_id="sensor", retries=99, execution_timeout=1)

with DAG("second", start_date=datetime(2020, 1, 1, tzinfo=timezone.utc), catchup=True, tags=[]) as dag:
    PythonOperator(task_id="shared", retries=99, execution_timeout=1)

@dag(dag_id="factory", start_date=datetime(2020, 1, 1, tzinfo=timezone.utc), catchup=True)
def factory():
    @task(task_id="decorated", retries=99, execution_timeout=1)
    def work():
        return 1

    work()
    work.override(task_id="copy", retries=99)()

for item in [make_id(password="one")]:
    DAG(dag_id=f"generated_{item}")

requests.get("https://example.invalid")
Variable.get("missing")
"""
    if seed is None:
        return source
    tree = ast.parse(source)
    starts: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.stmt):
            continue
        line = node.lineno
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.decorator_list:
            line = min(decorator.lineno for decorator in node.decorator_list)
        starts.add(line - 1)
    lines = source.splitlines(keepends=True)
    generator = random.Random(seed)  # noqa: S311 - deterministic property-test sampling
    selected = sorted(generator.sample(sorted(starts), k=min(6, len(starts))))
    top_level_starts = sorted(
        min(decorator.lineno for decorator in node.decorator_list) - 1
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.decorator_list
        else node.lineno - 1
        for node in tree.body
    )
    import_points = sorted(generator.sample(top_level_starts, k=min(3, len(top_level_starts))))
    insertions: dict[int, list[str]] = {}
    for order, index in enumerate(selected):
        indent = lines[index][: len(lines[index]) - len(lines[index].lstrip())]
        insertions.setdefault(index, []).extend(
            [
                f"{indent}# generated harmless comment {order}\n",
                f"{indent}__fingerprint_noise_{seed}_{order} = {order}\n",
                f"{indent}\n",
            ]
        )
    for order, index in enumerate(import_points):
        insertions.setdefault(index, []).extend(
            [
                f"import math as __fingerprint_import_{seed}_{order}\n",
                f"# generated import comment {order}\n",
                "\n",
            ]
        )
    generated = "".join("".join(insertions.get(index, [])) + line for index, line in enumerate(lines))
    return "# generated header\n\n" + generated


def test_dag_without_a_binding_keeps_its_fingerprint_after_lines_are_inserted() -> None:
    original = "from airflow import DAG\nwith DAG(dag_id='stable'):\n    pass\n"
    shifted = "# generated header\n\nimport math as unrelated\n\n" + original

    [before] = _findings(original, "AIR-DET-001")
    [after] = _findings(shifted, "AIR-DET-001")

    assert before.location.start_line != after.location.start_line
    assert before.fingerprint == after.fingerprint


def test_same_named_dags_with_different_ids_have_distinct_fingerprints() -> None:
    source = (
        "from airflow import DAG\n"
        "with DAG(dag_id='first') as dag:\n"
        "    pass\n"
        "with DAG(dag_id='second') as dag:\n"
        "    pass\n"
    )

    findings = _findings(source, "AIR-DET-001")

    assert len(findings) == 2
    assert len({finding.fingerprint for finding in findings}) == 2


def test_a_changed_dag_id_does_not_reuse_its_old_suppression() -> None:
    before_source = "from airflow import DAG\nwith DAG(dag_id='before'):\n    pass\n"
    after_source = "from airflow import DAG\nwith DAG(dag_id='after'):\n    pass\n"
    [before] = _findings(before_source, "AIR-DET-001")
    [after] = _findings(after_source, "AIR-DET-001")
    suppression = fixed_suppression().model_copy(
        update={"policy_id": before.policy_id, "fingerprint": before.fingerprint}
    )

    findings, issues = apply_suppressions([after], [suppression])

    assert findings[0].suppressed is False
    assert [issue.code for issue in issues] == ["SUPPRESSION_UNMATCHED"]


@pytest.mark.parametrize("seed", [3, 17, 41])
def test_generated_unrelated_source_changes_preserve_every_check_fingerprint(seed: int) -> None:
    baseline = _all_findings(_insert_unrelated_source(None))
    generated = _all_findings(_insert_unrelated_source(seed))

    assert {finding.policy_id for finding in baseline} == {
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
        "AIR-TST-RUFF",
    }
    assert sorted((finding.policy_id, finding.fingerprint) for finding in generated) == sorted(
        (finding.policy_id, finding.fingerprint) for finding in baseline
    )
    identities = [(finding.policy_id, finding.location.file, finding.fingerprint) for finding in baseline]
    assert len(identities) == len(set(identities))


def test_same_named_dags_with_the_same_id_are_disambiguated_in_source_order() -> None:
    source = (
        "from airflow import DAG\n"
        "with DAG(dag_id='same') as dag:\n"
        "    pass\n"
        "with DAG(dag_id='same') as dag:\n"
        "    pass\n"
    )

    findings = _findings(source, "AIR-DET-001")
    shifted = _findings("# generated\n\n" + source, "AIR-DET-001")

    assert len(findings) == 2
    assert len({finding.fingerprint for finding in findings}) == 2
    assert [finding.fingerprint for finding in findings] == [finding.fingerprint for finding in shifted]


@pytest.mark.parametrize("policy_id", ["AIR-DET-001", "AIR-DET-004"])
def test_enclosing_function_names_precede_order_when_shared_ids_tie(policy_id: str) -> None:
    imports = "from airflow import DAG\nfrom airflow.operators.python import PythonOperator\n"
    first = "def first():\n    with DAG('same') as dag:\n        PythonOperator(task_id='shared', retries=99)\n"
    second = "def second():\n    with DAG('same') as dag:\n        PythonOperator(task_id='shared', retries=99)\n"
    original = imports + first + second
    reordered = imports + second + first

    assert (
        _finding_in_function(original, policy_id, "first").fingerprint
        == _finding_in_function(reordered, policy_id, "first").fingerprint
    )
    assert (
        _finding_in_function(original, policy_id, "second").fingerprint
        == _finding_in_function(reordered, policy_id, "second").fingerprint
    )


def test_task_group_paths_precede_order_when_shared_task_ids_tie() -> None:
    imports = (
        "from airflow import DAG, TaskGroup\nfrom airflow.operators.python import PythonOperator\nwith DAG('same'):\n"
    )
    first = "    with TaskGroup(group_id='first'):\n        PythonOperator(task_id='shared', retries=99)\n"
    second = "    with TaskGroup(group_id='second'):\n        PythonOperator(task_id='shared', retries=99)\n"
    original = imports + first + second
    reordered = imports + second + first

    assert _finding_in_group(original, "first").fingerprint == _finding_in_group(reordered, "first").fingerprint
    assert _finding_in_group(original, "second").fingerprint == _finding_in_group(reordered, "second").fingerprint


def test_unreadable_task_id_uses_its_expression_and_the_decided_value_and_not_its_line() -> None:
    first_source = (
        "from airflow import DAG\n"
        "from airflow.operators.python import PythonOperator\n"
        "with DAG('stable'):\n"
        "    PythonOperator(task_id=make_id('first'), retries=99)\n"
    )
    other_setting = first_source.replace("retries=99", "retries=99, queue='big'")
    other_value = first_source.replace("retries=99", "retries=101")
    changed_id = first_source.replace("make_id('first')", "make_id('second')")

    [first] = _findings(first_source, "AIR-DET-004")
    [shifted] = _findings("# harmless\n\n" + other_setting, "AIR-DET-004")
    [renamed] = _findings(changed_id, "AIR-DET-004")
    [more_retries] = _findings(other_value, "AIR-DET-004")

    assert first.fingerprint == shifted.fingerprint
    assert first.fingerprint != renamed.fingerprint
    assert first.fingerprint != more_retries.fingerprint


def test_module_call_identity_uses_only_the_call_and_not_other_statements() -> None:
    first_source = 'import requests\nresult = requests.get("https://example.invalid/first")\n'
    changed_statement = 'import requests\nresponse = requests.get("https://example.invalid/first")\n'
    extra_call = (
        'import requests\nresult = requests.get("https://example.invalid/first")\n'
        'other = requests.get("https://example.invalid/second")\n'
    )

    [first] = _findings(first_source, "AIR-DET-005")
    [changed] = _findings(changed_statement, "AIR-DET-005")
    first_after_extra = next(
        finding for finding in _findings(extra_call, "AIR-DET-005") if finding.location.start_line == 2
    )

    assert first.fingerprint == changed.fingerprint
    assert first.fingerprint == first_after_extra.fingerprint


def test_dynamic_dag_loop_identity_uses_its_header_not_its_body() -> None:
    first_source = "from airflow import DAG\nfor item in ['one']:\n    DAG(dag_id=f'dag_{item}')\n"
    changed_body = "from airflow import DAG\nfor item in ['one']:\n    pass\n    DAG(dag_id=f'dag_{item}')\n"
    changed_header = first_source.replace("['one']", "['two']")

    [first] = _findings(first_source, "AIR-DET-011")
    [body_changed] = _findings(changed_body, "AIR-DET-011")
    [header_changed] = _findings(changed_header, "AIR-DET-011")

    assert first.fingerprint == body_changed.fingerprint
    assert first.fingerprint != header_changed.fingerprint


def test_empty_task_id_does_not_put_its_line_in_the_fingerprint() -> None:
    source = (
        "from airflow import DAG\n"
        "from airflow.operators.python import PythonOperator\n"
        "with DAG('stable'):\n"
        "    PythonOperator(task_id='', retries=99)\n"
    )

    [before] = _findings(source, "AIR-DET-004")
    [after] = _findings("# harmless header\n\n" + source, "AIR-DET-004")

    assert before.location.start_line != after.location.start_line
    assert before.fingerprint == after.fingerprint


@pytest.mark.parametrize(
    ("first_message", "second_message"),
    [
        ("rule at line 12", "rule at line 93"),
        ("rule at dags/sample.py:12", "rule at dags/sample.py:93"),
        ("rule at dags/sample.py:12:4", "rule at dags/sample.py:93:18"),
        ("rule at dags/sample.py:12-20", "rule at dags/sample.py:93-104"),
        ("rule at dags/sample.py#L12", "rule at dags/sample.py#L93"),
        ("rule at dags/sample.py#L12-L20", "rule at dags/sample.py#L93-L104"),
    ],
    ids=("line", "path-line", "column", "range", "github-line", "github-range"),
)
def test_ruff_message_line_references_are_not_identity_inputs(first_message: str, second_message: str) -> None:
    source = 'result = make_id(password="one")\n'

    first = _identity_fingerprints("AIR-TST-RUFF", source, first_message)
    second = _identity_fingerprints("AIR-TST-RUFF", source, second_message)

    assert first == second


def test_unique_named_dag_keeps_its_legacy_fingerprint_when_its_id_changes() -> None:
    before_source = "from airflow import DAG\ndag = DAG(dag_id='before')\n"
    after_source = "from airflow import DAG\ndag = DAG(dag_id='after')\n"

    [before] = _findings(before_source, "AIR-DET-001")
    [after] = _findings(after_source, "AIR-DET-001")
    expected = hashlib.sha256(b"AIR-DET-001:1.0.0:dags/sample.py:dag:dag:owner:missing:FAIL").hexdigest()

    assert before.fingerprint == after.fingerprint
    assert before.fingerprint == expected


def test_removing_one_shared_name_stops_the_other_dags_old_suppression() -> None:
    both_source = "from airflow import DAG\nwith DAG('first') as dag:\n    pass\nwith DAG('second') as dag:\n    pass\n"
    remaining_source = "from airflow import DAG\nwith DAG('second') as dag:\n    pass\n"
    [first, _] = _findings(both_source, "AIR-DET-001")
    [remaining] = _findings(remaining_source, "AIR-DET-001")
    suppression = fixed_suppression().model_copy(
        update={"policy_id": first.policy_id, "fingerprint": first.fingerprint}
    )

    findings, issues = apply_suppressions([remaining], [suppression])

    assert findings[0].suppressed is False
    assert [issue.code for issue in issues] == ["SUPPRESSION_UNMATCHED"]


def test_fix_apply_fixes_one_shared_name_dag_without_losing_other_suppressions(
    build_repository: Callable[[Path], Path],
    tmp_path: Path,
) -> None:
    root = build_repository(tmp_path)
    source = """from datetime import datetime, timezone
from airflow.sdk import DAG
from airflow.providers.standard.operators.bash import BashOperator

with DAG(
    dag_id="first",
    default_args={"owner": "nobody"},
    start_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
    schedule=None,
    catchup=False,
    tags=["domain:analytics", "owner:platform"],
) as dag:
    BashOperator(task_id="shared", retries=99, retry_delay=10, execution_timeout=100000)

with DAG(
    dag_id="second",
    default_args={"owner": "nobody"},
    start_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
    schedule=None,
    catchup=False,
    tags=["domain:analytics", "owner:platform"],
) as dag:
    BashOperator(task_id="shared", retries=99, retry_delay=10, execution_timeout=100000)
"""
    source_path = root / "dags/violations.py"
    source_path.write_text(source, encoding="utf-8")
    initial = scan_repository(root, root / "policies/pack.yaml")
    dag_lines = [line for line, content in enumerate(source.splitlines(), start=1) if content.startswith("with DAG(")]
    task_lines = [
        line for line, content in enumerate(source.splitlines(), start=1) if 'BashOperator(task_id="shared"' in content
    ]
    second_dag_line, second_task_line = dag_lines[1], task_lines[1]
    targets = {
        "AIR-DET-001": second_dag_line,
        "AIR-DET-003": second_task_line,
        "AIR-DET-004": second_task_line,
    }
    suppressions = [
        Suppression(
            policy_id=policy_id,
            fingerprint=next(
                finding.fingerprint
                for finding in initial.findings
                if finding.policy_id == policy_id and finding.location.start_line == line
            ),
            reason="keep the second DAG unchanged during this fix",
            owner="platform",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            expires_at=datetime(2099, 1, 1, tzinfo=UTC),
        ).model_dump(mode="json")
        for policy_id, line in targets.items()
    ]
    suppression_path = root / ".conformdag/suppressions.yaml"
    suppression_path.parent.mkdir(parents=True, exist_ok=True)
    suppression_path.write_text(json.dumps({"suppressions": suppressions}), encoding="utf-8")

    outcome = run_fix(root, root / "policies/pack.yaml", apply=True)

    assert outcome.applied_files == ["dags/violations.py"]
    assert Counter(finding.policy_id for finding in outcome.fixed) == Counter(targets.keys())
    assert "from datetime import timedelta" in source_path.read_text(encoding="utf-8")
    assert outcome.verification_report is not None
    report = scan_repository(root, root / "policies/pack.yaml")
    assert not any(issue.code == "SUPPRESSION_UNMATCHED" for issue in report.issues)
    suppressed = [finding for finding in report.findings if finding.suppressed]
    assert Counter(finding.policy_id for finding in suppressed) == Counter(targets.keys())
    assert all(finding.suppression is not None for finding in suppressed)
    assert not any(
        finding.policy_id in targets and not finding.suppressed and finding.status.value in {"FAIL", "ERROR"}
        for finding in report.findings
    )


@pytest.mark.parametrize(
    ("policy_id", "template"),
    [
        ("AIR-DET-001", 'from airflow import DAG\nwith DAG(dag_id=make_id(password="{secret}")):\n    pass\n'),
        ("AIR-DET-005", 'import requests\nrequests.get(password="{secret}")\n'),
        (
            "AIR-DET-006",
            "from airflow import DAG\nfrom airflow.operators.python import PythonOperator\n"
            'with DAG("dag"):\n    PythonOperator(task_id="task", password="{secret}")\n',
        ),
        ("AIR-DET-009", 'from airflow.models import Variable\nVariable.get(password="{secret}")\n'),
        (
            "AIR-DET-004",
            "from airflow import DAG, TaskGroup\nfrom airflow.operators.python import PythonOperator\n"
            'with DAG("dag"):\n'
            '    with TaskGroup(group_id=make_id(password="{secret}")):\n'
            '        PythonOperator(task_id="same", retries=99)\n'
            '    with TaskGroup(group_id=make_id(password="{secret}")):\n'
            '        PythonOperator(task_id="same", retries=99)\n',
        ),
        (
            "AIR-DET-004",
            "from airflow import DAG\nfrom airflow.operators.python import PythonOperator\n"
            'with DAG("dag"):\n'
            '    PythonOperator(task_id=make_id(password="{secret}"), retries=99)\n',
        ),
        (
            "AIR-DET-011",
            "from airflow import DAG\nfor item in [make_id(password=\"{secret}\")]:\n    DAG(dag_id=f'dag_{{item}}')\n",
        ),
        ("AIR-SEM-003", 'password = "{secret}"\n'),
        ("AIR-TST-RUFF", 'result = make_id(password="{secret}")\n'),
    ],
    ids=(
        "dag-id",
        "module-call",
        "operator-call",
        "variable-call",
        "task-group",
        "task-id-expression",
        "loop",
        "hardcoded-credential",
        "ruff-line",
    ),
)
def test_source_credentials_do_not_change_the_fingerprint(
    policy_id: str,
    template: str,
) -> None:
    first = _identity_fingerprints(policy_id, template.format(secret="first-value"))
    second = _identity_fingerprints(policy_id, template.format(secret="second-value"))

    assert first
    assert first == second


def test_another_owner_of_a_dag_without_a_variable_asks_for_a_new_decision() -> None:
    source = "from airflow import DAG\nwith DAG('stable', default_args={'owner': 'first'}):\n    pass\n"

    [first] = _findings(source, "AIR-DET-001")
    [second] = _findings(source.replace("'first'", "'second'"), "AIR-DET-001")

    assert first.fingerprint != second.fingerprint


def test_decorated_tasks_of_one_name_are_told_apart_by_an_unreadable_id() -> None:
    task = "    @task(task_id=make_id('{}'), retries=99)\n    def work():\n        return 1\n    work()\n"
    imports = "from airflow import DAG\nfrom airflow.decorators import task\nwith DAG('stable'):\n"
    original = _findings(imports + task.format("a") + task.format("b"), "AIR-DET-004")
    reordered = _findings(imports + task.format("b") + task.format("a"), "AIR-DET-004")

    assert len({finding.fingerprint for finding in original}) == 2
    assert [finding.fingerprint for finding in original] == [finding.fingerprint for finding in reversed(reordered)]


@pytest.mark.parametrize("line_end", ["\n", "\r\n", "\r"])
def test_loop_and_ruff_identities_hold_for_every_line_ending(line_end: str) -> None:
    loop = "from airflow import DAG\n\x0c\nfor item in ['é', 'b']:\n    DAG(dag_id=item)\n".replace("\n", line_end)
    ruff = "\x0c\nother = 1\nresult = make_id(1)\n"

    [plain] = _findings("from airflow import DAG\nfor item in ['é', 'b']:\n    DAG(dag_id=item)\n", "AIR-DET-011")
    [found] = _findings(loop, "AIR-DET-011")

    assert found.fingerprint == plain.fingerprint
    assert _ruff_fingerprints(ruff.replace("\n", line_end), 3) == _ruff_fingerprints("result = make_id(1)\n", 1)


def _ruff_fingerprints(source: str, row: int) -> list[str]:
    model, _ = analyze_source(SourceFile(Path("dags/sample.py"), "dags/sample.py", source, "source"))
    assert model is not None
    violation = {"filename": "/repo/dags/sample.py", "location": {"row": row}, "code": "AIR002", "message": "message"}
    findings, _, _ = evaluate_deterministic(
        [_ruff_policy()], [model], repository_root=Path("/repo"), ruff_violations=[violation]
    )
    assert findings
    return [finding.fingerprint for finding in findings]
