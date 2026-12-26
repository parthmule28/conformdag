"""ConformDAG reads a setting as Airflow does, or says that it cannot tell.

Each shape in tests/fixtures/airflow_values is a DAG file, and recording.json holds what Airflow sees
in it. scripts/airflow_values.py makes the recording inside the Airflow image.
"""

import ast
import json
from pathlib import Path
from shutil import copyfile
from typing import Any, cast

import pytest
from ruamel.yaml import YAML

from conformdag.analysis import SourceFile, SourceModel, ValueState, analyze_source
from conformdag.checks.airflow.scheduling import (
    _doubtful,  # pyright: ignore[reportPrivateUsage]
    _effective_value,  # pyright: ignore[reportPrivateUsage]
)
from conformdag.fixing import run_fix

FIXTURES = Path(__file__).parent.parent / "fixtures" / "airflow_values"
RECORDING: dict[str, Any] = json.loads((FIXTURES / "recording.json").read_text(encoding="utf-8"))["shapes"]
SHAPES = sorted(path.name.removesuffix(".py.txt") for path in (FIXTURES / "shapes").glob("*.py.txt"))
UNKNOWN = "cannot tell"
SETTINGS = ("execution_timeout", "retries", "retry_delay")

# The settings ConformDAG is allowed not to know. Everything else must equal the recording.
CANNOT_TELL: dict[str, set[str]] = {
    "duration_calendar_units": {"month.execution_timeout", "year.execution_timeout"},
    "duration_unknown_argument": {
        "added.execution_timeout",
        "keyword.execution_timeout",
        "positional.execution_timeout",
        "unpacked.execution_timeout",
    },
    "names_branches": {
        f"{task_id}.retries"
        for task_id in (
            "augmented",
            "branch",
            "deleted_then_set",
            "global_statement",
            "looped",
            "same_in_every_branch",
            "suppressed",
            "tried",
            "unpacked",
            "walrus",
        )
    },
    # Any of these dicts may hold other keys when Airflow runs, so no setting from it is certain.
    "names_changed_dicts": {
        f"{task_id}.{setting}"
        for task_id in ("changed_by_function", "only_read", "popped", "set_in_loop")
        for setting in ("execution_timeout", "retries", "retry_delay")
    },
    "names_scopes": {"parameter.retries", "rebound_later.retries"},
    # pop, setdefault, |=, clear and a second name for a dict are not followed.
    "defaults_built": {
        f"{task_id}.{setting}"
        for task_id in ("cleared", "defaulted", "merged", "popped", "shared")
        for setting in ("execution_timeout", "retries", "retry_delay")
    },
    # A dict inside a dict is not looked into, so this DAG's default_args cannot be read.
    "unpacked_arguments": {
        "from_dag.execution_timeout",
        "from_dag.retries",
        "from_dag.retry_delay",
        "literal.execution_timeout",
        "literal.retry_delay",
        "two_parts.retry_delay",
        "unpacked.retry_delay",
    },
}
# DAG settings, by "DAG id.setting".
CANNOT_TELL_DAG: dict[str, set[str]] = {
    "dag_catchup": {"from_environment.catchup"},
    # A date inside ** is not looked into.
    "dag_start_date": {"today.start_date", "pendulum_zone.start_aware", "unpacked.start_date"},
    # append, extend and += on a list are not followed.
    "dag_tags": {
        f"{dag_id}.tags"
        for dag_id in ("appended", "extended", "added", "added_through_alias", "partly_known", "partly_summed")
    },
}
# Shapes holding an expression that nothing reads, which leaves their scan incomplete.
INCOMPLETE = {"duration_calendar_units", "duration_unknown_argument"}
# Settings that come from a ** argument. A fix cannot write them into the call, so they stay.
LEFT_TO_THE_DEVELOPER: dict[str, set[str]] = {"unpacked_arguments": {"unpacked.execution_timeout"}}
# A timeout written as None breaks the policy, so a fix gives it the approved default.
SET_TO_NONE: dict[str, set[str]] = {"task_groups": {"explicit_none.execution_timeout"}}


def _source(shape: str) -> str:
    return (FIXTURES / "shapes" / f"{shape}.py.txt").read_text(encoding="utf-8")


def _analyze(source: str) -> SourceModel:
    model, issue = analyze_source(SourceFile(Path("dags/shape.py"), "dags/shape.py", source, "h" * 64))
    assert issue is None and model is not None
    return model


def _read(source: str) -> dict[str, object]:
    """Return the settings of each task as the checks read them."""
    model = _analyze(source)
    read: dict[str, object] = {}
    # A function used only through override() is not a task of its own.
    for task in (task for task in model.tasks if not task.definition_only):
        for setting in SETTINGS:
            found = _effective_value(model, task, setting)
            value = found.value if found.state is ValueState.RESOLVED else None
            unsure = found.state is ValueState.UNRESOLVED or _doubtful(model, task, setting)
            read[f"{task.task_id}.{setting}"] = UNKNOWN if unsure else value
    return read


def _airflow(shape: str) -> dict[str, object]:
    return {
        f"{task_id}.{setting}": settings[setting]
        for dag in RECORDING[shape]["dags"]
        for task_id, settings in dag["tasks"].items()
        for setting in SETTINGS
    }


# What the shapes call DAG and the dag decorator.
DAG_NAMES = ("DAG", "Workflow")
DECORATOR_NAMES = ("dag", "pipeline", "legacy_dag")


def _leaf(node: ast.expr) -> str:
    return node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else ""


def _written_id(node: ast.expr, otherwise: str | None) -> str | None:
    """Return the dag_id a DAG call or decorator writes, or ``otherwise``."""
    if not isinstance(node, ast.Call):
        return otherwise
    written = [*node.args[:1], *(keyword.value for keyword in node.keywords if keyword.arg == "dag_id")]
    values = [value.value for value in written if isinstance(value, ast.Constant) and isinstance(value.value, str)]
    return values[0] if values else otherwise


def _dag_ids(source: str) -> dict[int, str]:
    """Return the dag_id of each DAG, by the line of the call or decorator that makes it."""
    ids: dict[int, str] = {}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and _leaf(node.func) in DAG_NAMES:
            if (dag_id := _written_id(node, None)) is not None:
                ids[node.lineno] = dag_id
        elif isinstance(node, ast.FunctionDef):
            for decorator in node.decorator_list:
                target = decorator.func if isinstance(decorator, ast.Call) else decorator
                if _leaf(target) in DECORATOR_NAMES:
                    ids[decorator.lineno] = cast(str, _written_id(decorator, node.name))
    return ids


def _read_dags(source: str) -> dict[str, object]:
    """Return the settings of each DAG as the checks read them."""
    ids = _dag_ids(source)
    read: dict[str, object] = {}
    for dag in _analyze(source).dags:
        if dag.line not in ids:
            continue
        unsure = {*dag.unknown, *(setting for setting, _, _ in dag.doubts)}
        day = None if dag.start_date is None else "{:04d}-{:02d}-{:02d}".format(*dag.start_date)
        settings: dict[str, object] = {
            "tags": UNKNOWN if "tags" in unsure else sorted(set(dag.tags)),
            "catchup": UNKNOWN if "catchup" in unsure else bool(dag.catchup),
            "start_date": UNKNOWN if "start_date" in unsure else day,
            "start_aware": UNKNOWN if day is not None and dag.start_date_tz is None else dag.start_date_tz,
        }
        if "start_date" in unsure:
            settings["start_aware"] = UNKNOWN
        read.update({f"{ids[dag.line]}.{name}": value for name, value in settings.items()})
    return read


@pytest.mark.parametrize("shape", [shape for shape in SHAPES if shape.startswith("dag_")])
def test_dag_settings_are_read_as_airflow_reads_them(shape: str) -> None:
    cannot_tell = set(CANNOT_TELL_DAG.get(shape, set()))
    cannot_tell |= {key.replace("start_date", "start_aware") for key in cannot_tell if key.endswith("start_date")}
    expected = {
        f"{dag['id']}.{setting}": dag[setting]
        for dag in RECORDING[shape]["dags"]
        for setting in ("tags", "catchup", "start_date", "start_aware")
    }

    assert _read_dags(_source(shape)) == expected | dict.fromkeys(cannot_tell, UNKNOWN)


def test_the_recording_covers_every_shape() -> None:
    assert sorted(RECORDING) == SHAPES


@pytest.mark.parametrize("shape", SHAPES)
def test_settings_are_read_as_airflow_reads_them(shape: str) -> None:
    expected = _airflow(shape) | dict.fromkeys(CANNOT_TELL.get(shape, set()), UNKNOWN)

    assert _read(_source(shape)) == expected


# Bounds that most shapes do not meet, so that there is something to fix.
FIX_BOUNDS: dict[str, dict[str, object]] = {
    "AIR-DET-003": {"min_seconds": 120, "max_seconds": 1800, "approved_default_seconds": 600},
}


def _repository(root: Path, shape: str, bounds: dict[str, dict[str, object]] = FIX_BOUNDS) -> Path:
    yaml = YAML(typ="safe")
    pack = cast(dict[str, Any], yaml.load(Path("policies/pack.yaml")))  # pyright: ignore[reportUnknownMemberType]
    pack["policies"] = [policy for policy in pack["policies"] if policy["id"] in bounds]
    for policy in pack["policies"]:
        policy["configuration"].update(bounds[policy["id"]])
    (root / "policies").mkdir(parents=True)
    with (root / "policies" / "pack.yaml").open("w", encoding="utf-8") as stream:
        yaml.dump(pack, stream)  # pyright: ignore[reportUnknownMemberType]
    (root / "standards").mkdir()
    copyfile("standards/dag-authoring.md", root / "standards" / "dag-authoring.md")
    (root / "conformdag.yaml").write_text(
        'config_version: "1"\nscan:\n  policy_pack: policies/pack.yaml\n', encoding="utf-8"
    )
    (root / "dags").mkdir()
    (root / "dags" / "shape.py").write_text(_source(shape), encoding="utf-8")
    return root / "dags" / "shape.py"


def _fixed(setting: str, value: object) -> object:
    """Return what a fix must leave behind: the value itself, or the nearer bound."""
    if setting.endswith("execution_timeout") and isinstance(value, (int, float)):
        return min(max(value, 120), 1800)
    return value


@pytest.mark.parametrize("shape", SHAPES)
def test_a_fix_brings_settings_within_policy_and_changes_no_other(tmp_path: Path, shape: str) -> None:
    dag_file = _repository(tmp_path, shape)

    run_fix(tmp_path, apply=True)

    fixed = dag_file.read_text(encoding="utf-8")
    if shape in INCOMPLETE:
        # A value that cannot be read leaves the scan incomplete, so nothing is applied.
        assert fixed == _source(shape)
    else:
        kept = LEFT_TO_THE_DEVELOPER.get(shape, set())
        expected = {key: value if key in kept else _fixed(key, value) for key, value in _airflow(shape).items()}
        expected |= dict.fromkeys(SET_TO_NONE.get(shape, set()), 600.0)
        # Nothing is written where the value cannot be told, so it still cannot.
        assert _read(fixed) == expected | dict.fromkeys(CANNOT_TELL.get(shape, set()), UNKNOWN)


@pytest.mark.parametrize(
    "expression",
    [
        "timedelta(1, 2, 3, 4, 5, 6, 7, 8)",
        "timedelta(1, days=1)",
        "timedelta(fortnights=1)",
        "timedelta(days=True)",
        "timedelta(days=timedelta(1))",
        "timedelta(days=1000000000)",
        "timedelta(seconds=10**3)",
        "timedelta(seconds=60 * UNDEFINED)",
        "timedelta(hours=1 / 0)",
        "timedelta(hours=1) + 5",
        "timedelta(hours=1) * timedelta(hours=1)",
        "1 / timedelta(hours=1)",
        "timedelta(seconds=1000000000 * 1000000000)",
        "helpers.timedelta(hours=1)",
        "datetime.datetime.timedelta(hours=1)",
    ],
)
def test_an_expression_that_is_not_understood_is_unknown(expression: str) -> None:
    source = (
        "from datetime import datetime, timedelta\n"
        f'BashOperator(task_id="t", bash_command="true", execution_timeout={expression})\n'
    )

    [task] = _analyze(source).tasks

    assert task.unresolved_kwargs == ("execution_timeout",)


@pytest.mark.parametrize(
    ("source", "seconds"),
    [
        ("from datetime import timedelta\nEmptyOperator(execution_timeout=timedelta(*PARTS))\n", 0),
        ("from mylib import timedelta\nEmptyOperator(execution_timeout=timedelta(hours=1))\n", 3600),
    ],
)
def test_a_value_behind_a_name_that_cannot_be_followed_is_doubtful(source: str, seconds: int) -> None:
    [task] = _analyze(source).tasks

    assert task.values["execution_timeout"] == seconds
    assert task.doubtful("execution_timeout")


def test_a_fix_leaves_a_one_day_timeout_alone(tmp_path: Path) -> None:
    """``timedelta(1)`` is one day, which the shipped bounds allow."""
    dag_file = _repository(tmp_path, "duration_positional", {"AIR-DET-003": {}})

    run_fix(tmp_path, apply=True)

    assert "execution_timeout=timedelta(1))" in dag_file.read_text(encoding="utf-8")


DAG_BOUNDS: dict[str, dict[str, object]] = {"AIR-DET-002": {}, "AIR-DET-008": {}}


@pytest.mark.parametrize("shape", [shape for shape in SHAPES if shape.startswith("dag_")])
def test_a_fix_of_dag_settings_changes_no_other(tmp_path: Path, shape: str) -> None:
    dag_file = _repository(tmp_path, shape, DAG_BOUNDS)
    before = _read_dags(_source(shape))

    run_fix(tmp_path, apply=True)

    after = _read_dags(dag_file.read_text(encoding="utf-8"))
    assert after.keys() == before.keys()
    for key, value in before.items():
        setting = key.rsplit(".", 1)[1]
        if setting == "catchup":
            assert after[key] == (UNKNOWN if value == UNKNOWN else False), key
        elif setting != "tags":
            assert after[key] == value, key
        elif value != UNKNOWN:
            # A tags fix adds the required keys, and keeps what was there.
            added = set(cast(list[str], after[key])) - set(cast(list[str], value))
            assert set(cast(list[str], value)) <= set(cast(list[str], after[key])), key
            assert {tag.split(":")[0] for tag in added} <= {"domain", "owner"}, key
