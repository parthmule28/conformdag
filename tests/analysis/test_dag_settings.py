"""tags, catchup and start_date that cannot be read are not guessed."""

from collections.abc import Callable
from pathlib import Path

import pytest

from conformdag.analysis import DagRecord, SourceFile, SourceModel, analyze_source
from conformdag.analysis.airflow import unchecked_settings
from conformdag.models import Finding, RemediationAction
from conformdag.scan import scan_repository


def _analyze(source: str) -> SourceModel:
    model, issue = analyze_source(SourceFile(Path("dags/settings.py"), "dags/settings.py", source, "h" * 64))
    assert issue is None and model is not None
    return model


def _dag(source: str) -> DagRecord:
    [dag] = _analyze(source).dags
    return dag


@pytest.mark.parametrize(
    "catchup",
    ["load()", "UNDEFINED", "not load()", "load() or True", "1 < 'a'", "True if load() else False", "[*load()]"],
)
def test_catchup_that_cannot_be_read_is_reported(catchup: str) -> None:
    source = f'DAG(\n    "a",\n    catchup={catchup},\n)\n'

    assert _dag(source).catchup is None
    assert list(unchecked_settings(_analyze(source))) == [
        "check the DAG at line 1 by hand: catchup at line 3 cannot be read"
    ]


@pytest.mark.parametrize(
    "start_date",
    [
        "load()",
        "datetime(*PARTS)",
        "datetime(2024, 13, 1)",
        "datetime(2024, 1)",
        "datetime(year=2024, month=1, day=load())",
        "datetime(2024, 1, 1) - timedelta(days=1)",
    ],
)
def test_a_start_date_that_cannot_be_read_is_unknown(start_date: str) -> None:
    dag = _dag(f'from datetime import datetime, timedelta\nDAG("a", start_date={start_date})\n')

    assert dag.start_date is None
    assert dag.unknown == ("start_date",)


@pytest.mark.parametrize("zone", ["load()", "local", "settings.TIMEZONE"])
def test_a_timezone_that_cannot_be_read_is_neither_given_nor_missing(zone: str) -> None:
    dag = _dag(f'DAG("a", start_date=datetime(2024, 1, 1, tzinfo={zone}))\n')

    assert (dag.start_date, dag.start_date_tz) == ((2024, 1, 1), None)


# The tags are the ones last assigned, as before, and marked.
@pytest.mark.parametrize(
    "statements",
    [
        "TAGS -= {'b'}\n",
        "TAGS.discard('b')\n",
        "TAGS.append('c')\n",
        "TAGS += ['c']\n",
        "if flag:\n    TAGS.append('c')\n",
        "def add():\n    TAGS.append('c')\n",
        "OTHER = TAGS\n",
    ],
)
def test_tags_of_a_list_with_another_use_are_doubtful(statements: str) -> None:
    dag = _dag('TAGS = ["a", "b"]\n' + statements + 'DAG("a", tags=TAGS)\n')

    assert (dag.tags, dag.unknown) == (("a", "b"), ())
    assert dag.doubtful("tags")


@pytest.mark.parametrize(
    "tags",
    ["TAGS", "[*TAGS]", "TAGS + []", '["a"] + ["b"]', '{"a", "b"}', '("a", "b")', '[f"{X}", "b"]'],
)
def test_tags_that_are_certain(tags: str) -> None:
    dag = _dag(f'X = "a"\nTAGS = ["a", "b"]\nDAG("a", tags={tags})\n')

    assert (sorted(dag.tags), dag.unknown, dag.doubts) == (["a", "b"], (), ())


@pytest.mark.parametrize(
    ("tags", "read"),
    [('["a", load()]', ("a",)), ('["a"] + load()', ("a",)), ("[*load(), 'a']", ("a",)), ("load()", ())],
)
def test_tags_that_are_partly_read(tags: str, read: tuple[str, ...]) -> None:
    dag = _dag(f'DAG("a", tags={tags})\n')

    assert (dag.tags, dag.unknown) == (read, ("tags",))


@pytest.mark.parametrize(
    ("catchup", "value"),
    [("not True", False), ("1 > 2", False), ("0 or True", True), ("True if 1 else False", True), ("None", False)],
)
def test_a_constant_catchup_expression_is_read(catchup: str, value: bool) -> None:
    assert _dag(f'DAG("a", catchup={catchup})\n').catchup is value


def test_a_start_date_behind_a_name_that_is_not_certain_is_read_as_before() -> None:
    dag = _dag('DAG("a", start_date=helpers.datetime(2024, 1, 1))\n')

    assert dag.start_date == (2024, 1, 1)
    assert dag.doubtful("start_date")


@pytest.mark.parametrize(
    "entry",
    ['f"{load()}"', 'f"{timedelta(1)}"', 'f"{1.5:d}"', 'f"{1:>100000}"', 'f"{1:{load()}}"'],
)
def test_an_f_string_that_cannot_be_read_is_unknown(entry: str) -> None:
    dag = _dag(f'from datetime import timedelta\nDAG("a", tags=["a", {entry}])\n')

    assert (dag.tags, dag.unknown) == (("a",), ("tags",))


def _tag_finding(root: Path, build_repository: Callable[[Path], Path], tags: str) -> Finding:
    build_repository(root)
    (root / "dags" / "violations.py").write_text(f'DAG("a", tags={tags})\n', encoding="utf-8")
    [found] = [item for item in scan_repository(root).findings if item.policy_id == "AIR-DET-002"]
    return found


def test_partly_read_tags_keep_the_fingerprint_and_are_not_fixed(
    tmp_path: Path, build_repository: Callable[[Path], Path]
) -> None:
    unread = _tag_finding(tmp_path / "unread", build_repository, "load()")
    partly = _tag_finding(tmp_path / "partly", build_repository, '["a", load()]')

    assert partly.fingerprint == unread.fingerprint
    assert partly.evidence is not None and partly.evidence.text.endswith("; some tags cannot be read")
    assert partly.fix is not None and partly.fix.action is RemediationAction.MANUAL
