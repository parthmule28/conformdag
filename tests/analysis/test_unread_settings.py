"""Settings from a part of default_args or of ** that cannot be read are reported as not checked."""

from collections.abc import Callable
from pathlib import Path

import pytest
from ruamel.yaml import YAML
from typer.testing import CliRunner

from conformdag.analysis import SourceFile, SourceModel, analyze_source
from conformdag.analysis.airflow import unchecked_settings
from conformdag.cli import app
from conformdag.fixing import run_fix
from conformdag.models import RemediationAction, ScanReport
from conformdag.scan import scan_repository

IMPORTS = "from shared import load\n"


def _analyze(source: str) -> SourceModel:
    model, issue = analyze_source(SourceFile(Path("dags/unread.py"), "dags/unread.py", IMPORTS + source, "h" * 64))
    assert issue is None and model is not None
    return model


@pytest.mark.parametrize(
    "source",
    [
        'DAG("a", default_args=load())\n',
        'DAG("a", default_args=load)\n',
        'DAG("a", default_args={**load()})\n',
        'DAG("a", default_args=dict(load(), owner="x"))\n',
        'DAG("a", default_args={load(): 1})\n',
        'DAG("a", **load())\n',
        'ARGS = {"owner": "x"}\nARGS.update(load())\nDAG("a", default_args=ARGS)\n',
        'ARGS = {"owner": "x"}\nARGS[load()] = 1\nDAG("a", default_args=ARGS)\n',
        'ARGS = {"owner": "x"}\nload(ARGS)\nDAG("a", default_args=ARGS)\n',
    ],
)
def test_one_issue_for_a_dag_names_the_line(source: str) -> None:
    dag_line = (IMPORTS + source).count("\n")

    [issue] = unchecked_settings(_analyze(source))

    assert issue.startswith(f"check the DAG at line {dag_line} by hand: ")
    assert "part of the settings from line " in issue


def test_the_issue_names_the_line_of_the_part_that_cannot_be_read() -> None:
    source = 'ARGS = {\n    "owner": "x",\n    **load(),\n}\nDAG("a", default_args=ARGS)\n'

    [issue] = unchecked_settings(_analyze(source))

    assert issue.startswith("check the DAG at line 6 by hand: ")
    assert "from line 4 cannot be read" in issue


@pytest.mark.parametrize(
    ("source", "subjects"),
    [
        ('BashOperator(task_id="t", **load())\n', ["task t at line 2"]),
        ('BashOperator(task_id="t", default_args=load())\n', ["task t at line 2"]),
        ('BashOperator(task_id="t", task_group=load())\n', ["task t at line 2"]),
        (
            'with TaskGroup("g", default_args=load()):\n    BashOperator(task_id="t")\n    BashOperator(task_id="u")\n',
            ["task t at line 3", "task u at line 4"],
        ),
    ],
)
def test_one_issue_for_each_task_that_is_affected(source: str, subjects: list[str]) -> None:
    issues = list(unchecked_settings(_analyze(source)))

    assert [issue.split("check the ")[1].split(" by hand")[0] for issue in issues] == subjects


@pytest.mark.parametrize(
    "source",
    [
        'DAG("a")\nBashOperator(task_id="t")\n',
        'DAG("a", default_args=None)\n',
        'ARGS = {"owner": "x"}\nDAG("a", default_args=ARGS, **{"catchup": False})\n',
    ],
)
def test_no_issue_when_every_part_is_read(source: str) -> None:
    assert list(unchecked_settings(_analyze(source))) == []


def test_keys_written_after_an_unreadable_part_are_read() -> None:
    model = _analyze('DAG("a", default_args={"owner": "x", **load(), "retries": 2})\n')

    assert model.dags[0].defaults == {"owner": "x", "retries": 2}
    assert model.dags[0].unread == (2,)


RETRY_BOUNDS = {"kind": "retry-bounds", "min_retries": 1, "max_retries": 3, "min_delay_seconds": 0}


def _scan(root: Path, build_repository: Callable[[Path], Path], source: str) -> ScanReport:
    build_repository(root)
    (root / "dags" / "violations.py").write_text(source, encoding="utf-8")
    yaml = YAML(typ="safe")
    pack = yaml.load(root / "policies" / "pack.yaml")  # pyright: ignore[reportUnknownMemberType]
    for policy in pack["policies"]:
        if policy["id"] == "AIR-DET-004":
            policy["configuration"] = RETRY_BOUNDS
    with (root / "policies" / "pack.yaml").open("w", encoding="utf-8") as stream:
        yaml.dump(pack, stream)  # pyright: ignore[reportUnknownMemberType]
    return scan_repository(root)


def test_a_scan_reports_the_issue_and_stays_complete(tmp_path: Path, build_repository: Callable[[Path], Path]) -> None:
    report = _scan(tmp_path, build_repository, IMPORTS + 'DAG("a", default_args=load())\n')

    [issue] = [issue for issue in report.issues if issue.code == "SETTINGS_NOT_CHECKED"]
    assert (issue.fatal, issue.phase, issue.path) == (False, "analysis", Path("dags/violations.py"))
    assert "line 2" in issue.message
    assert report.complete


def test_the_issue_does_not_change_the_exit_code(tmp_path: Path, build_repository: Callable[[Path], Path]) -> None:
    build_repository(tmp_path)
    dag = tmp_path / "dags" / "violations.py"
    outcomes: list[tuple[int, bool]] = []
    for arguments in ("", ", **load()"):
        dag.write_text(f'{IMPORTS}BashOperator(task_id="t"{arguments})\n', encoding="utf-8")
        result = CliRunner().invoke(app, ["scan", "--path", str(tmp_path)])
        outcomes.append((result.exit_code, "SETTINGS_NOT_CHECKED" in result.stdout))

    assert outcomes == [(0, False), (0, True)]


@pytest.mark.parametrize(
    ("source", "policy_id"),
    [
        ('DAG("a", **load())\n', "AIR-DET-002"),
        ('DAG("a", **{"tags": ["other"]})\n', "AIR-DET-002"),
        ('DAG("a", **{"catchup": True})\n', "AIR-DET-008"),
        ('BashOperator(task_id="t", **load())\n', "AIR-DET-004"),
        ('BashOperator(task_id="t", **{"retries": 9})\n', "AIR-DET-004"),
        ('BashOperator(task_id="t", **{"execution_timeout": None})\n', "AIR-DET-003"),
    ],
)
def test_a_fix_is_manual_where_the_call_may_already_give_the_setting(
    tmp_path: Path, build_repository: Callable[[Path], Path], source: str, policy_id: str
) -> None:
    report = _scan(tmp_path, build_repository, IMPORTS + source)

    [found] = [item for item in report.findings if item.policy_id == policy_id and item.status == "FAIL"]
    assert found.fix is not None
    assert found.fix.action is RemediationAction.MANUAL


def test_a_setting_written_in_the_call_can_still_be_fixed_next_to_an_unread_part(
    tmp_path: Path, build_repository: Callable[[Path], Path]
) -> None:
    report = _scan(tmp_path, build_repository, IMPORTS + 'BashOperator(task_id="t", retries=9, **load())\n')

    [found] = [item for item in report.findings if item.policy_id == "AIR-DET-004"]
    assert found.fix is not None
    assert found.fix.action is RemediationAction.SET_KWARG


@pytest.mark.parametrize(
    ("base", "failed", "issues"),
    [
        ('BASE = {"owner": "platform"}\n', False, 0),
        ("from shared import BASE\n", True, 1),
        ("BASE = load()\n", True, 1),
    ],
    ids=["read", "imported", "from a call"],
)
def test_an_owner_inside_an_unpacked_dict_is_not_written_over(
    tmp_path: Path, build_repository: Callable[[Path], Path], base: str, failed: bool, issues: int
) -> None:
    source = IMPORTS + base + 'DAG("a", default_args={**BASE, "retries": 1}, tags=["domain:data", "owner:platform"])\n'

    report = _scan(tmp_path, build_repository, source)
    run_fix(tmp_path, apply=True)

    owner = [item for item in report.findings if item.policy_id == "AIR-DET-001" and item.status == "FAIL"]
    assert bool(owner) is failed
    assert all(item.fix is not None and item.fix.action is RemediationAction.MANUAL for item in owner)
    assert [issue.code for issue in report.issues] == ["SETTINGS_NOT_CHECKED"] * issues
    fixed = (tmp_path / "dags" / "violations.py").read_text(encoding="utf-8")
    assert 'default_args={**BASE, "retries": 1}' in fixed


@pytest.mark.parametrize("value", ["load()", "N * 5"])
@pytest.mark.parametrize(
    "task",
    [
        "BashOperator(task_id='t', default_args={'retries': VALUE})\n",
        "@task(default_args={'retries': VALUE})\ndef t(): pass\n",
        "with TaskGroup('g', default_args={'retries': VALUE}):\n    BashOperator(task_id='t')\n",
    ],
    ids=["operator", "taskflow", "group"],
)
def test_a_setting_that_cannot_be_read_in_the_default_args_of_a_task_is_reported(task: str, value: str) -> None:
    source = "N = 1\nif load():\n    N = 3\n" + task.replace("VALUE", value)

    [issue] = unchecked_settings(_analyze(source))

    assert issue.startswith("check the task t at line ")
    assert "retries in the default_args of the task or its task group cannot be read" in issue


def test_no_issue_for_a_default_that_the_task_sets_itself_or_that_no_check_reads() -> None:
    source = "BashOperator(task_id='t', retries=1, default_args={'retries': load(), 'owner': load()})\n"

    assert list(unchecked_settings(_analyze(source))) == []
