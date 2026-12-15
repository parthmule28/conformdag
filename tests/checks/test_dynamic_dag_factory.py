"""Dynamic DAG factory check configuration tests."""

from pathlib import Path
from typing import cast

from conformdag.evaluator import CHECK_EVALUATORS
from conformdag.models import (
    AirflowProfile,
    EnforcementConfig,
    EnforcementType,
    Ownership,
    PolicySource,
    Severity,
)


def test_dynamic_dag_evaluator_allow_config() -> None:
    from conformdag.analysis import SourceFile, analyze_source
    from conformdag.evaluator import EvaluationContext
    from conformdag.models import (
        DynamicDagFactoryConfig,
        LifecycleStatus,
        Policy,
        PolicyConfiguration,
    )

    source = "from airflow.sdk import DAG\nfor i in range(3):\n    DAG(dag_id=f'dag_{i}')\n"
    source_file = SourceFile(
        path=Path("dags/dyn.py"),
        relative_path="dags/dyn.py",
        content=source,
        content_hash="0" * 64,
    )
    model, issue = analyze_source(source_file)
    assert issue is None and model is not None

    config = DynamicDagFactoryConfig(allow=True)
    policy = Policy(
        id="AIR-TST-DYN",
        title="t",
        version="1",
        status=LifecycleStatus.ACTIVE,
        severity=Severity.HIGH,
        airflow_profiles=[AirflowProfile.AIRFLOW_3_3_0],
        ownership=Ownership(owner="p"),
        source=PolicySource(document=Path("s.md"), section="s", content_hash="a" * 64),
        invariant="i",
        enforcement=EnforcementConfig(type=EnforcementType.DETERMINISTIC, deterministic_checks=["dynamic-dag-factory"]),
        configuration=cast(PolicyConfiguration, config),
    )
    context = EvaluationContext(policy, [model])
    findings = CHECK_EVALUATORS["dynamic-dag-factory"].evaluate(context)
    assert findings == []
