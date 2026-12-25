"""A name that may hold another value makes a setting doubtful, and changes no verdict.

The setting is then what every earlier release read: the value last assigned to the name. The report
says so, and no fix writes on the strength of it. Exit codes are those of 4fa50dd for the same file.
"""

from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conformdag.analysis import SourceFile, SourceModel, analyze_source
from conformdag.analysis.airflow import unchecked_settings
from conformdag.cli import app
from conformdag.fixing import run_fix
from conformdag.models import RemediationAction, ScanReport

HEAD = """from datetime import timedelta

import pendulum
from airflow.sdk import DAG
from shared import check

"""
TASK = """
with DAG("a", default_args={DEFAULTS}, tags=["domain:data", "owner:platform"], start_date=START):
    BashOperator(task_id="t", bash_command="true", {ARGUMENTS})
"""
START = "pendulum.datetime(2026, 1, 1, tz='UTC')"
OWNER = '{"owner": "platform"}'


def _source(setup: str, arguments: str = "retries=1", defaults: str = OWNER) -> str:
    task = TASK.replace("{DEFAULTS}", defaults).replace("{ARGUMENTS}", arguments).replace("START", START)
    return HEAD + setup + task


def _scan(root: Path, build_repository: Callable[[Path], Path], source: str) -> tuple[int, ScanReport]:
    build_repository(root)
    (root / "dags" / "violations.py").write_text(source, encoding="utf-8")
    result = CliRunner().invoke(app, ["scan", "--path", str(root)])
    return result.exit_code, ScanReport.model_validate_json(result.stdout[result.stdout.index("{") :])


BINDINGS = {
    "if": "N = 2\nif check():\n    N = 3\n",
    "if and else": "if check():\n    N = 2\nelse:\n    N = 3\n",
    "try": "try:\n    N = 2\nexcept KeyError:\n    N = 3\n",
    "augmented": "N = 1\nN += 1\n",
}
ARGS = 'ARGS = {"owner": "platform", "retries": 2}\n'
CASES: dict[str, tuple[str, str, str]] = {
    **{f"retries {name}": (setup, "retries=N", OWNER) for name, setup in BINDINGS.items()},
    **{
        f"default_args {name}": (setup, "queue='q'", '{"owner": "platform", "retries": N}')
        for name, setup in BINDINGS.items()
    },
    "dict bound twice": (ARGS + "if check():\n    " + ARGS, "queue='q'", "ARGS"),
    "dict changed in a branch": (ARGS + "if check():\n    ARGS['retries'] = 3\n", "queue='q'", "ARGS"),
    "dict printed": (ARGS + "print(ARGS)\n", "queue='q'", "ARGS"),
    "dict passed to a call": (ARGS + "check(ARGS)\n", "queue='q'", "ARGS"),
    "dict under two names": (ARGS + "OTHER = ARGS\n", "queue='q'", "ARGS"),
    "parameter hides the name": (
        ARGS.replace("ARGS", "default_args") + "def make(default_args):\n    check(default_args)\n",
        "queue='q'",
        "default_args",
    ),
}


@pytest.mark.parametrize(("setup", "arguments", "defaults"), CASES.values(), ids=CASES)
def test_a_doubtful_setting_passes_with_an_issue_and_is_not_fixed(
    tmp_path: Path, build_repository: Callable[[Path], Path], setup: str, arguments: str, defaults: str
) -> None:
    source = _source(setup, arguments, defaults)

    exit_code, report = _scan(tmp_path, build_repository, source)

    assert exit_code == 0, [finding.explanation for finding in report.findings if finding.status != "PASS"]
    [issue] = report.issues
    assert (issue.code, issue.fatal, issue.phase) == ("SETTINGS_NOT_CHECKED", False, "analysis")
    assert report.complete
    run_fix(tmp_path, apply=True)
    assert (tmp_path / "dags" / "violations.py").read_text(encoding="utf-8") == source


def test_the_issue_names_the_name_and_its_line(tmp_path: Path, build_repository: Callable[[Path], Path]) -> None:
    source = _source(BINDINGS["if"], "retries=N")
    line = next(number for number, text in enumerate(source.splitlines(), 1) if "retries=N" in text)

    _, report = _scan(tmp_path, build_repository, source)

    [issue] = report.issues
    assert f"retries depends on N (line {line})" in issue.message
    assert f"task t at line {line}" in issue.message


@pytest.mark.parametrize(
    ("setup", "arguments", "defaults"),
    [
        ("N = 2\nif check():\n    N = 99\n", "retries=N", OWNER),
        ('ARGS = {"owner": "platform", "retries": 99}\nprint(ARGS)\n', "queue='q'", "ARGS"),
    ],
    ids=["name", "dict"],
)
def test_a_doubtful_value_outside_the_bounds_still_fails_and_is_left_to_the_developer(
    tmp_path: Path, build_repository: Callable[[Path], Path], setup: str, arguments: str, defaults: str
) -> None:
    source = _source(setup, arguments, defaults)

    exit_code, report = _scan(tmp_path, build_repository, source)

    [failed] = [finding for finding in report.findings if finding.status == "FAIL"]
    assert exit_code == 1
    assert failed.policy_id == "AIR-DET-004"
    assert failed.fix is not None and failed.fix.action is RemediationAction.MANUAL
    run_fix(tmp_path, apply=True)
    assert (tmp_path / "dags" / "violations.py").read_text(encoding="utf-8") == source


def _model(source: str) -> SourceModel:
    model, issue = analyze_source(SourceFile(Path("dags/names.py"), "dags/names.py", source, "h" * 64))
    assert issue is None and model is not None
    return model


def _retries(source: str) -> tuple[object, bool]:
    [task] = _model("from shared import check\n" + source).tasks
    return task.values.get("retries"), task.doubtful("retries")


@pytest.mark.parametrize(
    ("source", "value"),
    [
        ("N = 1\nN = 2\nBashOperator(retries=N)\n", 2),
        ("N: int = 2\nBashOperator(retries=N)\n", 2),
        ("with DAG('a'):\n    N = 2\n    with TaskGroup('g'):\n        BashOperator(retries=N)\n", 2),
        ("N = 2\ndef make():\n    BashOperator(retries=N)\n", 2),
        ("N = 1\ndef make():\n    N = 2\n    BashOperator(retries=N)\n", 2),
        ("N = 2\ndef make(N):\n    pass\nBashOperator(retries=N)\n", 2),
    ],
)
def test_a_name_that_is_certain(source: str, value: int) -> None:
    assert _retries(source) == (value, False)


# The value is the one last assigned, as before.
@pytest.mark.parametrize(
    ("source", "value"),
    [
        ("N = 2\nfor item in items:\n    N = 3\nBashOperator(retries=N)\n", 3),
        ("N = 2\nwhile check():\n    N = 3\nBashOperator(retries=N)\n", 3),
        ("N = 2\nwith lock():\n    N = 3\nBashOperator(retries=N)\n", 3),
        ("N = 2\nmatch check():\n    case 1:\n        N = 3\nBashOperator(retries=N)\n", 3),
        ("N = 2\nif (N := 3):\n    pass\nBashOperator(retries=N)\n", 2),
        ("N = 2\ndel N\nBashOperator(retries=N)\n", 2),
        ("N = 2\nfrom shared import N\nBashOperator(retries=N)\n", 2),
        ("N = 2\nfrom shared import *\nBashOperator(retries=N)\n", 2),
        ("N = 2\ndef change():\n    global N\n    N = 9\nBashOperator(retries=N)\n", 9),
        ("N = 2\ndef make(N):\n    BashOperator(retries=N)\n", 2),
        ("N = 2\nmake = lambda N: BashOperator(retries=N)\n", 2),
        ("N = 2\n[BashOperator(retries=N) for N in items]\n", 2),
        ("N = 1\nN = 2\ndef make():\n    BashOperator(retries=N)\n", 2),
        ("N = 2\nclass Config:\n    N = 5\n    def make(self):\n        BashOperator(retries=N)\n", 5),
        ("N, M = 2, 3\nN = 2\nM = N = 3\nif check():\n    N = 4\nBashOperator(retries=N)\n", 4),
    ],
)
def test_a_name_that_is_not_certain(source: str, value: int) -> None:
    assert _retries(source) == (value, True)


@pytest.mark.parametrize(
    "use",
    [
        "OTHER = ARGS\n",
        "OTHER = THIRD = ARGS\n",
        "print(ARGS)\n",
        "check(ARGS)\n",
        "check(params=ARGS)\n",
        "check(default_args=ARGS)\n",
        "for key in ARGS:\n    pass\n",
        "HELD = [ARGS]\n",
        "HELD = {'a': ARGS}\n",
        "EITHER = ARGS or {}\n",
        "ARGS.pop('retries')\n",
        "ARGS.setdefault('retries', 2)\n",
        "del ARGS['retries']\n",
        "ARGS |= {'retries': 2}\n",
        "def change():\n    ARGS.clear()\n",
        "def change():\n    local = ARGS\n",
        "class Config:\n    ARGS['retries'] = 2\n",
    ],
)
def test_a_dict_with_any_other_use_is_doubtful_everywhere(use: str) -> None:
    dag = 'ARGS = {"retries": 1}\nDAG("a", default_args=ARGS)\n'

    for source in (dag + use, 'ARGS = {"retries": 1}\n' + use + 'DAG("a", default_args=ARGS)\n'):
        [record] = _model("from shared import check\n" + source).dags
        assert record.doubtful("retries") or "retries" in record.unresolved_defaults, source


@pytest.mark.parametrize(
    "use",
    [
        "OTHER = ARGS.copy()\n",
        "OTHER = dict(ARGS)\n",
        "OTHER = {**ARGS}\n",
        "OTHER = ARGS | {}\n",
        "N = ARGS['retries']\n",
        "N = ARGS.get('retries')\n",
        "DAG('b', default_args=ARGS)\n",
        "BashOperator(task_id='t', **ARGS)\n",
        "BashOperator(task_id='t', default_args=ARGS)\n",
    ],
)
def test_a_dict_that_is_only_read_is_certain(use: str) -> None:
    record = _model('ARGS = {"retries": 1}\n' + use + 'DAG("a", default_args=ARGS)\n').dags[-1]

    assert record.defaults == {"retries": 1}
    assert not record.doubts


@pytest.mark.parametrize(
    "change", ["ARGS['retries'] = 2\n", "ARGS.update({'retries': 2})\n", "ARGS.update(retries=2)\n"]
)
def test_a_change_in_straight_line_code_is_followed(change: str) -> None:
    before = _model('ARGS = {"retries": 1}\n' + change + 'DAG("a", default_args=ARGS)\n').dags[0]
    after = _model('ARGS = {"retries": 1}\nDAG("a", default_args=ARGS)\n' + change).dags[0]

    assert (before.defaults, before.doubts) == ({"retries": 2}, ())
    assert (after.defaults, after.doubts) == ({"retries": 1}, ())


@pytest.mark.parametrize("decorator", ["task", "task_group"])
def test_a_decorator_keeps_the_dict_it_is_given(decorator: str) -> None:
    body = "    pass\n" if decorator == "task" else "    BashOperator(task_id='t')\n"
    source = (
        f"ARGS = {{\"retries\": 1}}\n@{decorator}(default_args=ARGS)\ndef make():\n{body}ARGS['retries'] = 9\nmake()\n"
    )

    [changed] = _model(source).tasks
    [unchanged] = _model(source.replace("ARGS['retries'] = 9\n", "")).tasks

    assert not changed.defaults and changed.unread
    assert unchanged.defaults == {"retries": 1} and not unchanged.unread


@pytest.mark.parametrize(
    "arguments",
    ["default_args=load()", "default_args=ARGS", "**load()", "**ARGS"],
)
def test_nothing_is_written_where_an_unreadable_part_may_give_the_setting(
    tmp_path: Path, build_repository: Callable[[Path], Path], arguments: str
) -> None:
    source = _source('ARGS = {"retries": 2}\ncheck(ARGS)\n', arguments, '{"owner": "platform", "retries": 99}')

    exit_code, report = _scan(tmp_path, build_repository, source)

    failed = [finding for finding in report.findings if finding.status == "FAIL"]
    assert exit_code == 1 and failed
    assert all(finding.fix is None or finding.fix.action is RemediationAction.MANUAL for finding in failed)
    assert [issue.code for issue in report.issues] == ["SETTINGS_NOT_CHECKED"]
    run_fix(tmp_path, apply=True)
    assert (tmp_path / "dags" / "violations.py").read_text(encoding="utf-8") == source


def test_no_issue_for_a_setting_that_no_check_reads() -> None:
    source = (
        "from shared import load\n"
        "N = 1\nif load():\n    N = 2\n"
        'DAG("a", default_args={"depends_on_past": N})\n'
        'BashOperator(task_id="t", pool=N, env=load())\n'
    )

    assert list(unchecked_settings(_model(source))) == []


@pytest.mark.parametrize(
    "arguments",
    ["**{'retries': load()}", "**{**BASE, 'retries': N}", "default_args={**BASE, 'retries': N}"],
)
def test_what_nothing_read_before_does_not_become_an_error(
    tmp_path: Path, build_repository: Callable[[Path], Path], arguments: str
) -> None:
    setup = 'from shared import load\nBASE = {"retries": 2}\ncheck(BASE)\nN = 2\nif load():\n    N = 3\n'
    task = f'with DAG("a", default_args={OWNER}, tags=["domain:data", "owner:platform"], start_date={START}):\n'
    source = HEAD + setup + task + f'    BashOperator(task_id="t", bash_command="true", {arguments})\n'

    exit_code, report = _scan(tmp_path, build_repository, source)

    assert exit_code == 0, [finding.explanation for finding in report.findings if finding.status != "PASS"]
    assert [issue.code for issue in report.issues] == ["SETTINGS_NOT_CHECKED"]


def test_an_unread_key_of_an_unpacked_dict_in_default_args_does_not_become_an_error() -> None:
    [dag] = _model('BASE = {"retries": 2}\ncheck(BASE)\nDAG("a", default_args={**BASE})\n').dags

    assert "retries" not in dag.unresolved_defaults
    assert dag.unread


def test_a_task_that_may_override_its_dag_is_not_newly_failed_by_it(
    tmp_path: Path, build_repository: Callable[[Path], Path]
) -> None:
    setup = 'from shared import load\nARGS = {"owner": "platform", "retries": 2}\nARGS["retries"] = 99\n'
    task = 'with DAG("a", default_args=ARGS, tags=["domain:data", "owner:platform"], start_date=START):\n'
    source = HEAD + setup + task.replace("START", START) + '    BashOperator(task_id="t", **load())\n'

    exit_code, report = _scan(tmp_path, build_repository, source)

    assert exit_code == 0
    assert [issue.code for issue in report.issues] == ["SETTINGS_NOT_CHECKED"]


@pytest.mark.parametrize("unpacked", ["**load()", "**ARGS", "**{'retries': load()}"])
@pytest.mark.parametrize(
    ("group", "arguments"),
    [("default_args={'retries': 99}", ""), ("", "default_args={'retries': 99}, ")],
    ids=["group", "task"],
)
def test_a_default_that_an_unread_argument_may_replace_is_not_certain(
    tmp_path: Path, build_repository: Callable[[Path], Path], unpacked: str, group: str, arguments: str
) -> None:
    setup = "from shared import load\nARGS = {'retries': 2}\nload(ARGS)\n"
    dag = f'with DAG("a", default_args={OWNER}, tags=["domain:data", "owner:platform"], start_date={START}):\n'
    task = f'        BashOperator(task_id="t", bash_command="true", {arguments}{unpacked})\n'
    source = HEAD + setup + dag + f'    with TaskGroup("g", {group}):\n' + task

    exit_code, report = _scan(tmp_path, build_repository, source)

    assert exit_code == 0, [finding.explanation for finding in report.findings if finding.status != "PASS"]
    assert [issue.code for issue in report.issues] == ["SETTINGS_NOT_CHECKED"]


def test_a_doubtful_timeout_outside_the_bounds_is_left_to_the_developer(
    tmp_path: Path, build_repository: Callable[[Path], Path]
) -> None:
    setup = "LIMIT = timedelta(days=90)\nif check():\n    LIMIT = timedelta(days=91)\n"
    source = _source(setup, "retries=1, execution_timeout=LIMIT")

    exit_code, report = _scan(tmp_path, build_repository, source)

    [failed] = [finding for finding in report.findings if finding.status == "FAIL"]
    assert exit_code == 1
    assert failed.fix is not None and failed.fix.action is RemediationAction.MANUAL
    run_fix(tmp_path, apply=True)
    assert (tmp_path / "dags" / "violations.py").read_text(encoding="utf-8") == source


@pytest.mark.parametrize(
    ("first", "join"),
    [("['x']", "{0} + {0}"), ("['x']", "[*{0}, *{0}]"), ("'x'", "f'{{{0}}}{{{0}}}'")],
    ids=["lists", "unpacked lists", "text"],
)
def test_a_value_that_grows_too_large_is_unknown(first: str, join: str) -> None:
    # Each name doubles the one before. Without a limit the last would have a million entries.
    names = [f"A{index} = {join.format(f'A{index - 1}')}" for index in range(1, 21)]
    tags = "A20" if first.startswith("[") else "[A20]"

    [dag] = _model("\n".join([f"A0 = {first}", *names, f'DAG("a", tags={tags})'])).dags

    assert sum(map(len, dag.tags)) <= 10_000
    assert "tags" in dag.unknown or dag.doubtful("tags")
