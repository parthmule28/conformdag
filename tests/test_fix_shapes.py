"""Every declaration shape in ``fixtures/fix_shapes`` through ``fix --apply``.

The shapes are ``.py.txt`` so that Ruff and Pyright leave them as written. ``argument_owner*`` show ``DAG(owner=...)``,
which Airflow does not load; every other shape loads before the fix.
"""

import ast
from dataclasses import replace
from pathlib import Path
from shutil import copyfile

import pytest

from conformdag.analysis import DagRecord, SourceFile, analyze_source
from conformdag.checks.registry import AUTOFIX_KINDS
from conformdag.fixing import run_fix
from conformdag.models import FindingStatus, RemediationAction
from conformdag.scan import scan_repository

SHAPES = sorted(Path(__file__).parent.joinpath("fixtures", "fix_shapes").glob("*.py.txt"))

# The parameters of DAG.__init__ in Airflow 3.3.0. It rejects any other keyword when the file is loaded.
AIRFLOW_DAG_ARGUMENTS = frozenset(
    {
        "access_control",
        "allowed_run_types",
        "auto_register",
        "catchup",
        "dag_display_name",
        "dag_id",
        "dagrun_timeout",
        "deadline",
        "default_args",
        "description",
        "disable_bundle_versioning",
        "doc_md",
        "end_date",
        "fail_fast",
        "is_paused_upon_creation",
        "jinja_environment_kwargs",
        "max_active_runs",
        "max_active_tasks",
        "max_consecutive_failed_dag_runs",
        "on_failure_callback",
        "on_success_callback",
        "owner_links",
        "params",
        "render_template_as_native_obj",
        "rerun_with_latest_version",
        "schedule",
        "sla_miss_callback",
        "start_date",
        "tags",
        "task_group",
        "template_searchpath",
        "template_undefined",
        "user_defined_filters",
        "user_defined_macros",
    }
)

# Shapes the fix must leave alone, with what the reason says about where the owner has to go.
LEFT_ALONE = {
    "refused_computed_owner": 'default_args["owner"] is computed',
    "refused_dict_call": "default_args is not a dict literal",
    "refused_function_call": "default_args is not a dict literal",
    "refused_name_unpacked": 'pass default_args={**default_args, "owner": "analytics"}',
    "refused_name_used_elsewhere": "is not one plain dict literal that only DAG calls use",
    "refused_union": "default_args is not a dict literal",
    "refused_unpacked_arguments": "unpacks a mapping that may already set default_args",
}
# The owner each fixed shape ends with, when it is not the first allowed value.
OWNERS: dict[str, str] = dict.fromkeys(
    (
        "argument_owner",
        "argument_owner_beside_default",
        "argument_owner_name_shared",
        "catchup_enabled",
        "decorator_dag_tasks",
        "decorator_task_settings",
        "import_after_a_try",
        "import_after_the_first_use",
        "import_below_its_use",
        "import_below_the_dag",
        "import_beside_code",
        "import_for_a_dag_in_a_function",
        "import_for_type_checkers",
        "import_in_a_function",
        "mixed_tasks",
        "retries_out_of_bounds",
        "retries_taskflow",
        "tags_missing",
        "tags_partial",
        "timeout_out_of_bounds",
        "timeout_without_import",
    ),
    "platform",
)


def _name(shape: Path) -> str:
    return shape.name.removesuffix(".py.txt")


def _repository(root: Path, shape: Path) -> Path:
    for directory in ("dags", "policies", "standards"):
        (root / directory).mkdir()
    copyfile("policies/pack.yaml", root / "policies/pack.yaml")
    copyfile("standards/dag-authoring.md", root / "standards/dag-authoring.md")
    (root / "conformdag.yaml").write_text('config_version: "1"\n', encoding="utf-8")
    target = root / "dags" / f"{_name(shape)}.py"
    copyfile(shape, target)
    return target


def _dag_keywords(source: str) -> set[str]:
    """Return the keywords of every ``DAG(...)`` call and ``@dag(...)`` decorator, under any name it is imported as."""
    tree = ast.parse(source)
    imports = [alias for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for alias in node.names]
    names = {"DAG", "dag"} | {alias.asname for alias in imports if alias.name in ("DAG", "dag") and alias.asname}
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    dags = [call for call in calls if ast.unparse(call.func).rsplit(".", 1)[-1] in names]
    return {keyword.arg for call in dags for keyword in call.keywords if keyword.arg is not None}


def _owners(source: str) -> list[str | None]:
    model, issue = analyze_source(SourceFile(Path("dag.py"), "dag.py", source, "0" * 64))
    assert issue is None and model is not None
    return [dag.owner for dag in model.dags]


def test_every_listed_shape_exists() -> None:
    names = {_name(shape) for shape in SHAPES}

    assert names, "no fix shapes found"
    assert set(LEFT_ALONE) <= names
    assert set(OWNERS) <= names


@pytest.mark.parametrize("shape", SHAPES, ids=_name)
def test_fix_apply_writes_only_what_airflow_accepts(shape: Path, tmp_path: Path) -> None:
    name = _name(shape)
    target = _repository(tmp_path, shape)
    pack = tmp_path / "policies/pack.yaml"
    original = target.read_text(encoding="utf-8")

    outcome = run_fix(tmp_path, pack, apply=True)

    fixed = target.read_text(encoding="utf-8")
    assert _dag_keywords(fixed) <= AIRFLOW_DAG_ARGUMENTS
    if name in LEFT_ALONE:
        assert fixed == original
        [residual] = outcome.residuals
        assert residual.policy_id == "AIR-DET-001"
        assert LEFT_ALONE[name] in residual.reason
        assert '"analytics"' in residual.reason
    else:
        assert outcome.residuals == []
        report = scan_repository(tmp_path, pack)
        assert [
            finding.policy_id
            for finding in report.findings
            if finding.status is FindingStatus.FAIL
            and finding.fix is not None
            and finding.fix.action is not RemediationAction.MANUAL
            and finding.fix.fix_kind in AUTOFIX_KINDS
        ] == []
        owners = _owners(fixed)
        assert owners == [OWNERS.get(name, "analytics")] * len(owners)

    again = run_fix(tmp_path, pack, apply=True)

    assert again.patches == []
    assert target.read_text(encoding="utf-8") == fixed


def _settings(source: str) -> tuple[list[tuple[int, DagRecord]], list[tuple[set[int], object]]]:
    """Return each DAG and task with its line, which is left out of the record so that records compare.

    A copy made by override() also has the line of its decorated function, whose settings it takes.
    """
    model, issue = analyze_source(SourceFile(Path("dag.py"), "dag.py", source, "0" * 64))
    assert issue is None and model is not None
    defaults = {dag.line: dag.defaults for dag in model.dags}
    dags = [(dag.line, replace(dag, line=0)) for dag in model.dags]
    tasks: list[tuple[set[int], object]] = []
    for task in model.tasks:
        inherited = defaults.get(task.dag_line or 0, {})
        effective = [
            task.values.get(name, inherited.get(name)) for name in ("retries", "retry_delay", "execution_timeout")
        ]
        definition = task if task.override_of is None else model.tasks[task.override_of]
        tasks.append(({task.line, definition.line}, (replace(task, line=0, dag_line=None), effective)))
    return dags, tasks


@pytest.mark.parametrize("shape", SHAPES, ids=_name)
def test_fix_apply_changes_nothing_about_a_dag_or_task_without_a_finding(shape: Path, tmp_path: Path) -> None:
    target = _repository(tmp_path, shape)
    original = target.read_text(encoding="utf-8")

    outcome = run_fix(tmp_path, tmp_path / "policies/pack.yaml", apply=True)

    reported = {
        (finding.fix.target.node, finding.fix.target.line)
        for finding in outcome.initial_report.findings
        if finding.status is FindingStatus.FAIL and finding.fix is not None and finding.fix.target is not None
        if finding.fix.action is not RemediationAction.MANUAL
    }
    before_dags, before_tasks = _settings(original)
    after_dags, after_tasks = _settings(target.read_text(encoding="utf-8"))
    assert len(after_dags) == len(before_dags) and len(after_tasks) == len(before_tasks)
    for (line, before), (_, after) in zip(before_dags, after_dags, strict=True):
        assert ("dag-call", line) in reported or after == before, f"DAG on line {line}"
    for (lines, before), (_, after) in zip(before_tasks, after_tasks, strict=True):
        assert any(("task-call", line) in reported for line in lines) or after == before, f"task on lines {lines}"
