"""The engine accepts a patch only if it changes what was reported, whatever the codemod does."""

from collections.abc import Callable
from pathlib import Path
from shutil import copyfile

import pytest
from typer.testing import CliRunner

from conformdag.cli import app
from conformdag.fixing import FixOutcome, run_fix
from conformdag.fixing.codemods import FIXERS, CodemodRefusal
from conformdag.fixing.specs import EditSpan, source_lines
from conformdag.models import RemediationPayload

DAG_LINE = 'with DAG("guarded", default_args={"owner": "platform"}, tags=["domain:data", "owner:platform"]):\n'
SOURCE = (
    "from airflow.providers.standard.operators.bash import BashOperator\n"
    "from airflow.sdk import DAG\n"
    "\n" + DAG_LINE + '    BashOperator(task_id="quiet", bash_command="true", retries=1)  # one is enough\n'
    '    BashOperator(task_id="loud", bash_command="true", retries=50)\n'
)
FIXED = SOURCE.replace("retries=50", "retries=5")


def repository(root: Path, source: str = SOURCE) -> Path:
    for directory in ("dags", "policies", "standards"):
        (root / directory).mkdir(parents=True, exist_ok=True)
    copyfile("policies/pack.yaml", root / "policies/pack.yaml")
    copyfile("standards/dag-authoring.md", root / "standards/dag-authoring.md")
    (root / "conformdag.yaml").write_text('config_version: "1"\n', encoding="utf-8")
    target = root / "dags/dag.py"
    target.write_bytes(source.encode("utf-8"))
    return target


def change(source: str, line: int, old: str, new: str) -> EditSpan:
    """Replace ``old`` on one line, in the byte columns that spans use."""
    text = source_lines(source)[line - 1]
    start = len(text[: text.index(old)].encode("utf-8"))
    return EditSpan(line, start, line, start + len(old.encode("utf-8")), new)


def insert(line: int, text: str) -> EditSpan:
    return EditSpan(line, 0, line, 0, text)


def wrong_codemod(monkeypatch: pytest.MonkeyPatch, *spans: EditSpan) -> None:
    def codemod(_source: str, _payload: RemediationPayload) -> list[EditSpan]:
        return list(spans)

    monkeypatch.setitem(FIXERS, "retry-bounds", codemod)


def refused(root: Path, target: Path, source: str = SOURCE) -> str:
    """Run ``fix --apply`` and return why the file was left alone."""
    outcome: FixOutcome = run_fix(root, root / "policies/pack.yaml", apply=True)

    assert outcome.patches == []
    assert outcome.applied_files == []
    assert target.read_bytes() == source.encode("utf-8")
    [residual] = outcome.residuals
    assert residual.policy_id == "AIR-DET-004"
    return residual.reason


def reported_edit() -> EditSpan:
    return change(SOURCE, 6, "50", "5")


def test_the_reported_setting_alone_is_applied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = repository(tmp_path)
    wrong_codemod(monkeypatch, reported_edit())

    outcome = run_fix(tmp_path, tmp_path / "policies/pack.yaml", apply=True)

    assert outcome.residuals == []
    assert target.read_text(encoding="utf-8") == FIXED


@pytest.mark.parametrize(
    ("extra", "why"),
    [
        pytest.param(change(SOURCE, 5, "retries=1", "retries=5"), "outside the reported", id="another task"),
        pytest.param(change(SOURCE, 5, "  # one is enough", ""), "comment", id="drops a comment"),
        pytest.param(change(SOURCE, 5, "  # one is enough", "  # changed"), "comment", id="rewrites a comment"),
        pytest.param(change(SOURCE, 6, '"true"', '"false"'), "other than the reported", id="second setting"),
        pytest.param(change(SOURCE, 4, '"guarded"', "'guarded'"), "outside the reported", id="restyles a line"),
        pytest.param(insert(4, "UNUSED = 1\n"), "adds or removes", id="adds a statement"),
        pytest.param(insert(3, "from datetime import timedelta\n"), "adds or removes", id="unneeded import"),
        pytest.param(change(SOURCE, 6, "retries=50", "retries=50, retries=5"), "compile", id="does not compile"),
    ],
)
def test_a_codemod_that_does_more_than_reported_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: EditSpan, why: str
) -> None:
    target = repository(tmp_path)
    spans = [extra] if "retries=50" in extra.replacement else [reported_edit(), extra]
    wrong_codemod(monkeypatch, *spans)

    reason = refused(tmp_path, target)

    assert why in reason
    assert "by hand" in reason


@pytest.mark.parametrize(
    ("span", "why"),
    [
        pytest.param(change(SOURCE, 5, "retries=1", "retries=5"), "outside the reported", id="wrong call only"),
        pytest.param(change(SOURCE, 6, "50", "4"), "not reported", id="another value"),
        pytest.param(change(SOURCE, 6, ", retries=50", ""), "other than the reported", id="removes the setting"),
    ],
)
def test_a_codemod_that_changes_something_else_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, span: EditSpan, why: str
) -> None:
    target = repository(tmp_path)
    wrong_codemod(monkeypatch, span)

    assert why in refused(tmp_path, target)


def test_an_edit_for_a_refused_finding_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = SOURCE.replace('tags=["domain:data", "owner:platform"]', 'tags=["domain:data"], catchup=True')
    target = repository(tmp_path, source)

    def refuse(_source: str, _payload: RemediationPayload) -> list[EditSpan]:
        raise CodemodRefusal("refused by the test")

    def catchup_and_tags(_source: str, _payload: RemediationPayload) -> list[EditSpan]:
        tags = change(source, 4, '"domain:data"', '"domain:data", "owner:platform"')
        return [change(source, 4, "True", "False"), tags]

    monkeypatch.setitem(FIXERS, "required-tags", refuse)
    monkeypatch.setitem(FIXERS, "catchup-policy", catchup_and_tags)

    result = CliRunner().invoke(app, ["fix", "--path", str(tmp_path), "--apply"])

    assert result.exit_code == 1, result.stderr
    assert target.read_bytes() == source.encode("utf-8")
    lines = [line for line in result.stderr.splitlines() if line.startswith("residual: ")]
    reasons = {line.split()[1]: line.split("iteration(s): ", 1)[1] for line in lines}
    assert reasons.pop("AIR-DET-002") == "refused by the test"
    assert set(reasons) == {"AIR-DET-004", "AIR-DET-008"}
    assert all("other than the reported setting" in reason for reason in reasons.values())


def engine_lets_the_tag_through(monkeypatch: pytest.MonkeyPatch) -> None:
    def never(_payload: RemediationPayload, _unowned: list[object]) -> bool:
        return False

    monkeypatch.setattr("conformdag.fixing.engine._waits_for_the_owner", never)


def owner_fix_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def codemod(_source: str, _payload: RemediationPayload) -> list[EditSpan]:
        return []

    monkeypatch.setitem(FIXERS, "required-owner", codemod)


@pytest.mark.parametrize(
    ("argument", "miss"),
    [
        pytest.param(", owner=NAME", engine_lets_the_tag_through, id="the owner fix is refused"),
        pytest.param("", owner_fix_changes_nothing, id="the owner fix changes nothing"),
    ],
)
def test_an_owner_tag_beside_an_unfixed_owner_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argument: str, miss: Callable[[pytest.MonkeyPatch], None]
) -> None:
    source = (
        "from airflow.sdk import DAG\nfrom helpers import NAME\n\n"
        f'DAG("a", default_args={{"owner": "bob"}}{argument}, tags=["domain:data"], catchup=True)\n'
    )
    target = repository(tmp_path, source)
    miss(monkeypatch)

    result = CliRunner().invoke(app, ["fix", "--path", str(tmp_path), "--apply"])

    assert result.exit_code == 1, result.stderr
    assert target.read_bytes() == source.encode("utf-8")
    assert "would tag a DAG with its owner while an owner finding is not fixed" in result.stderr


@pytest.mark.parametrize(
    "placement",
    [
        pytest.param(1, id="before the module docstring"),
        pytest.param(8, id="after the DAG that needs it"),
    ],
)
def test_an_added_import_in_the_wrong_place_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, placement: int
) -> None:
    source = '"""Doc."""\n' + SOURCE.replace("retries=50", "retries=1, retry_delay=99999")
    target = repository(tmp_path, source + "import os\n")
    wrong_codemod(monkeypatch, change(source, 7, "99999", "timedelta(seconds=3600)"))

    def misplaced(_source: str) -> EditSpan:
        return insert(placement, "from datetime import timedelta\n")

    monkeypatch.setattr("conformdag.fixing.engine.timedelta_import_span", misplaced)

    assert "adds or removes" in refused(tmp_path, target, source + "import os\n")


def test_a_suppressed_finding_stays_as_it_is(build_repository: Callable[[Path], Path], tmp_path: Path) -> None:
    root = build_repository(tmp_path)
    (root / "dags/violations.py").unlink()
    source = SOURCE.replace("retries=1", "retries=40")
    target = repository(root, source)
    report = run_fix(root, root / "policies/pack.yaml").initial_report
    [quiet] = [
        finding
        for finding in report.findings
        if finding.policy_id == "AIR-DET-004" and finding.location.start_line == 5
    ]
    (root / ".conformdag").mkdir()
    (root / ".conformdag/suppressions.yaml").write_text(
        f"suppressions:\n  - fingerprint: {quiet.fingerprint}\n    policy_id: AIR-DET-004\n"
        "    reason: backfill\n    owner: platform\n"
        "    created_at: '2026-01-01T00:00:00Z'\n    expires_at: '2099-01-01T00:00:00Z'\n",
        encoding="utf-8",
    )

    outcome = run_fix(root, root / "policies/pack.yaml", apply=True)

    assert outcome.residuals == []
    assert target.read_text(encoding="utf-8") == source.replace("retries=50", "retries=5")


@pytest.mark.parametrize(
    ("arguments", "fixed"),
    [
        pytest.param(
            'owner="platform", default_args={"retries": 1}',
            'default_args={"retries": 1, "owner": "platform"}',
            id="argument before default_args",
        ),
        pytest.param('owner="platform"', 'default_args={"owner": "platform"}', id="argument in place of default_args"),
    ],
)
def test_the_owner_fix_is_accepted_wherever_the_argument_stands(tmp_path: Path, arguments: str, fixed: str) -> None:
    head = 'from airflow.sdk import DAG\n\nDAG("moved", '
    tail = ', tags=["domain:data", "owner:platform"])\n'
    target = repository(tmp_path, head + arguments + tail)

    outcome = run_fix(tmp_path, tmp_path / "policies/pack.yaml", apply=True)

    assert outcome.residuals == []
    assert target.read_text(encoding="utf-8") == head + fixed + tail


@pytest.mark.parametrize(
    ("defaults", "tag", "accepted"),
    [
        pytest.param('{"owner": "platform"}', "owner:platform", True, id="the owner of the DAG"),
        pytest.param('{"owner": "platform"}', "owner:nobody", False, id="another name"),
        pytest.param('{"owner": "platform", **{"retries": 1}}', "owner:platform", False, id="a mapping after it"),
    ],
)
def test_an_owner_tag_may_only_repeat_the_owner_of_the_dag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, defaults: str, tag: str, accepted: bool
) -> None:
    head = f'from airflow.sdk import DAG\n\nDAG("tagged", default_args={defaults}, tags=["domain:data"'
    target = repository(tmp_path, head + "])\n")
    column = len(head.splitlines()[-1])

    def codemod(_source: str, _payload: RemediationPayload) -> list[EditSpan]:
        return [EditSpan(3, column, 3, column, f', "{tag}"')]

    monkeypatch.setitem(FIXERS, "required-tags", codemod)

    outcome = run_fix(tmp_path, tmp_path / "policies/pack.yaml", apply=True)

    assert bool(outcome.applied_files) is accepted
    assert target.read_text(encoding="utf-8") == head + (f', "{tag}"])\n' if accepted else "])\n")
    assert accepted or "not reported" in outcome.residuals[0].reason


@pytest.mark.parametrize(
    ("tags", "accepted"),
    [
        pytest.param('["domain:data", "owner:platform"]', True, id="adds the reported tag"),
        pytest.param('["domain:other", "owner:platform"]', False, id="rewrites a tag"),
        pytest.param("TAGS", False, id="replaces the list"),
    ],
)
def test_a_tags_change_keeps_every_tag_that_was_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tags: str, accepted: bool
) -> None:
    source = 'from airflow.sdk import DAG\n\nDAG("tagged", default_args={"owner": "platform"}, tags=["domain:data"])\n'
    target = repository(tmp_path, source)

    def codemod(_source: str, _payload: RemediationPayload) -> list[EditSpan]:
        return [change(source, 3, '["domain:data"]', tags)]

    monkeypatch.setitem(FIXERS, "required-tags", codemod)

    outcome = run_fix(tmp_path, tmp_path / "policies/pack.yaml", apply=True)

    assert bool(outcome.applied_files) is accepted
    assert target.read_text(encoding="utf-8") == (source.replace('["domain:data"]', tags) if accepted else source)
    assert accepted or "not reported" in outcome.residuals[0].reason


@pytest.mark.parametrize(
    ("defaults", "accepted"),
    [
        pytest.param('{"owner": "analytics"}', True, id="the reported owner"),
        pytest.param('{"owner": "somebody"}', False, id="another owner"),
        pytest.param('{"owner": "analytics", "retries": 0}', False, id="a second entry"),
    ],
)
def test_a_new_default_args_holds_the_reported_owner_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, defaults: str, accepted: bool
) -> None:
    source = 'from airflow.sdk import DAG\n\nDAG("unowned", tags=["domain:data", "owner:platform"])\n'
    fixed = source.replace('"])', f'"], default_args={defaults})')
    target = repository(tmp_path, source)

    def codemod(_source: str, _payload: RemediationPayload) -> list[EditSpan]:
        return [change(source, 3, '"])', f'"], default_args={defaults})')]

    monkeypatch.setitem(FIXERS, "required-owner", codemod)

    outcome = run_fix(tmp_path, tmp_path / "policies/pack.yaml", apply=True)

    assert bool(outcome.applied_files) is accepted
    assert target.read_text(encoding="utf-8") == (fixed if accepted else source)
    assert accepted or "not reported" in outcome.residuals[0].reason


def overridden(in_decorator: int, in_override: int) -> str:
    """Return a task made by a decorator and a copy of it made by override(), with these retries."""
    return (
        "from airflow.sdk import DAG, task\n"
        "\n" + DAG_LINE + "\n"
        "    @task.skip_if(bool)\n"
        f"    @task(retries={in_decorator})\n"
        "    def step():\n"
        "        pass\n"
        "\n"
        "    @task(retries=1)\n"
        "    def other():\n"
        "        pass\n"
        "\n"
        "    step()\n"
        "    other()\n"
        f'    step.override(task_id="copy", retries={in_override})()\n'
    )


BY_DECORATOR = overridden(50, 1)
BY_OVERRIDE = overridden(1, 50)


@pytest.mark.parametrize(
    ("source", "line"),
    [pytest.param(BY_DECORATOR, 6, id="the decorator"), pytest.param(BY_OVERRIDE, 16, id="the override call")],
)
def test_the_reported_decorator_or_override_call_is_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, line: int
) -> None:
    target = repository(tmp_path, source)
    wrong_codemod(monkeypatch, change(source, line, "50", "5"))

    outcome = run_fix(tmp_path, tmp_path / "policies/pack.yaml", apply=True)

    assert outcome.residuals == []
    assert target.read_text(encoding="utf-8") == source.replace("retries=50", "retries=5")


@pytest.mark.parametrize(
    ("source", "spans"),
    [
        pytest.param(
            BY_DECORATOR,
            [change(BY_DECORATOR, 16, "retries=1", "retries=5")],
            id="the override call for the decorator",
        ),
        pytest.param(
            BY_OVERRIDE,
            [change(BY_OVERRIDE, 6, "retries=1", "retries=5")],
            id="the decorator for the override call",
        ),
        pytest.param(
            BY_DECORATOR,
            [change(BY_DECORATOR, 6, "50", "5"), change(BY_DECORATOR, 16, "retries=1", "retries=5")],
            id="the override call as well",
        ),
        pytest.param(BY_DECORATOR, [change(BY_DECORATOR, 5, "bool", "bool, retries=5")], id="the decorator above"),
        pytest.param(BY_DECORATOR, [change(BY_DECORATOR, 10, "retries=1", "retries=5")], id="another decorator"),
    ],
)
def test_a_codemod_that_changes_the_wrong_decorator_or_call_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, spans: list[EditSpan]
) -> None:
    target = repository(tmp_path, source)
    wrong_codemod(monkeypatch, *spans)

    assert "outside the reported" in refused(tmp_path, target, source)


def test_a_codemod_that_writes_into_expand_instead_of_partial_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    line = '    BashOperator.partial(task_id="loud", retries=50).expand(bash_command=["true"])\n'
    source = SOURCE.replace('    BashOperator(task_id="loud", bash_command="true", retries=50)\n', line)
    target = repository(tmp_path, source)
    wrong_codemod(monkeypatch, change(source, 6, '["true"]', '["true"], retries=5'))

    assert "other than the reported" in refused(tmp_path, target, source)


def test_an_owner_tag_on_a_bare_dag_decorator_waits_for_the_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = "from airflow.sdk import dag\n\n\n@dag\ndef etl():\n    pass\n\n\netl()\n"
    target = repository(tmp_path, source)
    owner_fix_changes_nothing(monkeypatch)

    def tags(_source: str, _payload: RemediationPayload) -> list[EditSpan]:
        return [change(source, 4, "@dag", '@dag(tags=["domain:data", "owner:platform"])')]

    monkeypatch.setitem(FIXERS, "required-tags", tags)

    result = CliRunner().invoke(app, ["fix", "--path", str(tmp_path), "--apply"])

    assert result.exit_code == 1, result.stderr
    assert target.read_bytes() == source.encode("utf-8")
    assert "would tag a DAG with its owner while an owner finding is not fixed" in result.stderr
