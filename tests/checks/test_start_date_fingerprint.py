"""However a start_date is read, its finding keeps the fingerprint it had."""

from collections.abc import Callable
from pathlib import Path

import pytest

from conformdag.models import Finding
from conformdag.scan import scan_repository


def _start_date_finding(root: Path, build_repository: Callable[[Path], Path], source: str) -> Finding:
    build_repository(root)
    (root / "dags" / "violations.py").write_text(source, encoding="utf-8")
    [found] = [item for item in scan_repository(root).findings if item.policy_id == "AIR-DET-007"]
    return found


# As cdc63e7 computed them for the same source.
MISSING = "a639358e1b9d04fd0f16afc5f6ed8b0447564c01e120f24f9f388d250dd3b2af"
DATED = "7474f987d874c45e47010bcd56d2ad9b0973c7ab27d668dd49742416f42c013e"


@pytest.mark.parametrize(
    ("source", "fingerprint"),
    [
        ('START = datetime(2020, 1, 1)\ndag = DAG("a", start_date=START)\n', MISSING),
        ('dag = DAG("a", default_args={"start_date": datetime(2020, 1, 1)})\n', MISSING),
        ('dag = DAG("a", start_date=datetime(2020, 1, 1))\n', DATED),
        ('dag = DAG("a", start_date=helper(2020, 1, 1))\n', DATED),
        ('dag = DAG("a")\n', MISSING),
    ],
)
def test_a_start_date_finding_keeps_its_fingerprint(
    tmp_path: Path, build_repository: Callable[[Path], Path], source: str, fingerprint: str
) -> None:
    found = _start_date_finding(tmp_path, build_repository, "from datetime import datetime\n" + source)

    assert (found.status, found.fingerprint) == ("FAIL", fingerprint)
