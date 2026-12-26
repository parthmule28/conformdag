"""Codemods replace the value a finding names, and refuse an edit they cannot place."""

import pytest

from analysis.check_pack_support import evaluate
from conformdag.fixing.codemods import generate_spans
from conformdag.fixing.specs import apply_spans
from conformdag.models import (
    ExecutionTimeoutConfig,
    FindingStatus,
    PolicyConfiguration,
    RemediationAction,
    RemediationPayload,
    RemediationTarget,
    RetryBoundsConfig,
)

RETRIES = RetryBoundsConfig(max_retries=5)


@pytest.mark.parametrize(
    ("configuration", "check", "source", "expected"),
    [
        pytest.param(
            ExecutionTimeoutConfig(max_seconds=30),
            "effective-timeout",
            "task = EmptyOperator(task_id=NAME, execution_timeout=timedelta(seconds=90))\n",
            "task = EmptyOperator(task_id=NAME, execution_timeout=timedelta(seconds=30))\n",
            id="task_id_that_is_computed",
        ),
        pytest.param(
            RETRIES,
            "retry-bounds",
            "@keep_context\n@task(retries=99)\ndef extract():\n    return 1\n",
            "@keep_context\n@task(retries=5)\ndef extract():\n    return 1\n",
            id="task_decorator_below_another_decorator",
        ),
        pytest.param(
            RETRIES,
            "retry-bounds",
            "registry['build']()\ntask = EmptyOperator(task_id='t', retries=9)\n",
            "registry['build']()\ntask = EmptyOperator(task_id='t', retries=5)\n",
            id="file_with_a_call_through_a_subscript",
        ),
    ],
)
def test_the_suggested_fix_rewrites_the_named_call(
    configuration: PolicyConfiguration, check: str, source: str, expected: str
) -> None:
    findings, _ = evaluate(configuration, check, source)
    payload = next(finding.fix for finding in findings if finding.status is FindingStatus.FAIL)
    assert payload is not None

    generated = generate_spans(source, payload)

    assert generated is not None
    updated = apply_spans(source, generated[0])
    assert updated == expected
    compile(updated, "dag.py", "exec")


def _payload(fix_kind: str, action: RemediationAction, kwarg: str | None, value: str | None) -> RemediationPayload:
    return RemediationPayload(
        fix_kind=fix_kind,
        action=action,
        kwarg=kwarg,
        value=value,
        target=RemediationTarget(line=1, column=0, enclosing="t", node="task-call"),
    )


DAG_SOURCE = "dag = DAG(dag_id='a')\n"
TASK_SOURCE = "t = EmptyOperator(task_id='t')\n"
ADD = RemediationAction.ADD_KWARG
SET = RemediationAction.SET_KWARG
TAGS = RemediationAction.ADD_TAGS


@pytest.mark.parametrize(
    ("payload", "source"),
    [
        pytest.param(_payload("required-tags", TAGS, "tags", '["a"]'), "x = 1\n", id="tags_without_a_dag"),
        pytest.param(_payload("required-tags", TAGS, "tags", None), DAG_SOURCE, id="tags_without_a_value"),
        pytest.param(_payload("required-tags", TAGS, "tags", '"a"'), DAG_SOURCE, id="tags_that_are_not_a_list"),
        pytest.param(_payload("required-tags", TAGS, "tags", "[1]"), DAG_SOURCE, id="tags_that_are_not_text"),
        pytest.param(_payload("required-tags", TAGS, "tags", "[]"), DAG_SOURCE, id="tags_with_nothing_to_add"),
        pytest.param(_payload("execution-timeout", ADD, "execution_timeout", "30"), "x = 1\n", id="timeout_no_task"),
        pytest.param(_payload("execution-timeout", ADD, "execution_timeout", None), TASK_SOURCE, id="timeout_no_value"),
        pytest.param(
            _payload("execution-timeout", SET, "execution_timeout", "30"), TASK_SOURCE, id="timeout_not_written"
        ),
        pytest.param(_payload("retry-bounds", ADD, "retries", "1"), "x = 1\n", id="retries_no_task"),
        pytest.param(_payload("retry-bounds", ADD, "retries", None), TASK_SOURCE, id="retries_no_value"),
        pytest.param(_payload("retry-bounds", ADD, None, "1"), TASK_SOURCE, id="retries_no_argument_name"),
        pytest.param(_payload("retry-bounds", ADD, "retry_jitter", "1"), TASK_SOURCE, id="retries_other_argument"),
        pytest.param(_payload("retry-bounds", SET, "retries", "1"), TASK_SOURCE, id="retries_not_written"),
        pytest.param(_payload("catchup-policy", SET, "catchup", "False"), "x = 1\n", id="catchup_without_a_dag"),
        pytest.param(_payload("catchup-policy", SET, "catchup", "False"), DAG_SOURCE, id="catchup_not_written"),
    ],
)
def test_a_fix_that_cannot_be_placed_is_refused(payload: RemediationPayload, source: str) -> None:
    assert generate_spans(source, payload) is None
