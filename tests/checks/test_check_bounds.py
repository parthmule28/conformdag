"""Where the deterministic checks draw their lines, and what they suggest instead."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from analysis.check_pack_support import evaluate, source_model
from conformdag.checks.common import EvaluationPhaseError
from conformdag.checks.evaluate import evaluate_deterministic
from conformdag.models import (
    EnforcementConfig,
    EnforcementType,
    ExecutionTimeoutConfig,
    FindingStatus,
    ForbiddenOperatorsConfig,
    LifecycleStatus,
    Ownership,
    Policy,
    PolicyConfiguration,
    PolicySource,
    RequiredOwnerConfig,
    RequiredTagsConfig,
    RetryBoundsConfig,
    Severity,
    StartDateFreshnessConfig,
)


@pytest.mark.parametrize(
    ("allowed_values", "owner", "status"),
    [
        pytest.param([], "team-data", FindingStatus.PASS, id="whole_owner_matches"),
        pytest.param([], "team-data-2", FindingStatus.FAIL, id="only_the_start_matches"),
        pytest.param([], "old-team-data", FindingStatus.FAIL, id="only_the_end_matches"),
        pytest.param(["team-data", "platform"], "team-data", FindingStatus.PASS, id="listed_and_matching"),
        pytest.param(["team-data", "platform"], "platform", FindingStatus.FAIL, id="listed_but_not_matching"),
        pytest.param(["team-data", "platform"], "team-ml", FindingStatus.FAIL, id="matching_but_not_listed"),
    ],
)
def test_an_owner_must_satisfy_both_the_pattern_and_the_list(
    allowed_values: list[str], owner: str, status: FindingStatus
) -> None:
    configuration = RequiredOwnerConfig(allowed_pattern="team-[a-z]+", allowed_values=allowed_values)

    findings, _ = evaluate(configuration, "effective-owner", f"DAG(dag_id='a', default_args={{'owner': '{owner}'}})\n")

    assert [finding.status for finding in findings] == [status]


def _suggestion(configuration: PolicyConfiguration, check: str, arguments: str) -> tuple[str | None, str | None]:
    findings, _ = evaluate(configuration, check, f"EmptyOperator(task_id='t', {arguments})\n")
    assert [finding.status for finding in findings] == [FindingStatus.FAIL]
    assert findings[0].fix is not None
    return findings[0].fix.kwarg, findings[0].fix.value


@pytest.mark.parametrize(
    ("configuration", "written", "suggested"),
    [
        pytest.param(ExecutionTimeoutConfig(min_seconds=60, max_seconds=3600), "5", "60", id="below_the_minimum"),
        pytest.param(ExecutionTimeoutConfig(min_seconds=60, max_seconds=3600), "7200", "3600", id="above_the_maximum"),
        pytest.param(ExecutionTimeoutConfig(min_seconds=60, max_seconds=3600), "None", "3600", id="none_takes_maximum"),
        pytest.param(ExecutionTimeoutConfig(min_seconds=60), "None", "60", id="none_takes_minimum"),
        pytest.param(
            ExecutionTimeoutConfig(min_seconds=60, max_seconds=3600, approved_default_seconds=600),
            "None",
            "600",
            id="none_takes_approved_default",
        ),
        pytest.param(ExecutionTimeoutConfig(), "None", None, id="nothing_to_offer"),
    ],
)
def test_the_suggested_timeout_is_inside_the_policy_bounds(
    configuration: ExecutionTimeoutConfig, written: str, suggested: str | None
) -> None:
    _, value = _suggestion(configuration, "effective-timeout", f"execution_timeout={written}")

    assert value == suggested


@pytest.mark.parametrize(
    ("configuration", "arguments", "suggested"),
    [
        pytest.param(
            RetryBoundsConfig(min_retries=2, max_retries=5), "retries=1", ("retries", "2"), id="too_few_retries"
        ),
        pytest.param(
            RetryBoundsConfig(max_retries=5, min_delay_seconds=60),
            "retries=1, retry_delay=timedelta(seconds=5)",
            ("retry_delay", "60"),
            id="delay_too_short",
        ),
    ],
)
def test_the_suggested_retry_setting_is_inside_the_policy_bounds(
    configuration: RetryBoundsConfig, arguments: str, suggested: tuple[str, str]
) -> None:
    assert _suggestion(configuration, "retry-bounds", arguments) == suggested


@pytest.mark.parametrize(
    ("years_old", "timezone", "require_timezone", "problems"),
    [
        pytest.param(2, ", tzinfo=UTC", True, [], id="as_old_as_allowed"),
        pytest.param(3, ", tzinfo=UTC", True, ["older than"], id="stale"),
        pytest.param(0, "", True, ["no timezone"], id="naive"),
        pytest.param(0, "", False, [], id="naive_when_allowed"),
        pytest.param(3, "", True, ["older than", "no timezone"], id="stale_and_naive"),
        pytest.param(3, "", False, ["older than"], id="stale_when_naive_is_allowed"),
    ],
)
def test_a_start_date_is_reported_for_age_and_for_a_missing_timezone(
    years_old: int, timezone: str, require_timezone: bool, problems: list[str]
) -> None:
    year = datetime.now(UTC).year - years_old
    configuration = StartDateFreshnessConfig(max_age_years=2, require_timezone=require_timezone)
    source = f"from datetime import UTC, datetime\nDAG(dag_id='a', start_date=datetime({year}, 1, 1{timezone}))\n"

    findings, _ = evaluate(configuration, "start-date-freshness", source)

    explanations = " ".join(finding.explanation or "" for finding in findings)
    assert [problem for problem in ("older than", "no timezone") if problem in explanations] == problems
    assert len(findings) == (1 if problems else 0)


@pytest.mark.parametrize(
    "source",
    [
        "from airflow.operators.python import PythonOperator as Run\nRun(task_id='t')\n",
        "from airflow.operators import python as operators\noperators.PythonOperator(task_id='t')\n",
        "import airflow.operators.python as operators\noperators.PythonOperator(task_id='t')\n",
        "import airflow.operators.python\nairflow.operators.python.PythonOperator(task_id='t')\n",
    ],
)
def test_a_forbidden_operator_is_found_under_any_import_name(source: str) -> None:
    configuration = ForbiddenOperatorsConfig(operators={"airflow.operators.python.PythonOperator": "use-taskflow"})

    findings, _ = evaluate(configuration, "operator-allow-list", source)

    assert [finding.location.start_line for finding in findings] == [2]


def _policy(policy_id: str, check: str, configuration: PolicyConfiguration) -> Policy:
    return Policy(
        id=policy_id,
        title="bounds",
        version="1.0.0",
        status=LifecycleStatus.ACTIVE,
        severity=Severity.HIGH,
        ownership=Ownership(owner="platform"),
        source=PolicySource(document=Path("standards.md"), section="checks", content_hash="d" * 64),
        invariant="test invariant",
        enforcement=EnforcementConfig(type=EnforcementType.DETERMINISTIC, deterministic_checks=[check]),
        configuration=configuration,
    )


def test_a_policy_naming_an_unknown_check_is_skipped_and_the_others_run() -> None:
    tags = RequiredTagsConfig(required_keys=["domain"])
    policies = [_policy("AIR-TST-001", "tags", tags), _policy("AIR-TST-002", "not-a-check", tags)]

    findings, evaluated, skipped = evaluate_deterministic(policies, [source_model("DAG(dag_id='a')\n")])

    assert (evaluated, skipped) == (["AIR-TST-001"], ["AIR-TST-002"])
    assert [finding.policy_id for finding in findings] == ["AIR-TST-001"]


def test_a_policy_configured_for_another_check_stops_the_evaluation() -> None:
    policy = _policy("AIR-TST-001", "effective-owner", RequiredTagsConfig(required_keys=["domain"]))

    with pytest.raises(EvaluationPhaseError, match="AIR-TST-001"):
        evaluate_deterministic([policy], [source_model("DAG(dag_id='a')\n")])
