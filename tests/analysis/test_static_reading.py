"""What source analysis reads from the Python around DAGs and tasks, as the checks see it."""

import pytest

from conformdag.models import (
    DynamicDagFactoryConfig,
    ExecutionTimeoutConfig,
    FindingStatus,
    PolicyConfiguration,
    RequiredOwnerConfig,
    RequiredTagsConfig,
    RetryBoundsConfig,
    SensitiveLoggingConfig,
    StartDateFreshnessConfig,
    TopLevelIOConfig,
)

from .check_pack_support import evaluate, source_model

RETRIES = RetryBoundsConfig(max_retries=1)


def _statuses_and_explanations(
    configuration: PolicyConfiguration, check: str, source: str
) -> list[tuple[FindingStatus, str]]:
    findings, _ = evaluate(configuration, check, source)
    return [(finding.status, finding.explanation or "") for finding in findings]


def _fails_with_99_retries(source: str) -> bool:
    findings = _statuses_and_explanations(RETRIES, "retry-bounds", source)
    return [status for status, _ in findings] == [FindingStatus.FAIL] and "retries=99" in findings[0][1]


def test_a_task_group_block_keeps_the_task_in_its_dag() -> None:
    source = (
        "with DAG(dag_id='first', default_args={'retries': 0}):\n"
        "    pass\n"
        "with DAG(dag_id='second', default_args={'retries': 99}):\n"
        "    with TaskGroup('load') as group:\n"
        "        EmptyOperator(task_id='t')\n"
    )

    assert _fails_with_99_retries(source)


def test_calls_inside_an_async_function_are_not_module_level_calls() -> None:
    source = "requests.get('a')\nasync def fetch():\n    requests.get('b')\n"

    findings, _ = evaluate(TopLevelIOConfig(forbidden_calls=["requests.get"]), "module-scope-io", source)

    assert [finding.location.start_line for finding in findings] == [1]


def test_an_async_taskflow_task_is_checked() -> None:
    assert _fails_with_99_retries("@task(retries=99)\nasync def fetch():\n    return 1\n")


def test_a_taskflow_task_in_a_dag_decorated_function_is_checked() -> None:
    source = "@dag(schedule=None)\ndef build():\n    @task(retries=99)\n    def extract():\n        return 1\n"

    assert _fails_with_99_retries(source)


@pytest.mark.parametrize(
    ("source", "flagged_lines"),
    [
        pytest.param("for name in NAMES:\n    DAG(dag_id=name)\n", [1], id="loop_that_builds_dags"),
        pytest.param(
            "with DAG(dag_id='a'):\n    for name in NAMES:\n        EmptyOperator(task_id=name)\n",
            [],
            id="loop_that_builds_tasks_in_one_dag",
        ),
        pytest.param(
            "def build():\n    for name in NAMES:\n        DAG(dag_id=name)\n", [], id="loop_inside_a_function"
        ),
    ],
)
def test_only_a_module_level_loop_that_builds_dags_is_reported(source: str, flagged_lines: list[int]) -> None:
    findings, _ = evaluate(DynamicDagFactoryConfig(), "dynamic-dag-factory", source)

    assert [finding.location.start_line for finding in findings] == flagged_lines


@pytest.mark.parametrize("decorator", ["functools.cache", "handlers['extract']", "wrap('extract')"])
def test_another_decorator_on_a_task_does_not_hide_it(decorator: str) -> None:
    assert _fails_with_99_retries(f"@{decorator}\n@task(retries=99)\ndef extract():\n    return 1\n")


def test_a_task_with_unpacked_settings_is_still_a_task() -> None:
    model = source_model("@task(**SETTINGS)\ndef extract():\n    return 1\n")

    assert [task.task_id for task in model.tasks] == ["extract"]


def test_literal_default_args_are_read_next_to_unpacked_ones() -> None:
    source = (
        "with DAG(dag_id='a', default_args={**COMMON, 'owner': 'platform', 'retries': 99}):\n"
        "    EmptyOperator(task_id='t')\n"
    )

    owner = _statuses_and_explanations(RequiredOwnerConfig(allowed_values=["platform"]), "effective-owner", source)

    assert [status for status, _ in owner] == [FindingStatus.PASS]
    assert _fails_with_99_retries(source)


def test_an_operator_with_unpacked_arguments_is_checked_on_its_literal_ones() -> None:
    assert _fails_with_99_retries("EmptyOperator(task_id='t', retries=99, **common)\n")


def test_the_dag_argument_picks_that_dag_among_several() -> None:
    source = (
        "first = DAG(dag_id='first', default_args={'retries': 0})\n"
        "second = DAG(dag_id='second', default_args={'retries': 99})\n"
        "third = DAG(dag_id='third', default_args={'retries': 0})\n"
        "EmptyOperator(task_id='t', dag=second)\n"
    )

    assert _fails_with_99_retries(source)


@pytest.mark.parametrize("duration", ["timedelta(**LIMITS)", "timedelta(seconds=LIMIT)"])
def test_a_duration_that_cannot_be_computed_is_an_error(duration: str) -> None:
    source = f"LIMIT = '60'\nEmptyOperator(task_id='t', execution_timeout={duration})\n"

    findings = _statuses_and_explanations(ExecutionTimeoutConfig(max_seconds=3600), "effective-timeout", source)

    assert [status for status, _ in findings] == [FindingStatus.ERROR]


@pytest.mark.parametrize(
    ("configuration", "check", "argument"),
    [
        pytest.param(StartDateFreshnessConfig(), "start-date-freshness", "start_date=START", id="date_from_a_name"),
        pytest.param(StartDateFreshnessConfig(), "start-date-freshness", "start_date='yesterday'", id="date_as_a_word"),
        pytest.param(
            StartDateFreshnessConfig(),
            "start-date-freshness",
            "start_date=pendulum.datetime(YEAR, 1, 1, tz='UTC')",
            id="date_with_a_computed_year",
        ),
        pytest.param(RequiredTagsConfig(required_keys=["domain"]), "tags", "tags=get_tags()", id="computed_tags"),
    ],
)
def test_a_dag_argument_that_cannot_be_read_is_not_a_pass(
    configuration: PolicyConfiguration, check: str, argument: str
) -> None:
    findings = _statuses_and_explanations(configuration, check, f"DAG(dag_id='a', {argument})\n")

    assert [status for status, _ in findings] == [FindingStatus.FAIL]


def test_a_credential_assigned_through_another_name_is_reported() -> None:
    source = "PLACEHOLDER = 'abc123'\nAPI_TOKEN = PLACEHOLDER\n"

    findings, _ = evaluate(SensitiveLoggingConfig(), "sensitive-logging", source)

    assert [finding.location.start_line for finding in findings] == [2]
