"""Repository baseline eligibility and assignment."""

from dataclasses import dataclass

from sqlalchemy.orm import Session

from conformdag.platform.persistence.baselines import eligible_baseline
from conformdag.platform.persistence.models import ScanRow
from conformdag.platform.services import ConflictError, NotFoundError
from conformdag.platform.services.repositories import require_repository


@dataclass(frozen=True)
class BaselineAssignment:
    """Detached result of assigning one repository baseline."""

    repository_id: str
    baseline_scan_id: str


def set_baseline(session: Session, repository_id: str, scan_id: str) -> BaselineAssignment:
    """Assign an eligible same-repository scan without committing."""
    repository = require_repository(session, repository_id)
    scan = session.get(ScanRow, scan_id)
    if scan is None or scan.repository_id != repository_id:
        raise NotFoundError("scan not found for this repository")
    if eligible_baseline(session, repository_id, scan_id) is None:
        raise ConflictError("scan is not eligible as a baseline: it must be a succeeded, complete scan")
    repository.baseline_scan_id = scan_id
    return BaselineAssignment(repository_id=repository_id, baseline_scan_id=scan_id)
