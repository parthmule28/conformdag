"""Source analysis tests for loops, date literals, and secret patterns."""

from pathlib import Path


def test_sensitive_logging_evaluator_detects_api_key_pattern() -> None:
    from conformdag.analysis import SourceFile, analyze_source

    source = SourceFile(
        path=Path("dags/s.py"),
        relative_path="dags/s.py",
        content='API_KEY = "abc123"\n',
        content_hash="0" * 64,
    )
    model, issue = analyze_source(source)
    assert issue is None
    assert model is not None
    assert len(model.secret_assignments) == 1
    assert model.secret_assignments[0].name == "API_KEY"


def test_dynamic_dag_loop_detection() -> None:
    from conformdag.analysis import SourceFile, analyze_source

    source = SourceFile(
        path=Path("dags/d.py"),
        relative_path="dags/d.py",
        content=("from airflow.sdk import DAG\nfor i in range(5):\n    DAG(dag_id=f'dag_{i}')\n"),
        content_hash="0" * 64,
    )
    model, issue = analyze_source(source)
    assert issue is None
    assert model is not None
    assert len(model.dynamic_dag_lines) == 1
    assert model.dynamic_dag_lines[0] == 2
    assert model.dynamic_dag_loops[0].header == "for i in range(5)"


def test_iso_date_string_start_date_parsing() -> None:
    from conformdag.analysis import datetime_parts

    parts, tz = datetime_parts(__import__("ast").parse('x = "2024-06-15"').body[0].value)
    assert parts == (2024, 6, 15) and tz is False
    _ = parts, tz


def test_secret_like_matches_various_patterns() -> None:
    from conformdag.analysis import secret_like

    assert secret_like("MY_PASSWORD")
    assert secret_like("api_key_value")
    assert secret_like("AUTH_TOKEN")
    assert secret_like("db_credential")
    assert not secret_like("username")
    assert not secret_like("greeting")
