"""The forms in which a scan row can hold its report, checked on both databases."""

from sqlalchemy import insert
from sqlalchemy.orm import Session

from conformdag.platform.persistence.models import RepositoryRow, ScanRow
from conformdag.platform.services.scans import scan_history, scan_status


def check_every_stored_report(session: Session) -> None:
    """Store one scan per form and compare what the history and the status say about it."""
    session.add(RepositoryRow(id="repo", name="repo", path="/repo"))
    session.flush()
    # Without a value the column is SQL NULL. An explicit None, as retention writes it, is the JSON value null.
    session.execute(insert(ScanRow).values(id="never", repository_id="repo", status="queued"))
    reports: dict[str, dict[str, object] | None] = {
        "pruned": None,
        "no-gate": {"findings": []},
        "null-gate": {"gate_result": None},
        "passed": {"gate_result": {"passed": True}},
        "failed": {"gate_result": {"passed": False}},
    }
    for scan_id, report in reports.items():
        session.add(ScanRow(id=scan_id, repository_id="repo", status="succeeded", report_json=report))
    session.commit()

    history = {item.scan_id: item for item in scan_history(session, "repo", limit=10, offset=0).items}

    assert {scan_id: (item.artifact_available, item.gate_passed) for scan_id, item in history.items()} == {
        "never": (False, None),
        "pruned": (False, None),
        "no-gate": (True, None),
        "null-gate": (True, None),
        "passed": (True, True),
        "failed": (True, False),
    }
    for scan_id, item in history.items():
        assert scan_status(session, scan_id).gate_passed is item.gate_passed
