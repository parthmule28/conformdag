"""TaskFlow source analysis tests."""

from conformdag.models import (
    FindingStatus,
    RetryBoundsConfig,
)

from .check_pack_support import TASKFLOW_DAG
from .check_pack_support import evaluate as _evaluate
from .check_pack_support import source_model as _source_model


def test_taskflow_tasks_are_visible_to_the_analyzer() -> None:
    model = _source_model(TASKFLOW_DAG)

    taskflow_tasks = [task for task in model.tasks if task.taskflow]
    assert len(taskflow_tasks) == 2
    extract = next(task for task in taskflow_tasks if task.task_id == "extract")
    assert extract.values.get("retries") == 99
    assert all(task.dag_name == "dag" for task in taskflow_tasks)


def test_taskflow_tasks_inherit_with_dag_default_args() -> None:
    source = (
        "from airflow.decorators import task\n"
        "from airflow import DAG\n\n"
        "with DAG(dag_id='x', default_args={'retries': 3}) as dag:\n"
        "    @task\n"
        "    def extract():\n"
        "        return 1\n"
    )

    findings, model = _evaluate(RetryBoundsConfig(max_retries=1), "retry-bounds", source)

    assert findings[0].status is FindingStatus.FAIL
    assert findings[0].explanation == "task extract effective retries=3 retry_delay=300 seconds"
    assert model.dags[0].variable_name == "dag"


def test_explicit_operator_dag_binding_wins_over_enclosing_context() -> None:
    source = (
        "from airflow import DAG\n"
        "from airflow.providers.standard.operators.empty import EmptyOperator\n"
        "other = DAG(dag_id='other', default_args={'retries': 99})\n"
        "with DAG(dag_id='context', default_args={'retries': 2}) as dag:\n"
        "    task = EmptyOperator(task_id='t', dag=other)\n"
    )

    findings, _ = _evaluate(RetryBoundsConfig(max_retries=1), "retry-bounds", source)

    assert [finding.status for finding in findings] == [FindingStatus.FAIL]
    assert findings[0].explanation == "task t effective retries=99 retry_delay=300 seconds"


def test_operator_tasks_resolve_defaults_by_enclosing_context_line() -> None:
    source = (
        "from airflow import DAG\n"
        "from airflow.providers.standard.operators.empty import EmptyOperator\n"
        "with DAG(dag_id='one', default_args={'retries': 1}):\n"
        "    first = EmptyOperator(task_id='first')\n"
        "with DAG(dag_id='two', default_args={'retries': 5}):\n"
        "    second = EmptyOperator(task_id='second')\n"
    )

    findings, _ = _evaluate(RetryBoundsConfig(max_retries=1), "retry-bounds", source)

    assert [finding.status for finding in findings] == [FindingStatus.PASS, FindingStatus.FAIL]
    assert findings[1].explanation == "task second effective retries=5 retry_delay=300 seconds"
