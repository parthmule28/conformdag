"""Airflow scheduling deterministic evaluators."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Final, cast

from conformdag.analysis import DagRecord, SourceModel, StaticValue, TaskRecord, ValueState
from conformdag.checks.common import EvaluationContext, dag_subject, finding, fix_target, task_subject
from conformdag.models import (
    CatchupPolicyConfig,
    ExecutionTimeoutConfig,
    Finding,
    FindingStatus,
    RemediationAction,
    RemediationPayload,
    RetryBoundsConfig,
    StartDateFreshnessConfig,
)


def _dag_for_task(model: SourceModel, task: TaskRecord) -> DagRecord | None:
    if task.dag_line is not None:
        for dag in model.dags:
            if dag.line == task.dag_line:
                return dag
    # A DAG of the dag decorator has only the tasks made where its function runs.
    for dag in model.dags:
        if not dag.decorated and (task.dag_name is None or task.dag_name == dag.variable_name):
            return dag
    return None


def _doubtful(model: SourceModel, task: TaskRecord, name: str, *, placement: bool = True) -> bool:
    """Whether the value of this setting depends on a name that is not certain.

    With ``placement``, so does a setting that only a DAG or task group the task runs in may give.
    """
    if name in task.values:
        return task.doubtful(name)
    if name in task.unwritable or (placement and name in task.uncertain):
        return True
    if task.defaults and name in task.defaults:
        return False
    # A part of the task's own settings that cannot be read may give this one.
    if task.unread or name in task.unresolved_defaults:
        return True
    dag = _dag_for_task(model, task)
    if dag is None:
        return False
    # A part of the DAG's settings that cannot be read may give one that was not found.
    return dag.doubtful(name) or (name not in dag.defaults and bool(dag.unread))


def _judged(model: SourceModel, settings: tuple[str, ...]) -> Iterator[TaskRecord]:
    """Yield the records a check of these settings judges.

    A copy made by override() that takes them from the decorator is judged with the function, so that
    they are reported once. A function used only through override() is judged only for such copies.
    """
    covered: set[int] = set()
    shared: set[int] = set()
    for index, task in enumerate(model.tasks):
        if task.override_of is None:
            continue
        function = model.tasks[task.override_of]
        if all(
            name not in task.overridden and _reading(model, task, name) == _reading(model, function, name)
            for name in settings
        ):
            covered.add(index)
            shared.add(task.override_of)
    for index, task in enumerate(model.tasks):
        if index not in covered and (not task.definition_only or index in shared):
            yield task


def _reading(model: SourceModel, task: TaskRecord, name: str) -> tuple[StaticValue, bool]:
    return _written_value(model, task, name), _doubtful(model, task, name)


def _reaches_other_copies(model: SourceModel, task: TaskRecord, name: str) -> bool:
    """Whether writing the setting for this record also sets it on a copy that gets it from elsewhere.

    An argument of a decorator or of override() comes before any default_args.
    """
    made: set[int | None] = set()
    for index, copy in enumerate(model.tasks):  # a copy comes after what it copies
        if copy is task:
            made.add(index)
        elif copy.override_of in made:
            made.add(index)
            given = name in copy.values or name in copy.unresolved_kwargs
            if not given and _reading(model, copy, name) != _reading(model, task, name):
                return True
    return False


_COPY_HINT: Final = "an override() of this task gets the setting from elsewhere; change it by hand"


def _manual(fix_kind: str, task: TaskRecord, hint: str) -> RemediationPayload:
    return RemediationPayload(
        fix_kind=fix_kind,
        action=RemediationAction.MANUAL,
        target=fix_target(task.line, task.task_id or task.qualified_name, "task-call"),
        hint=hint,
    )


def _action(task: TaskRecord, name: str) -> RemediationAction:
    """Whether a fix replaces the setting in the call or decorator, or adds it there."""
    written = name in task.values and name not in task.inherited
    return RemediationAction.SET_KWARG if written else RemediationAction.ADD_KWARG


def _by_hand(fix_kind: str, task: TaskRecord) -> RemediationPayload:
    """The remediation where a value is doubtful: nothing is written over it."""
    return _manual(fix_kind, task, "the value may differ when Airflow runs; check it and change it by hand")


def _not_writable(fix_kind: str, task: TaskRecord) -> RemediationPayload:
    return _manual(
        fix_kind, task, "a ** argument of this call gives the setting, or may; change it where it is defined"
    )


# What Airflow 3.3.0 gives a task when these are not set.
_AIRFLOW_DEFAULTS: Final = {"retries": 0, "retry_delay": 300}


def _effective_value(model: SourceModel, task: TaskRecord, name: str) -> StaticValue:
    """Return the setting the task gets in Airflow.

    A default stands only where the setting is certainly not set. Elsewhere it is read as before.
    """
    written = _written_value(model, task, name)
    unset = written.state is ValueState.ABSENT or (written.state is ValueState.RESOLVED and written.value is None)
    # What only placement leaves open stops a fix, but is read as if the places gave nothing.
    if unset and name in _AIRFLOW_DEFAULTS and not _doubtful(model, task, name, placement=False):
        return StaticValue(ValueState.RESOLVED, _AIRFLOW_DEFAULTS[name])
    return written


def _written_value(model: SourceModel, task: TaskRecord, name: str) -> StaticValue:
    """Return the setting as the source gives it to the task."""
    if name in task.unresolved_kwargs:
        return StaticValue(ValueState.UNRESOLVED)
    if name in task.values:
        return StaticValue(ValueState.RESOLVED, task.values[name])
    # A ** argument comes before any default, so one that may give the setting leaves none certain.
    if task.defaults and name in task.defaults and name not in task.unwritable:
        return StaticValue(ValueState.RESOLVED, task.defaults[name])
    dag = _dag_for_task(model, task)
    if dag is None:
        return StaticValue(ValueState.ABSENT)
    # What the task itself cannot be read to set may override the DAG, so nothing newer is claimed.
    defaults, unresolved = (
        (dag.earlier_defaults, dag.earlier_unresolved) if task.unread else (dag.defaults, dag.unresolved_defaults)
    )
    if name in unresolved:
        return StaticValue(ValueState.UNRESOLVED)
    if name in defaults:
        return StaticValue(ValueState.RESOLVED, defaults[name])
    return StaticValue(ValueState.ABSENT)


class TimeoutEvaluator:
    policy_id = "AIR-DET-003"

    def evaluate(self, context: EvaluationContext) -> list[Finding]:
        configuration = cast(ExecutionTimeoutConfig, context.policy.configuration)
        findings: list[Finding] = []
        for model in context.models:
            for task in _judged(model, ("execution_timeout",)):
                resolved = _effective_value(model, task, "execution_timeout")
                if resolved.state is ValueState.UNRESOLVED:
                    findings.append(
                        finding(
                            context.policy,
                            model,
                            task.line,
                            FindingStatus.ERROR,
                            f"task {task.task_id or task.qualified_name} has an unresolved execution_timeout; "
                            "the effective value cannot be verified statically",
                            task_subject(model, task, "timeout:unresolved"),
                        )
                    )
                    continue
                value = resolved.value if resolved.state is ValueState.RESOLVED else None
                if resolved.state is ValueState.ABSENT:
                    value = configuration.approved_default_seconds
                seconds = float(value) if isinstance(value, (int, float)) else None
                valid = (
                    seconds is not None
                    and (configuration.min_seconds is None or seconds >= configuration.min_seconds)
                    and (configuration.max_seconds is None or seconds <= configuration.max_seconds)
                )
                status = FindingStatus.PASS if valid else FindingStatus.FAIL
                detail = f"task {task.task_id or task.qualified_name} effective timeout={value!r} seconds"
                payload: RemediationPayload | None = None
                if status is FindingStatus.FAIL:
                    target_seconds = self._target_seconds(configuration, seconds)
                    if target_seconds is None:
                        payload = RemediationPayload(
                            fix_kind="execution-timeout",
                            action=RemediationAction.MANUAL,
                            target=fix_target(task.line, task.task_id or task.qualified_name, "task-call"),
                            hint="policy sets no approved default or bounds; configure approved_default_seconds",
                        )
                    elif "execution_timeout" in task.unwritable:
                        payload = _not_writable("execution-timeout", task)
                    elif _doubtful(model, task, "execution_timeout"):
                        payload = _by_hand("execution-timeout", task)
                    elif task.manual_hint:
                        payload = _manual("execution-timeout", task, task.manual_hint)
                    elif _reaches_other_copies(model, task, "execution_timeout"):
                        payload = _manual("execution-timeout", task, _COPY_HINT)
                    else:
                        payload = RemediationPayload(
                            fix_kind="execution-timeout",
                            action=_action(task, "execution_timeout"),
                            kwarg="execution_timeout",
                            target=fix_target(task.line, task.task_id or task.qualified_name, "task-call"),
                            value=str(int(target_seconds)),
                            hint=f"sets execution_timeout=timedelta(seconds={int(target_seconds)}) on the task",
                        )
                findings.append(
                    finding(
                        context.policy,
                        model,
                        task.line,
                        status,
                        detail,
                        task_subject(model, task, f"timeout:{value!r}"),
                        fix_payload=payload,
                    )
                )
        return findings

    @staticmethod
    def _target_seconds(configuration: ExecutionTimeoutConfig, seconds: float | None) -> int | None:
        if seconds is None:
            if configuration.approved_default_seconds is not None:
                return configuration.approved_default_seconds
            if configuration.max_seconds is not None:
                return configuration.max_seconds
            if configuration.min_seconds is not None:
                return configuration.min_seconds
            return None
        if configuration.min_seconds is not None and seconds < configuration.min_seconds:
            return configuration.min_seconds
        if configuration.max_seconds is not None and seconds > configuration.max_seconds:
            return configuration.max_seconds
        return None


class RetryEvaluator:
    policy_id = "AIR-DET-004"

    def evaluate(self, context: EvaluationContext) -> list[Finding]:
        configuration = cast(RetryBoundsConfig, context.policy.configuration)
        findings: list[Finding] = []
        for model in context.models:
            for task in _judged(model, ("retries", "retry_delay")):
                retries_value = _effective_value(model, task, "retries")
                delay_value = _effective_value(model, task, "retry_delay")
                unresolved = [
                    name
                    for name, value in (("retries", retries_value), ("retry_delay", delay_value))
                    if value.state is ValueState.UNRESOLVED
                ]
                if unresolved:
                    findings.append(self._unresolved_finding(context, model, task, sorted(unresolved)))
                    continue
                retries = retries_value.value if retries_value.state is ValueState.RESOLVED else 0
                delay = delay_value.value if delay_value.state is ValueState.RESOLVED else 0
                # The anchor keeps the numbers the source writes, 0 where it has none, so that
                # existing baselines and suppressions still match.
                written_retries, written_delay = (
                    written.value if written.state is ValueState.RESOLVED else 0
                    for written in (_written_value(model, task, name) for name in ("retries", "retry_delay"))
                )
                # A task that is never retried never waits, so an unset delay is not held to the bounds.
                unset_delay = _written_value(model, task, "retry_delay").value is None
                never_waits = unset_delay and retries == 0
                if unset_delay and _doubtful(model, task, "retries", placement=False):
                    # It may never be retried, so it is not failed for a delay it may never wait.
                    delay, never_waits = 0, configuration.min_delay_seconds <= 0
                valid = (
                    isinstance(retries, (int, float))
                    and configuration.min_retries <= retries <= configuration.max_retries
                    and (configuration.allow_zero_retries or retries > 0)
                    and isinstance(delay, (int, float))
                    and (
                        never_waits
                        or (
                            delay >= configuration.min_delay_seconds
                            and (configuration.max_delay_seconds is None or delay <= configuration.max_delay_seconds)
                        )
                    )
                )
                status = FindingStatus.PASS if valid else FindingStatus.FAIL
                detail = (
                    f"task {task.task_id or task.qualified_name} effective retries={retries!r} "
                    f"retry_delay={delay!r} seconds"
                )
                payload: RemediationPayload | None = None
                if status is FindingStatus.FAIL:
                    payload = self._payload(configuration, task, retries, delay)
                    # The setting that is written, and any value the choice of it rests on.
                    if any(
                        _doubtful(model, task, name)
                        and (name == payload.kwarg or _written_value(model, task, name).value is not None)
                        for name in ("retries", "retry_delay")
                    ):
                        payload = _by_hand("retry-bounds", task)
                    elif payload.kwarg in task.unwritable:
                        payload = _not_writable("retry-bounds", task)
                    elif task.manual_hint and payload.action is not RemediationAction.MANUAL:
                        payload = _manual("retry-bounds", task, task.manual_hint)
                    elif payload.kwarg and _reaches_other_copies(model, task, payload.kwarg):
                        payload = _manual("retry-bounds", task, _COPY_HINT)
                findings.append(
                    finding(
                        context.policy,
                        model,
                        task.line,
                        status,
                        detail,
                        task_subject(
                            model,
                            task,
                            f"retry:{written_retries!r}:{written_delay!r}",
                        ),
                        fix_payload=payload,
                    )
                )
        return findings

    @staticmethod
    def _unresolved_finding(
        context: EvaluationContext,
        model: SourceModel,
        task: TaskRecord,
        unresolved: list[str],
    ) -> Finding:
        task_label = task.task_id or task.qualified_name
        names = ", ".join(unresolved)
        return finding(
            context.policy,
            model,
            task.line,
            FindingStatus.ERROR,
            f"task {task_label} sets dynamic {names}; the effective value cannot be verified statically",
            task_subject(model, task, f"retry:unresolved:{'+'.join(unresolved)}"),
            fix_payload=RemediationPayload(
                fix_kind="retry-bounds",
                action=RemediationAction.MANUAL,
                target=fix_target(task.line, task_label, "task-call"),
                hint="replace the dynamic value with numeric literals within policy bounds",
            ),
        )

    @staticmethod
    def _payload(
        configuration: RetryBoundsConfig,
        task: TaskRecord,
        retries: object,
        delay: object,
    ) -> RemediationPayload:
        enclosing = task.task_id or task.qualified_name
        if not isinstance(retries, (int, float)) or not isinstance(delay, (int, float)):
            return RemediationPayload(
                fix_kind="retry-bounds",
                action=RemediationAction.MANUAL,
                target=fix_target(task.line, enclosing, "task-call"),
                hint="retries or retry_delay is not a numeric literal; set them manually",
            )
        new_retries = int(retries)
        if new_retries < configuration.min_retries:
            new_retries = configuration.min_retries
        elif new_retries > configuration.max_retries:
            new_retries = configuration.max_retries
        elif new_retries == 0 and not configuration.allow_zero_retries:
            new_retries = max(configuration.min_retries, 1)
        new_delay: int | None = None
        if delay < configuration.min_delay_seconds:
            new_delay = configuration.min_delay_seconds
        elif configuration.max_delay_seconds is not None and delay > configuration.max_delay_seconds:
            new_delay = configuration.max_delay_seconds
        retries_changed = new_retries != int(retries)
        if retries_changed:
            hint = f"sets retries={new_retries} on the task"
            if new_delay is not None:
                hint += f" and retry_delay=timedelta(seconds={new_delay})"
            return RemediationPayload(
                fix_kind="retry-bounds",
                action=_action(task, "retries"),
                kwarg="retries",
                target=fix_target(task.line, enclosing, "task-call"),
                value=str(new_retries),
                hint=hint,
            )
        if new_delay is not None:
            return RemediationPayload(
                fix_kind="retry-bounds",
                action=_action(task, "retry_delay"),
                kwarg="retry_delay",
                target=fix_target(task.line, enclosing, "task-call"),
                value=str(new_delay),
                hint=f"sets retry_delay=timedelta(seconds={new_delay}) on the task",
            )
        return RemediationPayload(
            fix_kind="retry-bounds",
            action=RemediationAction.MANUAL,
            target=fix_target(task.line, enclosing, "task-call"),
            hint="retry values could not be clamped into policy bounds automatically",
        )


class StartDateFreshnessEvaluator:
    """Deterministic check kind: ``start-date-freshness``."""

    policy_id = "AIR-DET-007"

    def evaluate(self, context: EvaluationContext) -> list[Finding]:
        configuration = cast(StartDateFreshnessConfig, context.policy.configuration)
        findings: list[Finding] = []
        current_year = datetime.now(UTC).year
        for model in context.models:
            for dag in model.dags:
                # The identity says "missing" unless the call writes the date out, however it was
                # read, so that existing baselines and suppressions still match.
                subject = dag_subject(model, dag, "start_date" if dag.start_date_written else "start_date:missing")
                if dag.start_date is None:
                    findings.append(
                        finding(
                            context.policy,
                            model,
                            dag.line,
                            FindingStatus.FAIL,
                            "start_date is missing or could not be resolved statically; "
                            f"set a recent timezone-aware start_date no older than "
                            f"{configuration.max_age_years} year(s)",
                            subject,
                            fix_payload=RemediationPayload(
                                fix_kind="start-date-freshness",
                                action=RemediationAction.MANUAL,
                                target=fix_target(dag.line, dag.variable_name, "dag-call"),
                                hint="move start_date to a recent timezone-aware date "
                                "(e.g. pendulum.datetime(..., tz='UTC'))",
                            ),
                        )
                    )
                    continue
                year, month, day = dag.start_date
                naive = dag.start_date_tz is False
                stale = (current_year - year) > configuration.max_age_years
                if not stale and not (naive and configuration.require_timezone):
                    continue
                problems: list[str] = []
                if stale:
                    problems.append(
                        f"start_date {year:04d}-{month:02d}-{day:02d} is older than "
                        f"{configuration.max_age_years} year(s)"
                    )
                if naive and configuration.require_timezone:
                    problems.append("start_date has no timezone")
                findings.append(
                    finding(
                        context.policy,
                        model,
                        dag.line,
                        FindingStatus.FAIL,
                        "; ".join(problems),
                        subject,
                        fix_payload=RemediationPayload(
                            fix_kind="start-date-freshness",
                            action=RemediationAction.MANUAL,
                            target=fix_target(dag.line, dag.variable_name, "dag-call"),
                            hint="move start_date to a recent timezone-aware date "
                            "(e.g. pendulum.datetime(..., tz='UTC'))",
                        ),
                    )
                )
        return findings


class CatchupPolicyEvaluator:
    """Deterministic check kind: ``catchup-policy``."""

    policy_id = "AIR-DET-008"

    def evaluate(self, context: EvaluationContext) -> list[Finding]:
        configuration = cast(CatchupPolicyConfig, context.policy.configuration)
        findings: list[Finding] = []
        for model in context.models:
            for dag in model.dags:
                if dag.catchup is not True or configuration.allow_catchup:
                    continue
                payload = RemediationPayload(
                    fix_kind="catchup-policy",
                    action=RemediationAction.SET_KWARG,
                    kwarg="catchup",
                    target=fix_target(dag.line, dag.variable_name, "dag-call"),
                    value="False",
                    hint="sets catchup=False on the DAG call",
                )
                if "catchup" in dag.unwritable:
                    payload = RemediationPayload(
                        fix_kind="catchup-policy",
                        action=RemediationAction.MANUAL,
                        target=fix_target(dag.line, dag.variable_name, "dag-call"),
                        hint="a ** argument of this call gives catchup, or may; change it where it is defined",
                    )
                findings.append(
                    finding(
                        context.policy,
                        model,
                        dag.line,
                        FindingStatus.FAIL,
                        f"catchup is enabled for {dag.variable_name or 'dag'}; with a stale "
                        "start_date this schedules every missed interval (backfill bomb)",
                        dag_subject(model, dag, "catchup"),
                        fix_payload=payload,
                    )
                )
        return findings
