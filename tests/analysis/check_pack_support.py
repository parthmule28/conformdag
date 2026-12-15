"""Shared helpers for the check pack tests."""

from pathlib import Path

from conformdag.analysis import SourceFile, SourceModel, analyze_source
from conformdag.evaluator import CHECK_EVALUATORS, EvaluationContext
from conformdag.models import (
    AirflowProfile,
    EnforcementConfig,
    EnforcementType,
    LifecycleStatus,
    Ownership,
    Policy,
    PolicyConfiguration,
    PolicySource,
    Severity,
)

TASKFLOW_DAG = '''\
"""Modern TaskFlow DAG."""

from datetime import datetime

from airflow.sdk import DAG, Variable
from airflow.sdk import task

API_TOKEN = Variable.get("api_token")

with DAG(
    dag_id="modern",
    start_date=datetime(2023, 1, 1),
    catchup=True,
) as dag:

    @task(retries=99)
    def extract():
        return API_TOKEN

    @task
    def load(x):
        return x

    extract() >> load
'''


def source_model(source: str) -> SourceModel:
    source_file = SourceFile(
        path=Path("dags/x.py"),
        relative_path="dags/x.py",
        content=source,
        content_hash="c" * 64,
    )
    model, issue = analyze_source(source_file)
    assert model is not None, "source must parse"
    assert issue is None
    return model


_source_model = source_model


def evaluate(config: PolicyConfiguration, check: str, source: str):
    policy = Policy(
        id="AIR-TST-001",
        title="test",
        version="1.0.0",
        status=LifecycleStatus.ACTIVE,
        severity=Severity.HIGH,
        airflow_profiles=[AirflowProfile.AIRFLOW_3_3_0],
        ownership=Ownership(owner="platform"),
        source=PolicySource(
            document=Path("standards/dags.md"),
            section="Standards",
            content_hash="d" * 64,
        ),
        invariant="test invariant",
        enforcement=EnforcementConfig(type=EnforcementType.DETERMINISTIC, deterministic_checks=[check]),
        configuration=config,
    )
    model = _source_model(source)
    context = EvaluationContext(policy, [model])
    findings = CHECK_EVALUATORS[check].evaluate(context)
    return findings, model
