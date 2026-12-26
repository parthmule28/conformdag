"""Which DAGs and tasks written with decorators, sensors and mapping are checked, and how.

The settings they get are compared with Airflow in test_airflow_values.py.
"""

import textwrap

import pytest

from conformdag.analysis import SourceModel
from conformdag.analysis.airflow import unchecked_settings
from conformdag.models import (
    DynamicDagFactoryConfig,
    ExecutionTimeoutConfig,
    Finding,
    FindingStatus,
    ForbiddenOperatorsConfig,
    ModuleScopeVariablesConfig,
    PolicyConfiguration,
    RemediationAction,
    RequiredOwnerConfig,
    RetryBoundsConfig,
    SensitiveLoggingConfig,
    TopLevelIOConfig,
)

from .check_pack_support import evaluate, source_model

CHECKS: dict[str, PolicyConfiguration] = {
    "effective-owner": RequiredOwnerConfig(allowed_values=["platform"]),
    "effective-timeout": ExecutionTimeoutConfig(max_seconds=3600),
    "retry-bounds": RetryBoundsConfig(max_retries=5),
    "module-scope-io": TopLevelIOConfig(forbidden_calls=["requests.get"], uncertain_as_review=True),
    "module-scope-variables": ModuleScopeVariablesConfig(patterns=["Variable.get"]),
    "dynamic-dag-factory": DynamicDagFactoryConfig(allow=False),
    "sensitive-logging": SensitiveLoggingConfig(secret_patterns=["password"]),
    "operator-allow-list": ForbiddenOperatorsConfig(
        operators={"airflow.operators.python.PythonOperator": "use-taskflow"}
    ),
}


def _findings(source: str, check: str) -> list[Finding]:
    findings, _ = evaluate(CHECKS[check], check, source)
    return findings


def _problems(source: str, check: str) -> list[tuple[int, str]]:
    """Return the line and status of each finding that is not a pass, by line."""
    found = _findings(source, check)
    return sorted((f.location.start_line or 0, f.status.value) for f in found if f.status is not FindingStatus.PASS)


def _task_ids(model: SourceModel) -> list[str | None]:
    return [task.task_id for task in model.tasks]


DECORATED = """from airflow.sdk import dag


@dag
def etl():
    pass


etl()
"""


def test_a_dag_made_by_the_decorator_is_reported_on_the_decorator() -> None:
    [finding] = _findings(DECORATED, "effective-owner")

    assert finding.status is FindingStatus.FAIL
    assert finding.location.start_line == 4
    assert finding.fix is not None and finding.fix.target is not None
    assert (finding.fix.target.node, finding.fix.target.line, finding.fix.target.enclosing) == ("dag-call", 4, "etl")


@pytest.mark.parametrize(
    "imports",
    [
        "from mylib import dag",
        "",
        "from airflow.sdk import dag\nfrom mylib import dag",
        "from airflow.sdk import dag\nfrom mylib import *",
        "from airflow.sdk import dag\ndag = make_decorator()",
        "from mylib import airflow\ndag = airflow.dag",
    ],
)
def test_a_decorator_that_does_not_certainly_come_from_airflow_makes_no_dag(imports: str) -> None:
    model = source_model(f"{imports}\n\n\n@dag\ndef etl():\n    pass\n")

    assert model.dags == []


@pytest.mark.parametrize(
    "imports",
    [
        "from airflow.sdk import dag",
        "from mylib import *\nfrom airflow.sdk import dag",
        "try:\n    from airflow.sdk import dag\nexcept ImportError:\n    from airflow.decorators import dag",
        "if True:\n    from airflow.sdk import dag\nelse:\n    from airflow.decorators import dag",
        "import airflow.sdk\nfrom airflow.sdk import dag",
    ],
)
def test_a_decorator_from_airflow_makes_a_dag_whatever_the_name_holds_later(imports: str) -> None:
    model = source_model(f"{imports}\n\n\n@dag\ndef etl():\n    pass\n\n\ndag = etl()\n")

    assert [dag.variable_name for dag in model.dags] == ["etl"]


@pytest.mark.parametrize(
    "call",
    [
        "MySensor(task_id='t')",
        "mylib.FileSensor(task_id='t')",
        "LocalOperator.partial(task_id='t')",
        "Undefined.partial(task_id='t')",
        "helper.partial(task_id='t')",
    ],
)
def test_a_class_that_does_not_certainly_come_from_airflow_is_not_a_task(call: str) -> None:
    source = (
        "from airflow.sdk import DAG\n"
        "from airflow.sdk.bases.sensor import BaseSensorOperator\n"
        "import mylib\n"
        "from mylib import LocalOperator, helper\n\n\n"
        "class MySensor(BaseSensorOperator):\n"
        "    pass\n\n\n"
        f"with DAG('x'):\n    {call}\n"
    )

    assert source_model(source).tasks == []


def test_a_task_decorator_that_does_not_certainly_come_from_airflow_counts_only_as_it_did() -> None:
    source = (
        "from celery import shared_task as task\n"
        "from mylib import runner, setup\n\n\n"
        "@task\n"
        "def as_before():\n"
        "    pass\n\n\n"
        "@runner.task.bash\n"
        "def not_recognised():\n"
        "    pass\n\n\n"
        "@setup\n"
        "def also_not():\n"
        "    pass\n"
    )

    assert _task_ids(source_model(source)) == ["as_before"]


BODY = """import requests
from airflow.sdk import DAG, Variable, dag, task


@dag(default_args={{"owner": Variable.get("in_the_arguments")}})
def etl():
    Variable.get("in_the_body")
    requests.get("https://example.com")
    PASSWORD = "hunter2"

    class Settings:
        region = Variable.get("in_a_class")

    def helper():
        Variable.get("in_a_helper")

    @task
    def step():
        Variable.get("in_a_task")
        requests.get("https://example.com")
        TOKEN = "hunter2"

    step()


{after}
"""


def test_the_body_of_a_dag_decorator_is_module_scope_and_the_task_bodies_are_not() -> None:
    source = BODY.format(after="etl()")

    assert [line for line, _ in _problems(source, "module-scope-variables")] == [5, 7, 12]
    assert [line for line, _ in _problems(source, "module-scope-io")] == [8]
    assert [line for line, _ in _problems(source, "sensitive-logging")] == [9]


@pytest.mark.parametrize("context", ["with DAG('x'):", "@dag\ndef etl():"])
@pytest.mark.parametrize(
    "body",
    [
        "@task\n    def step():\n        pass\n\n    step.override(task_id='a')()",
        "@task_group\n    def group():\n        pass\n\n    group.override(group_id='a')()",
        "@task\n    def step():\n        pass\n\n    step.override(task_id='a').override(retries=1)()",
        "@task\n    def step():\n        pass\n\n    other = step.override(task_id='a')\n    other.override(pool='p')()",
    ],
)
def test_calling_an_override_is_not_a_dynamic_call(context: str, body: str) -> None:
    source = f"from airflow.sdk import DAG, dag, task, task_group\n\n\n{context}\n    {body}\n"

    assert _problems(source, "module-scope-io") == []


def test_calling_what_override_returns_for_something_else_still_needs_review() -> None:
    source = "from airflow.sdk import dag\nfrom mylib import config\n\n\n@dag\ndef etl():\n    config.override(a=1)()\n"

    assert _problems(source, "module-scope-io") == [(7, "NEEDS_REVIEW")]


OVERRIDDEN = """from datetime import timedelta

from airflow.sdk import DAG, task

with DAG("x"):

    @task
    def step():
        pass

{calls}
"""


def _overridden(*calls: str) -> str:
    return OVERRIDDEN.format(calls="\n".join(f"    step.override({call})()" for call in calls))


@pytest.mark.parametrize(
    ("calls", "reported"),
    [
        # The definition stands for the copies that take the setting from it, here on line 8.
        (("task_id='a'", "task_id='b'"), [8]),
        (("task_id='a', execution_timeout=timedelta(seconds=5000)", "task_id='b'"), [8, 11]),
        (("task_id='a', execution_timeout=timedelta(seconds=5000)",), [11]),
        (("task_id='a', execution_timeout=timedelta(seconds=60)",), []),
        (("task_id='a', execution_timeout=None",), [11]),
    ],
)
def test_a_setting_of_a_function_used_only_through_override_is_reported_once(
    calls: tuple[str, ...], reported: list[int]
) -> None:
    assert [line for line, _ in _problems(_overridden(*calls), "effective-timeout")] == reported


def test_the_definition_keeps_its_fingerprint_when_it_stands_for_its_copies() -> None:
    plain = OVERRIDDEN.format(calls="    step()")

    [before] = _findings(plain, "effective-timeout")
    [after] = _findings(_overridden("task_id='a'"), "effective-timeout")

    assert after.fingerprint == before.fingerprint


def test_a_function_that_is_also_called_plainly_reports_only_the_copies_that_differ() -> None:
    source = OVERRIDDEN.format(calls="    step()\n    step.override(task_id='a')()\n    step.override(retries=9)()")

    assert [line for line, _ in _problems(source, "effective-timeout")] == [8]
    assert [line for line, _ in _problems(source, "retry-bounds")] == [13]


def _action(source: str, check: str) -> RemediationAction:
    """Return the fix action of the one finding that is not a pass."""
    [finding] = [f for f in _findings(source, check) if f.status is not FindingStatus.PASS]
    assert finding.fix is not None
    return finding.fix.action


@pytest.mark.parametrize(
    ("check", "setting", "bad", "good"),
    [("retry-bounds", "retries", 9, 0), ("effective-timeout", "execution_timeout", 7200, 60)],
)
def test_a_fix_that_would_replace_what_a_copy_gets_from_elsewhere_is_left_to_the_developer(
    check: str, setting: str, bad: int, good: int
) -> None:
    source = (
        "from airflow.sdk import DAG, task\n\n"
        f"with DAG('x', default_args={{'{setting}': {bad}}}):\n\n"
        "    @task\n"
        "    def step():\n"
        "        pass\n\n"
        "    step()\n"
        f"    step.override(task_id='a', default_args={{'{setting}': {good}}})()\n"
    )

    assert _action(source, check) is RemediationAction.MANUAL
    # A copy that sets the value itself keeps it, so the function can still be fixed.
    own = source.replace(f"default_args={{'{setting}': {good}}}", f"{setting}={good}")
    assert _action(own, check) is RemediationAction.ADD_KWARG


def test_a_fix_of_a_copy_that_would_reach_a_further_copy_is_left_to_the_developer() -> None:
    source = (
        "from airflow.sdk import DAG, TaskGroup, task\n\n"
        "with DAG('x'):\n\n"
        "    @task\n"
        "    def step():\n"
        "        pass\n\n"
        "    step()\n"
        "    with TaskGroup('g', default_args={'retries': 9}):\n"
        "        other = step.override(task_id='a')\n"
        "        other()\n"
    )
    further = "        other.override(task_id='b', default_args={'retries': 0})()\n"

    assert _action(source, "retry-bounds") is RemediationAction.ADD_KWARG
    assert _action(source + further, "retry-bounds") is RemediationAction.MANUAL


IMPORTS = (
    "from airflow.sdk import DAG, TaskGroup, task, task_group\n"
    "from airflow.providers.standard.operators.empty import EmptyOperator\n\n\n"
)


def _in_a_dag(definition: str, use: str, where: str) -> str:
    """Return a DAG with 9 retries that makes ``definition``, written at module level or in its block."""
    block = f"{textwrap.indent(definition, '    ')}\n{textwrap.indent(use, '    ')}"
    dag = "with DAG('x', default_args={'retries': 9}) as dag:\n"
    return IMPORTS + (f"{definition}\n\n{dag}{textwrap.indent(use, '    ')}" if where == "module" else dag + block)


def _assert_retries_are_not_certain(source: str) -> None:
    assert _action(source, "retry-bounds") is RemediationAction.MANUAL
    [notice] = unchecked_settings(source_model(source))
    assert "task step" in notice and "retries may be set by" in notice


@pytest.mark.parametrize("where", ["module", "block"])
@pytest.mark.parametrize(
    "made",
    [
        "@task\ndef step():\n    pass\n",
        "@task.bash\ndef step():\n    return 'true'\n",
        "def step():\n    EmptyOperator(task_id='step')\n",
    ],
)
def test_a_task_made_inside_a_task_group_it_is_not_written_in_is_not_certain(made: str, where: str) -> None:
    source = _in_a_dag(made, "with TaskGroup('g', default_args={'retries': 1}):\n    step()\n", where)

    _assert_retries_are_not_certain(source)
    plain = source.replace(", default_args={'retries': 1}", "")
    assert _action(plain, "retry-bounds") is RemediationAction.ADD_KWARG


GROUP = "@task_group{arguments}\ndef group():\n    @task\n    def step():\n        pass\n\n    step()\n"


@pytest.mark.parametrize("where", ["module", "block"])
@pytest.mark.parametrize(
    ("arguments", "use", "plain"),
    [
        # A group around the call of the group function, and default_args of override().
        ("", "with TaskGroup('g', default_args={'retries': 1}):\n    group()\n", "group()\n"),
        ("", "group.override(default_args={'retries': 1})()\n", "group.override(group_id='other')()\n"),
        # The same through a row of override() calls, and through the name it is bound to.
        (
            "",
            "group.override(group_id='a').override(default_args={'retries': 1})()\n",
            "group.override(group_id='a').override(group_id='b')()\n",
        ),
        (
            "",
            "group.override(default_args={'retries': 1}).override(group_id='a')()\n",
            "group.override(group_id='a').override(group_id='b')()\n",
        ),
        (
            "",
            "other = group.override(group_id='a')\nwith TaskGroup('g', default_args={'retries': 1}):\n    other()\n",
            "other = group.override(group_id='a')\nother()\n",
        ),
        (
            "",
            "other = group.override(default_args={'retries': 1})\nother()\n",
            "other = group.override(group_id='a')\nfurther = other.override(group_id='b')\nfurther()\n",
        ),
        (
            "",
            "other = group.override(group_id='a')\nfurther = other.override(default_args={'retries': 1})\nfurther()\n",
            "other = group.override(group_id='a')\nother()\n",
        ),
        # What the decorator gave is gone, so it is not certain either.
        ("(default_args={'retries': 8})", "group.override(default_args={})()\n", "group.override(group_id='o')()\n"),
    ],
)
def test_the_tasks_of_a_task_group_function_are_not_certain_where_its_call_may_change_them(
    arguments: str, use: str, plain: str, where: str
) -> None:
    definition = GROUP.format(arguments=arguments)

    _assert_retries_are_not_certain(_in_a_dag(definition, use, where))
    assert _action(_in_a_dag(definition, plain, where), "retry-bounds") is RemediationAction.ADD_KWARG


@pytest.mark.parametrize("step", ["@task\ndef step():\n    pass\n\nstep()\n", "EmptyOperator(task_id='step')\n"])
@pytest.mark.parametrize(
    ("outer", "call"),
    [
        ("with TaskGroup('outer', default_args={'retries': 8}):\n", ""),
        ("@task_group(default_args={'retries': 8})\ndef outer():\n", "\nouter()\n"),
    ],
)
def test_a_task_group_function_called_where_it_is_written_stays_certain(step: str, outer: str, call: str) -> None:
    group = f"@task_group()\ndef group():\n{textwrap.indent(step, '    ')}\ngroup()\n"
    body = outer + textwrap.indent(group, "    ") + call
    source = IMPORTS + "with DAG('x'):\n" + textwrap.indent(body, "    ")

    assert _action(source, "retry-bounds") is RemediationAction.ADD_KWARG
    assert list(unchecked_settings(source_model(source))) == []


def test_what_only_the_place_of_a_call_may_set_changes_no_finding_but_its_fix() -> None:
    source = _in_a_dag(
        "@task\ndef step():\n    pass\n",
        "with TaskGroup('g', default_args={'retries': 1, 'retry_delay': 5}):\n    step()\n",
        "module",
    ).replace("default_args={'retries': 9}", "tags=['x']")

    [finding], _ = evaluate(RetryBoundsConfig(max_retries=5, min_delay_seconds=60), "retry-bounds", source)

    assert finding.status is FindingStatus.PASS
    assert finding.explanation == "task step effective retries=0 retry_delay=300 seconds"


def test_a_setting_the_file_leaves_open_is_read_the_same_wherever_the_task_is_made() -> None:
    source = _in_a_dag(
        "@task\ndef step():\n    pass\n",
        "with TaskGroup('g', default_args={'retry_delay': 5}):\n    step()\n",
        "module",
    ).replace("{'retries': 9}", "{**OTHER, 'retries': 1}")
    plain = source.replace(", default_args={'retry_delay': 5}", "")

    [expected] = _findings(plain, "retry-bounds")
    [finding] = _findings(source, "retry-bounds")

    assert finding.explanation == expected.explanation


def test_a_dict_shared_with_an_aliased_operator_is_read_as_before() -> None:
    source = (
        "from airflow.providers.standard.operators.bash import BashOperator as Shell\n"
        "from airflow.providers.standard.operators.empty import EmptyOperator\n"
        "from airflow.sdk import DAG\n\n"
        "ARGS = {'retries': 9}\n\n"
        "with DAG('x', default_args=ARGS):\n"
        "    Shell(task_id='a', default_args=ARGS)\n"
        "    EmptyOperator(task_id='b')\n"
    )

    [finding] = [each for each in _findings(source, "retry-bounds") if each.location.start_line == 9]

    # The operator under its other name is new; a fix of the other task stays where it was, with the developer.
    assert finding.fix is not None and finding.fix.action is RemediationAction.MANUAL


@pytest.mark.parametrize("where", ["module", "block"])
def test_a_fix_that_rests_on_no_doubtful_value_is_still_made(where: str) -> None:
    source = _in_a_dag(
        "@task(retries=9)\ndef step():\n    pass\n",
        "with TaskGroup('g', default_args={'retry_delay': 5}):\n    step()\n",
        where,
    )

    assert _action(source, "retry-bounds") is RemediationAction.SET_KWARG


@pytest.mark.parametrize("first", ["step()", "pass"])
def test_a_module_level_task_of_a_dag_it_is_not_read_against_is_not_certain(first: str) -> None:
    source = (
        "from airflow.sdk import DAG, task\n\n\n"
        "@task\n"
        "def step():\n"
        "    pass\n\n\n"
        "with DAG('a', default_args={'retries': 9}):\n"
        f"    {first}\n\n"
        "with DAG('b', default_args={'retries': 1}):\n"
        "    step()\n"
    )

    assert _action(source, "retry-bounds") is RemediationAction.MANUAL


def test_a_copy_in_a_dag_with_other_defaults_is_reported_for_itself() -> None:
    source = (
        "from airflow.sdk import DAG, task\n\n\n"
        "@task\n"
        "def step():\n"
        "    pass\n\n\n"
        "with DAG('a', default_args={'execution_timeout': 60}):\n"
        "    step.override(task_id='fine')()\n\n"
        "with DAG('b', default_args={'execution_timeout': 7200}):\n"
        "    step.override(task_id='long')()\n"
    )

    assert [line for line, _ in _problems(source, "effective-timeout")] == [13]


TWO_DAGS = """from airflow.sdk import dag, task


@task
def step():
    pass


@dag(default_args={{{first}}})
def one():
    step()


@dag(default_args={{{second}}})
def two():
    step()


one()
two()
"""


def test_a_function_called_in_two_decorated_dags_that_give_other_values_is_not_certain() -> None:
    source = TWO_DAGS.format(first='"retries": 1', second='"retries": 9')

    [finding] = _findings(source, "retry-bounds")
    [task] = source_model(source).tasks

    assert finding.fix is None or finding.fix.action is RemediationAction.MANUAL
    assert any(task.task_id and task.task_id in line for line in unchecked_settings(source_model(source)))


def test_a_function_called_in_two_decorated_dags_that_give_nothing_is_certain() -> None:
    source = TWO_DAGS.format(first="", second="")

    assert list(unchecked_settings(source_model(source))) == []


def test_an_operator_made_at_module_level_does_not_get_the_defaults_of_a_decorated_dag() -> None:
    source = (
        "from airflow.sdk import dag\n"
        "from airflow.providers.standard.operators.empty import EmptyOperator\n\n\n"
        "@dag(default_args={'retries': 9})\n"
        "def etl():\n"
        "    pass\n\n\n"
        "EmptyOperator(task_id='alone')\n"
    )

    [finding] = _findings(source, "retry-bounds")

    assert finding.status is FindingStatus.PASS
    assert finding.explanation == "task alone effective retries=0 retry_delay=300 seconds"


@pytest.mark.parametrize(
    "setup",
    [
        "def make():\n    EmptyOperator(task_id='t')\n\n\nmake()\n\n\n",
        "def make():\n    EmptyOperator(task_id='t')\n\n\nMAKERS = [make]\n\n\n",
        "class Maker:\n    def make(self):\n        EmptyOperator(task_id='t')\n\n\n",
    ],
)
def test_an_operator_of_a_function_that_may_run_inside_a_decorated_dag_is_not_certain(setup: str) -> None:
    source = (
        "from airflow.sdk import dag\n"
        "from airflow.providers.standard.operators.empty import EmptyOperator\n\n\n"
        f"{setup}"
        "@dag(default_args={'retries': 9})\n"
        "def etl():\n"
        "    make()\n"
    )

    [finding] = _findings(source, "retry-bounds")

    assert finding.fix is None or finding.fix.action is RemediationAction.MANUAL
    assert list(unchecked_settings(source_model(source))) != []


def test_an_operator_in_a_task_body_is_read_as_before() -> None:
    source = (
        "from airflow.sdk import dag, task\n"
        "from airflow.providers.standard.operators.empty import EmptyOperator\n\n\n"
        "@dag(default_args={'retries': 9})\n"
        "def etl():\n"
        "    @task\n"
        "    def step():\n"
        "        EmptyOperator(task_id='inner')\n\n"
        "    step()\n"
    )

    explanations = [finding.explanation for finding in _findings(source, "retry-bounds")]

    assert "task inner effective retries=0 retry_delay=300 seconds" in explanations


def test_default_args_changed_after_the_decorator_are_not_certain() -> None:
    source = (
        "from airflow.sdk import dag\n"
        "from airflow.providers.standard.operators.empty import EmptyOperator\n\n"
        "ARGS = {'retries': 1}\n\n\n"
        "@dag(default_args=ARGS)\n"
        "def etl():\n"
        "    EmptyOperator(task_id='t')\n\n\n"
        "ARGS['retries'] = 9\n"
        "etl()\n"
    )

    [finding] = _findings(source, "retry-bounds")

    assert finding.fix is None or finding.fix.action is RemediationAction.MANUAL
    assert list(unchecked_settings(source_model(source))) != []


@pytest.mark.parametrize(
    "loop",
    [
        "for name in NAMES:\n    etl(name)\n",
        "for name in NAMES:\n    @dag\n    def made():\n        pass\n",
    ],
)
def test_a_loop_that_makes_dags_through_the_decorator_is_a_dag_factory(loop: str) -> None:
    source = f"from airflow.sdk import dag\n\nNAMES = []\n\n\n@dag\ndef etl(name):\n    pass\n\n\n{loop}"

    assert _problems(source, "dynamic-dag-factory") == [(11, "FAIL")]


@pytest.mark.parametrize("decorator", ["setup", "teardown", "teardown(on_failure_fail_dagrun=True)"])
def test_a_setting_that_setup_and_teardown_cannot_take_is_left_to_the_developer(decorator: str) -> None:
    source = (
        "from airflow.sdk import DAG, setup, teardown\n\n"
        "with DAG('x'):\n\n"
        f"    @{decorator}\n"
        "    def step():\n"
        "        pass\n"
    )

    [finding] = _findings(source, "effective-timeout")

    assert finding.fix is not None and finding.fix.action is RemediationAction.MANUAL
    assert "@task" in (finding.fix.hint or "")


@pytest.mark.parametrize(
    ("imported", "made"),
    [
        ("from airflow.operators.python import PythonOperator", "PythonOperator"),
        ("from airflow.operators.python import PythonOperator as Mapped", "Mapped"),
        ("import airflow.operators.python as operators", "operators.PythonOperator"),
    ],
)
def test_a_mapped_task_of_a_forbidden_operator_is_reported(imported: str, made: str) -> None:
    source = (
        f"{imported}\nfrom airflow.sdk import DAG\n\nwith DAG('x'):\n    {made}.partial(task_id='t').expand(x=[1])\n"
    )

    assert _problems(source, "operator-allow-list") == [(5, "FAIL")]
