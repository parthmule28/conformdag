"""``fix --apply`` through the CLI changes the reported setting and nothing else, and the result runs."""

import runpy
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from shutil import copyfile
from types import ModuleType

import pytest
from typer.testing import CliRunner

from conformdag.cli import app
from conformdag.fixing import engine as engine_module
from conformdag.models import FindingStatus, RunIssue, ScanReport
from conformdag.scan import scan_repository

OWNED = 'default_args={"owner": "platform"}'
TAGGED = 'tags=["domain:data", "owner:platform"]'
GOOD = f"{OWNED}, {TAGGED}"
IMPORTS = "from airflow.providers.standard.operators.bash import BashOperator\nfrom airflow.sdk import DAG, task\n"


@dataclass(frozen=True)
class Fixed:
    exit_code: int
    log: str
    files: dict[str, str]

    @property
    def source(self) -> str:
        return self.files["dag"]

    def residuals(self) -> list[str]:
        return [line for line in self.log.splitlines() if line.startswith("residual: ")]


def repository(
    root: Path, sources: str | Mapping[str, str], pack: Callable[[str], str] | None = None
) -> dict[str, str]:
    """Write the sources into a repository with the shipped pack, or a changed copy of it."""
    files = {"dag": sources} if isinstance(sources, str) else dict(sources)
    for directory in ("dags", "policies", "standards"):
        (root / directory).mkdir(exist_ok=True)
    shipped = Path("policies/pack.yaml").read_text(encoding="utf-8")
    (root / "policies/pack.yaml").write_text(pack(shipped) if pack else shipped, encoding="utf-8")
    copyfile("standards/dag-authoring.md", root / "standards/dag-authoring.md")
    (root / "conformdag.yaml").write_text('config_version: "1"\n', encoding="utf-8")
    for name, content in files.items():
        (root / "dags" / f"{name}.py").write_bytes(content.encode("utf-8"))
    return files


def fix(root: Path, sources: str | Mapping[str, str], *options: str, pack: Callable[[str], str] | None = None) -> Fixed:
    """Write the repository and run ``fix --apply`` on it."""
    files = repository(root, sources, pack)
    result = CliRunner().invoke(app, ["fix", "--path", str(root), "--apply", *options])
    fixed = {name: (root / "dags" / f"{name}.py").read_bytes().decode("utf-8") for name in files}
    return Fixed(result.exit_code, result.stderr, fixed)


def run(path: Path, monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Execute a DAG file against stand-ins for Airflow and return the ``retries`` of each task it makes."""
    retries: list[object] = []

    class Dag:
        def __init__(self, *_args: object, **_settings: object) -> None:
            pass

        def __enter__(self) -> "Dag":
            return self

        def __exit__(self, *_error: object) -> None:
            return None

    class Operator:
        def __init__(self, **settings: object) -> None:
            retries.append(settings.get("retries"))

    def taskflow(**settings: object) -> Callable[[object], Callable[[], None]]:
        def decorate(_function: object) -> Callable[[], None]:
            return lambda: retries.append(settings.get("retries"))

        return decorate

    stubs: dict[str, dict[str, object]] = {
        "airflow.sdk": {"DAG": Dag, "task": taskflow},
        "airflow.providers.standard.operators.bash": {"BashOperator": Operator},
    }
    for name, members in stubs.items():
        parts = name.split(".")
        for depth in range(1, len(parts) + 1):
            monkeypatch.setitem(sys.modules, ".".join(parts[:depth]), ModuleType(".".join(parts[:depth])))
        for member, value in members.items():
            setattr(sys.modules[name], member, value)
    runpy.run_path(str(path))
    return retries


RETRIES = f'{IMPORTS}with DAG("a", {GOOD}):\n    BashOperator(task_id="t", bash_command="true", retries=50)\n'


def test_each_file_is_verified_on_its_own(tmp_path: Path) -> None:
    files = {
        "dag": RETRIES + '    BashOperator(task_id="u", bash_command="true", retries=COUNT)\n',
        "broken": "def broken(:\n",
        "computed": f'{IMPORTS}with DAG("b", default_args=build(), {TAGGED}):\n    pass\n',
    }

    fixed = fix(tmp_path, files)

    assert fixed.exit_code == 3, fixed.log
    assert fixed.files == {**files, "dag": files["dag"].replace("retries=50", "retries=5")}
    [residual] = fixed.residuals()
    assert residual.startswith("residual: AIR-DET-001 dags/computed.py:3 ")


def test_a_file_that_does_not_parse_is_named_next_to_the_fixes(tmp_path: Path) -> None:
    fixed = fix(tmp_path, {"dag": RETRIES, "broken": "def broken(:\n"})

    assert fixed.exit_code == 3, fixed.log
    assert "retries=5" in fixed.source
    assert "not checked: dags/broken.py [PARSE_ERROR] run conformdag scan for details" in fixed.log.splitlines()


@pytest.mark.parametrize(
    ("source", "unchecked"),
    [
        pytest.param('PASSWORD = "quarterly_numbers" =\n', ["dags/dag.py [PARSE_ERROR]"], id="does not parse"),
        pytest.param(
            f'from datetime import timedelta\nfrom helpers import DAYS\n{IMPORTS}with DAG("a", {GOOD}):\n'
            '    BashOperator(task_id="t", bash_command="true", execution_timeout=timedelta(days=DAYS))\n',
            ["[EVALUATION_ERROR]"],
            id="an issue without a path",
        ),
        pytest.param(
            f'from helpers import CATCHUP\n{IMPORTS}dag = DAG("a", {GOOD}, catchup=CATCHUP)\n',
            [],
            id="an issue that is not fatal",
        ),
    ],
)
def test_fix_says_what_it_could_not_check(tmp_path: Path, source: str, unchecked: list[str]) -> None:
    fixed = fix(tmp_path, source)

    assert fixed.exit_code == (3 if unchecked else 0), fixed.log
    *lines, summary = (line for line in fixed.log.splitlines() if not line.startswith("not fixable: "))
    assert lines == [f"not checked: {item} run conformdag scan for details" for item in unchecked]
    assert summary.startswith("fix applied: 0 verified patch(es), ") and summary.endswith(", 0 residual")


def test_a_value_the_check_cannot_read_does_not_stop_the_other_fixes(tmp_path: Path) -> None:
    source = (
        f'from datetime import timedelta\nfrom helpers import DAYS\n{IMPORTS}with DAG("a", {OWNED}):\n'
        '    BashOperator(task_id="t", bash_command="true", execution_timeout=timedelta(days=DAYS))\n'
    )

    fixed = fix(tmp_path, source)

    assert fixed.exit_code == 3, fixed.log
    assert fixed.source == source.replace(OWNED, f'{OWNED}, tags=["domain:analytics", "owner:platform"]')


@pytest.mark.parametrize(
    ("setup", "arguments", "refused"),
    [
        pytest.param('TAGS = ["domain:data"]\n', f"{OWNED}, tags=TAGS", ["AIR-DET-002"], id="tags"),
        pytest.param(
            "from helpers import ARGS\n",
            'default_args=ARGS, tags=["domain:data"]',
            ["AIR-DET-001", "AIR-DET-002"],
            id="default_args from another file",
        ),
    ],
)
def test_a_refused_finding_does_not_hold_back_the_timeout(
    tmp_path: Path, setup: str, arguments: str, refused: list[str]
) -> None:
    source = (
        f'{IMPORTS}from datetime import timedelta\n{setup}with DAG("a", {arguments}):\n'
        '    BashOperator(task_id="t", bash_command="true", execution_timeout=timedelta(days=9))\n'
    )

    fixed = fix(tmp_path, source)

    assert fixed.exit_code == 1, fixed.log
    assert fixed.source == source.replace("timedelta(days=9)", "timedelta(seconds=86400)")
    assert "applied: dags/dag.py" in fixed.log
    assert [line.split()[1] for line in fixed.residuals()] == refused


def test_a_refused_owner_does_not_hold_back_catchup(tmp_path: Path) -> None:
    source = f'{IMPORTS}ARGS = build()\ndag = DAG("a", default_args=ARGS, {TAGGED}, catchup=True)\n'

    fixed = fix(tmp_path, source)

    assert fixed.exit_code == 1, fixed.log
    assert fixed.source == source.replace("catchup=True", "catchup=False")
    [residual] = fixed.residuals()
    assert residual.startswith("residual: AIR-DET-001 dags/dag.py:4 [required-owner] ")


def test_a_refusal_in_a_later_pass_leaves_the_file_and_lists_each_of_its_findings(tmp_path: Path) -> None:
    refused_late = (
        f'{IMPORTS}from datetime import timedelta\nwith DAG("a", {OWNED}, catchup=True):\n'
        '    BashOperator(task_id="t", bash_command="true", retries=50, retry_delay=timedelta(\n'
        "        seconds=99999,  # long on purpose\n"
        "    ))\n"
    )
    # A second file that needs two passes too, so that the loop goes on after the first is given up.
    files = {"dag": refused_late, "other": RETRIES.replace("retries=50", "retries=50, retry_delay=99999")}

    fixed = fix(tmp_path, files)

    assert fixed.exit_code == 1, fixed.log
    assert fixed.files["dag"] == refused_late
    assert "retries=5, retry_delay=timedelta(seconds=3600)" in fixed.files["other"]
    catchup, retry, tags = sorted(
        fixed.residuals(), key=lambda line: ("AIR-DET-008", "AIR-DET-004", "AIR-DET-002").index(line.split()[1])
    )
    assert all(" unresolved after 2 iteration(s): " in line for line in (catchup, retry, tags))
    assert retry.startswith("residual: AIR-DET-004 dags/dag.py:5 ") and "holds a comment" in retry
    for held in (catchup, tags):
        assert held.endswith("the AIR-DET-004 fix was refused, so this file was not changed; make the change by hand")


def test_a_refused_task_is_not_taken_up_again_beside_one_that_needs_a_second_pass(tmp_path: Path) -> None:
    source = (
        f'{IMPORTS}KW = {{"queue": "q"}}\nwith DAG("a", default_args={{"owner": "platform", "retries": 50}}, {TAGGED}):\n'
        '    [BashOperator(task_id="p", **KW), BashOperator(task_id="q", retries=50, retry_delay=99999)]\n'
    )

    fixed = fix(tmp_path, source)

    assert fixed.exit_code == 1, fixed.log
    assert fixed.source == source.replace(IMPORTS, f"{IMPORTS}from datetime import timedelta\n").replace(
        "retries=50, retry_delay=99999", "retries=5, retry_delay=timedelta(seconds=3600)"
    )
    [residual] = fixed.residuals()
    assert "unpacks a mapping" in residual


def test_every_finding_of_a_file_left_unchanged_is_listed(tmp_path: Path) -> None:
    source = RETRIES.replace("retries=50", "retries=50, retry_delay=99999")
    source += '    BashOperator(task_id="u", bash_command="true", retries=50, retry_delay=99999)\n'

    fixed = fix(tmp_path, source, "--max-iterations", "1")

    assert fixed.source == source
    assert [line.split()[1:3] for line in fixed.residuals()] == [
        ["AIR-DET-004", "dags/dag.py:4"],
        ["AIR-DET-004", "dags/dag.py:5"],
    ]
    assert "2 residual" in fixed.log


def test_a_file_that_a_fix_does_not_settle_is_left_alone_with_the_reason(tmp_path: Path) -> None:
    source = RETRIES.replace("retries=50", "retries=50, retry_delay=99999")

    fixed = fix(tmp_path, source, "--max-iterations", "1")

    assert fixed.exit_code == 1, fixed.log
    assert fixed.source == source
    assert fixed.residuals() == [
        "residual: AIR-DET-004 dags/dag.py:4 [retry-bounds] unresolved after 1 iteration(s): "
        "still reported after the change, so this file was not changed; make the change by hand"
    ]


@pytest.mark.parametrize(
    ("news", "reason"),
    [
        pytest.param("finding", "the change would add a new AIR-DET-003 finding", id="a finding on the file"),
        pytest.param("PARSE_ERROR", "the patched file could not be scanned: PARSE_ERROR", id="an issue on the file"),
        pytest.param("RUFF_UNAVAILABLE", "scan is incomplete: RUFF_UNAVAILABLE", id="an issue of the whole re-scan"),
    ],
)
def test_nothing_is_applied_when_the_rescan_shows_something_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, news: str, reason: str
) -> None:
    real_scan = engine_module.scan_repository

    def rescan(repository: Path, policy_pack: Path | None = None) -> ScanReport:
        report = real_scan(repository, policy_pack)
        if repository == tmp_path.resolve():
            return report
        if news == "finding":
            found = next(item for item in report.findings if item.location.file == Path("dags/dag.py"))
            extra = found.model_copy(update={"policy_id": "AIR-DET-003", "status": FindingStatus.ERROR})
            return report.model_copy(update={"findings": [*report.findings, extra]})
        path = Path("dags/dag.py") if news == "PARSE_ERROR" else None
        issue = RunIssue(code=news, message="quarterly_numbers", phase="analysis", path=path, fatal=True)
        return report.model_copy(update={"complete": False, "issues": [*report.issues, issue]})

    monkeypatch.setattr(engine_module, "scan_repository", rescan)

    fixed = fix(tmp_path, RETRIES)

    assert fixed.exit_code == 1, fixed.log
    assert fixed.source == RETRIES
    [residual] = fixed.residuals()
    assert reason in residual
    assert "by hand" in residual
    assert "quarterly_numbers" not in fixed.log


def test_a_task_without_a_finding_is_left_alone_when_the_fix_adds_an_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = (
        f"{IMPORTS}\n"
        f'with DAG("a", {GOOD}):\n'
        '    BashOperator(task_id="slow", bash_command="true", retry_delay=99999)\n'
        '    BashOperator(task_id="fine", bash_command="true", retries=1)\n'
        "\n"
        "    @task(retries=50)\n"
        "    def flow():\n"
        "        return 1\n"
        "\n"
        "    flow()\n"
    )

    fixed = fix(tmp_path, source)

    assert fixed.exit_code == 0, fixed.log
    assert fixed.source == source.replace(IMPORTS, f"{IMPORTS}from datetime import timedelta\n").replace(
        "retry_delay=99999", "retry_delay=timedelta(seconds=3600)"
    ).replace("@task(retries=50)", "@task(retries=5)")
    assert run(tmp_path / "dags/dag.py", monkeypatch) == [None, 1, 5]


@pytest.mark.parametrize(
    ("body", "before", "after"),
    [
        pytest.param(
            f'with DAG("a", {GOOD}):\n'
            '    BashOperator(task_id="t", bash_command="true", retries=1)\n'
            f'with DAG("b", {GOOD}):\n'
            '    BashOperator(task_id="t", bash_command="true", retries=50)\n',
            "retries=50",
            "retries=5",
            id="second of two tasks with one task_id",
        ),
        pytest.param(
            f'dag = DAG("a", {GOOD})\ndag = DAG("b", {OWNED})\n',
            f'DAG("b", {OWNED})',
            f'DAG("b", {OWNED}, tags=["domain:analytics", "owner:platform"])',
            id="second of two DAGs in one variable",
        ),
        pytest.param(
            f'with DAG("a", {GOOD}) as first, DAG("b", {OWNED}) as second:\n    pass\n',
            f'DAG("b", {OWNED})',
            f'DAG("b", {OWNED}, tags=["domain:analytics", "owner:platform"])',
            id="two DAGs on one line",
        ),
        pytest.param(
            f'dag = DAG("a", {GOOD}, catchup=False)\ndag = DAG("b", {GOOD}, catchup=True)\n',
            "catchup=True",
            "catchup=False",
            id="catchup on the second of two DAGs",
        ),
        pytest.param(
            'IDS = ["p", "q"]\n'
            f'with DAG("a", {GOOD}):\n'
            '    BashOperator(task_id=IDS[0], bash_command="true", retries=1)\n'
            '    BashOperator(task_id=IDS[1], bash_command="true", retries=50)\n',
            "retries=50",
            "retries=5",
            id="operator whose task_id is computed",
        ),
        pytest.param(
            f'with DAG("a", {GOOD}):\n'
            '    [BashOperator(task_id="p", retries=50), BashOperator(task_id="q", retries=1)]\n',
            "retries=50",
            "retries=5",
            id="two tasks on one line",
        ),
    ],
)
def test_the_reported_call_is_the_one_fixed(tmp_path: Path, body: str, before: str, after: str) -> None:
    source = IMPORTS + body

    fixed = fix(tmp_path, source)

    assert fixed.exit_code == 0, fixed.log
    assert fixed.source == source.replace(before, after)


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        pytest.param(
            f'IDS = ["p", "q"]\nwith DAG("a", {GOOD}):\n'
            "    [BashOperator(task_id=IDS[0], retries=1), BashOperator(task_id=IDS[1], retries=50)]\n",
            "more than one task on line 5 matches",
            id="tasks",
        ),
        pytest.param(f'[DAG("a", {GOOD}), DAG("b", {OWNED})]\n', "more than one DAG call matches", id="DAGs"),
    ],
)
def test_a_line_with_two_calls_that_no_name_tells_apart_is_refused(tmp_path: Path, body: str, reason: str) -> None:
    source = IMPORTS + body

    fixed = fix(tmp_path, source)

    assert fixed.exit_code == 1, fixed.log
    assert fixed.source == source
    [residual] = fixed.residuals()
    assert reason in residual
    assert "by hand" in residual


@pytest.mark.parametrize(
    ("decorator", "setting", "expected"),
    [
        pytest.param("@task", '"retries": 50', "@task(retries=5)", id="bare, retries"),
        pytest.param("@task()", '"retries": 50', "@task(retries=5)", id="empty call, retries"),
        pytest.param(
            "@task",
            '"execution_timeout": timedelta(days=3)',
            "@task(execution_timeout=timedelta(seconds=86400))",
            id="bare, timeout",
        ),
        pytest.param(
            "@task(task_id='t')",
            '"execution_timeout": timedelta(days=3)',
            "@task(task_id='t', execution_timeout=timedelta(seconds=86400))",
            id="call, timeout",
        ),
    ],
)
def test_a_decorated_task_is_fixed_on_its_decorator(
    tmp_path: Path, decorator: str, setting: str, expected: str
) -> None:
    source = (
        f"from datetime import timedelta\n{IMPORTS}"
        f'with DAG("a", default_args={{"owner": "platform", {setting}}}, {TAGGED}):\n'
        f"    {decorator}\n    def flow():\n        return 1\n"
    )

    fixed = fix(tmp_path, source)

    assert fixed.exit_code == 0, fixed.log
    assert fixed.source == source.replace(f"    {decorator}\n", f"    {expected}\n")


@pytest.mark.parametrize(
    ("value", "replacement"),
    [
        pytest.param("timedelta(days=3,\n        hours=1)", "timedelta(\n        seconds=86400)", id="two lines"),
        pytest.param(
            "timedelta(\n        days=3,\n    )", "timedelta(\n        seconds=86400\n    )", id="three lines"
        ),
        pytest.param(
            "timedelta(\n        days=3,\n        hours=1,\n    )",
            "timedelta(\n        seconds=86400\n\n    )",
            id="four lines",
        ),
    ],
)
def test_a_value_on_several_lines_keeps_its_shape_and_the_lines_below(
    tmp_path: Path, value: str, replacement: str
) -> None:
    source = (
        f'from datetime import timedelta\n{IMPORTS}with DAG("a", {GOOD}):\n'
        f'    BashOperator(task_id="t", execution_timeout={value})\n'
        '    BashOperator(task_id="u", retries=50)\n'
    )

    fixed = fix(tmp_path, source)

    assert fixed.exit_code == 0, fixed.log
    assert fixed.source == source.replace(value, replacement).replace("retries=50", "retries=5")


def test_a_value_that_holds_a_comment_is_left_for_a_person(tmp_path: Path) -> None:
    source = (
        f'from datetime import timedelta\n{IMPORTS}with DAG("a", {GOOD}):\n'
        '    BashOperator(task_id="t", execution_timeout=timedelta(\n'
        "        days=3,  # the backfill takes long\n"
        "    ))\n"
    )

    fixed = fix(tmp_path, source)

    assert fixed.exit_code == 1, fixed.log
    assert fixed.source == source
    [residual] = fixed.residuals()
    assert "holds a comment" in residual and "by hand" in residual


@pytest.mark.parametrize(
    ("body", "setting"),
    [
        pytest.param(
            'KW = {"queue": "q"}\n'
            f'with DAG("a", default_args={{"owner": "platform", "retries": 50}}, {TAGGED}):\n'
            '    BashOperator(task_id="t", **KW)\n',
            "retries",
            id="task",
        ),
        pytest.param(f'KW = {{"description": "d"}}\ndag = DAG("a", {OWNED}, **KW)\n', "tags", id="DAG"),
    ],
)
def test_a_keyword_is_not_added_beside_an_unpacked_mapping(tmp_path: Path, body: str, setting: str) -> None:
    source = IMPORTS + body

    fixed = fix(tmp_path, source)

    assert fixed.exit_code == 1, fixed.log
    assert fixed.source == source
    [residual] = fixed.residuals()
    assert f"unpacks a mapping that may already set {setting}" in residual


DELAYED = f'with DAG("a", {GOOD}):\n    BashOperator(task_id="t", bash_command="true", retries=1, retry_delay=99999)\n'
IN_A_FUNCTION = (
    "def make():\n"
    + "".join(f"    {line}\n" for line in DELAYED.splitlines())
    + "    return 1\n\n\nmade = make()\nimport os\n"
)


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(f"{IMPORTS}{DELAYED}import os\n", id="an import below the DAG"),
        pytest.param(f"{IMPORTS}{DELAYED}import json\nprint(json.dumps({{}}))\n", id="an import after the first use"),
        pytest.param(
            f"{IMPORTS}def later():\n    from datetime import timedelta\n    return timedelta(1)\n\n\n{DELAYED}",
            id="imported in a function",
        ),
        pytest.param(
            f"from typing import TYPE_CHECKING\n{IMPORTS}if TYPE_CHECKING:\n    from datetime import timedelta\n{DELAYED}",
            id="imported for type checkers",
        ),
        pytest.param(f"{IMPORTS}{DELAYED}from datetime import timedelta\n", id="imported below the DAG"),
        pytest.param(f"{IMPORTS}from datetime import timedelta as td\n{DELAYED}", id="imported under another name"),
        pytest.param(IMPORTS + IN_A_FUNCTION, id="a DAG built in a function"),
        pytest.param(
            "try:\n    from airflow.sdk import DAG\nexcept ImportError:\n    from airflow import DAG\n"
            f"from airflow.providers.standard.operators.bash import BashOperator\n{DELAYED}",
            id="imports in try",
        ),
        pytest.param(
            "from airflow.sdk import (\n    DAG,\n)\n"
            f"from airflow.providers.standard.operators.bash import (\n    BashOperator,\n)\n{DELAYED}",
            id="parenthesised imports",
        ),
        pytest.param(
            "from airflow.sdk import DAG\n"
            f"from airflow.providers.standard.operators.bash import BashOperator; X = 1\n{DELAYED}",
            id="code on the import line",
        ),
        pytest.param(
            "import airflow.sdk as sdk\nimport airflow.providers.standard.operators.bash as bash\n"
            + DELAYED.replace("DAG(", "sdk.DAG(").replace("BashOperator(", "bash.BashOperator("),
            id="module imports",
        ),
        pytest.param(f'"""Doc."""\nfrom __future__ import annotations\n{IMPORTS}{DELAYED}', id="docstring and future"),
    ],
)
def test_the_file_runs_after_a_fix_that_needs_timedelta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    fixed = fix(tmp_path, source)

    assert fixed.exit_code == 0, fixed.log
    assert "retry_delay=timedelta(seconds=3600)" in fixed.source
    assert (
        fixed.source.count("from datetime import timedelta\n") == source.count("from datetime import timedelta\n") + 1
    )
    assert run(tmp_path / "dags/dag.py", monkeypatch) == [1]


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(f"{IMPORTS}def timedelta(**_):\n    return None\n\n\n{DELAYED}", id="a function of that name"),
        pytest.param(f"{IMPORTS}from datetime import timedelta\ndel timedelta\n{DELAYED}", id="deleted"),
        pytest.param(f"{IMPORTS}from pandas import Timedelta as timedelta\n{DELAYED}", id="another import"),
        pytest.param(f"from datetime import timedelta\nfrom helpers import *\n{IMPORTS}{DELAYED}", id="a star import"),
    ],
)
def test_timedelta_is_not_written_where_the_name_means_something_else(tmp_path: Path, source: str) -> None:
    fixed = fix(tmp_path, source)

    assert fixed.exit_code == 1, fixed.log
    assert fixed.source == source
    [residual] = fixed.residuals()
    assert "timedelta may not stay datetime.timedelta in this file, so set retry_delay by hand" in residual


ADDED_TAGS = '"domain:analytics", "owner:platform"'


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param(
            'with DAG("a",):\n    pass\n',
            'with DAG("a", default_args={"owner": "analytics"}, tags=["domain:analytics", "owner:analytics"],):\n    pass\n',
            id="a trailing comma and no keyword",
        ),
        pytest.param(
            f'with DAG("a", {OWNED}, description=("d")):\n    BashOperator(task_id=("t"), retries=(50))\n',
            f'with DAG("a", {OWNED}, description=("d"), tags=[{ADDED_TAGS}]):\n'
            '    BashOperator(task_id=("t"), retries=(5))\n',
            id="last values in parentheses",
        ),
        pytest.param(
            f'with DAG("é数据", description="Übersicht", {OWNED}, tags=["équipe:é"]):\n'
            '    BashOperator(task_id="données", bash_command="echo é", retries=50)\n',
            f'with DAG("é数据", description="Übersicht", {OWNED}, tags=["équipe:é", {ADDED_TAGS}]):\n'
            '    BashOperator(task_id="données", bash_command="echo é", retries=5)\n',
            id="text that is not ASCII",
        ),
        pytest.param(
            f'with DAG("a", {OWNED}, tags=[("x")]):\n    pass\n',
            f'with DAG("a", {OWNED}, tags=[("x"), {ADDED_TAGS}]):\n    pass\n',
            id="a tag in parentheses",
        ),
        pytest.param(
            f'with DAG("a", {OWNED}, tags=[\n    "x",  # why\n]):\n    pass\n',
            f'with DAG("a", {OWNED}, tags=[\n    "x",  # why\n    {ADDED_TAGS}]):\n    pass\n',
            id="a comment after the last tag",
        ),
        pytest.param(
            'ARGS = {"retries": 1}\nwith DAG("a", default_args=ARGS):\n    pass\n',
            'ARGS = {"retries": 1, "owner": "analytics"}\nwith DAG("a", default_args=ARGS, '
            'tags=["domain:analytics", "owner:analytics"]):\n    pass\n',
            id="the owner of a shared default_args",
        ),
    ],
)
def test_any_formatting_is_fixed(tmp_path: Path, before: str, after: str) -> None:
    fixed = fix(tmp_path, IMPORTS + before)

    assert fixed.exit_code == 0, fixed.log
    assert fixed.source == IMPORTS + after


@pytest.mark.parametrize(
    ("setup", "arguments", "reason"),
    [
        pytest.param("", f'{OWNED}, tags=("domain:data",)', "tags is not a list literal", id="a tuple"),
        pytest.param('T = ["domain:data"]\n', f"{OWNED}, tags=T", "tags is not a list literal", id="a name"),
        pytest.param('TEAM = "platform"\n', 'default_args={"owner": TEAM}', 'no "owner" string', id="computed owner"),
        pytest.param(
            "from helpers import OTHER\n",
            'default_args={"owner": "platform", **OTHER}',
            'no "owner" string',
            id="an owner that a mapping may replace",
        ),
    ],
)
def test_a_tags_fix_that_is_refused_says_why(tmp_path: Path, setup: str, arguments: str, reason: str) -> None:
    source = f'{IMPORTS}{setup}dag = DAG("a", {arguments})\n'

    fixed = fix(tmp_path, source)

    assert fixed.exit_code == 1, fixed.log
    assert fixed.source == source
    [residual] = fixed.residuals()
    assert reason in residual
    assert '"owner:<team>"' in residual and "by hand" in residual or "where it is built" in residual
    assert "platform" not in residual


def test_a_residual_names_the_line_of_its_finding(tmp_path: Path) -> None:
    source = f'{IMPORTS}TAGS = ["domain:data"]\na = DAG("a", {OWNED}, tags=TAGS)\nb = DAG("b", {OWNED}, tags=TAGS)\n'

    fixed = fix(tmp_path, source)

    assert [line.split(" unresolved ")[0] for line in fixed.residuals()] == [
        "residual: AIR-DET-002 dags/dag.py:4 [required-tags]",
        "residual: AIR-DET-002 dags/dag.py:5 [required-tags]",
    ]


def pattern_only_owners(pack: str) -> str:
    """Leave the owner policy with a pattern, so that it has no owner to propose."""
    return pack.replace("allowed_values: [platform, data-engineering, analytics]", 'allowed_pattern: "team-.*"')


@pytest.mark.parametrize(
    ("setup", "arguments", "pack"),
    [
        pytest.param(
            "from helpers import NAME\n", 'default_args={"owner": "bob"}, owner=NAME', None, id="refused owner fix"
        ),
        pytest.param(
            'ARGS = {"owner": "bob"}\nother = DAG("o", default_args=ARGS, owner="platform")\n',
            "default_args=ARGS",
            None,
            id="refused fix of a shared dict",
        ),
        pytest.param("", 'default_args={"owner": "bob"}', pattern_only_owners, id="no owner to propose"),
    ],
)
def test_no_owner_tag_is_written_while_the_owner_finding_is_open(
    tmp_path: Path, setup: str, arguments: str, pack: Callable[[str], str] | None
) -> None:
    source = (
        f'{IMPORTS}{setup}dag = DAG("a", {arguments}, tags=["domain:data"], catchup=True)\n'
        'ok = DAG("b", default_args={"owner": "team-data"}, tags=["domain:data"])\n'
    )
    if pack is None:
        source = source.replace("team-data", "platform")

    fixed = fix(tmp_path, source, pack=pack)

    assert fixed.exit_code == 1, fixed.log
    ok = source.splitlines(keepends=True)[-1]
    owner = "team-data" if pack else "platform"
    expected = source.replace("catchup=True", "catchup=False").replace(
        ok, ok.replace('"domain:data"', f'"domain:data", "owner:{owner}"')
    )
    assert fixed.source == expected
    refused = [line for line in fixed.residuals() if line.split()[1] == "AIR-DET-002"]
    assert refused and all("owner finding that is not fixed" in line for line in refused)
    assert "bob" not in fixed.log


def test_an_owner_tag_repeats_the_owner_that_the_same_fix_writes(tmp_path: Path) -> None:
    source = f'{IMPORTS}dag = DAG("a", default_args={{"owner": "bob"}}, tags=["domain:data"])\n'

    fixed = fix(tmp_path, source)

    assert fixed.exit_code == 0, fixed.log
    assert fixed.source == source.replace('"bob"', '"analytics"').replace(
        '"domain:data"', '"domain:data", "owner:analytics"'
    )


def test_without_an_owner_policy_the_tag_repeats_what_default_args_says(tmp_path: Path) -> None:
    source = f'{IMPORTS}dag = DAG("a", default_args={{"owner": "bob"}}, tags=["domain:data"])\n'

    fixed = fix(tmp_path, source, pack=lambda pack: pack.replace("status: ACTIVE", "status: DRAFT", 1))

    assert fixed.exit_code == 0, fixed.log
    assert fixed.source == source.replace('"domain:data"', '"domain:data", "owner:bob"')


def test_a_suppressed_owner_finding_keeps_its_name_out_of_the_tags(tmp_path: Path) -> None:
    source = f'{IMPORTS}dag = DAG("a", default_args={{"owner": "bob"}}, tags=["domain:data"], catchup=True)\n'
    repository(tmp_path, source)
    [owner] = [
        finding
        for finding in scan_repository(tmp_path, tmp_path / "policies/pack.yaml").findings
        if finding.policy_id == "AIR-DET-001"
    ]
    (tmp_path / ".conformdag").mkdir()
    (tmp_path / ".conformdag/suppressions.yaml").write_text(
        f"suppressions:\n  - fingerprint: {owner.fingerprint}\n    policy_id: AIR-DET-001\n"
        "    reason: handover\n    owner: platform\n"
        "    created_at: '2026-01-01T00:00:00Z'\n    expires_at: '2099-01-01T00:00:00Z'\n",
        encoding="utf-8",
    )

    fixed = fix(tmp_path, source)

    assert fixed.source == source.replace("catchup=True", "catchup=False")
    [residual] = fixed.residuals()
    assert residual.startswith("residual: AIR-DET-002 dags/dag.py:3 ") and "owner finding" in residual
