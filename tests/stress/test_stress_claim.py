"""Ten workers drain a queue larger than ten: every scan is claimed exactly once per attempt.

The workers run the real ``run_worker_once`` loop. Only the child process is replaced, so that a seeded set of
scans can fail retryably (requeued and claimed again) or take their worker down (reclaimed once stale).
"""

from __future__ import annotations

import threading
from collections import Counter
from datetime import UTC, datetime, timedelta
from functools import partial

import pytest
from sqlalchemy import update
from sqlalchemy.orm import Session, sessionmaker
from stress_support import (
    BARRIER_TIMEOUT_SECONDS,
    Actor,
    Iteration,
    Stress,
    WorkerDied,
    assert_invariants,
    run_actors,
)

from conformdag.platform import worker as worker_module
from conformdag.platform.domain import ScanStatus
from conformdag.platform.persistence.models import RepositoryRow, ScanRow
from conformdag.platform.persistence.scans import claim_queued_scan, transition_running_scan
from conformdag.platform.worker import RunnerOutcome, WorkerSettings, run_worker_once

pytestmark = pytest.mark.stress

WORKERS = 10
# Claims made during the test are never stale under this window; the test ages claims explicitly instead.
_SETTINGS = WorkerSettings(idle_seconds=3600, max_attempts=3, retention_keep=1000)


def test_ten_workers_claim_every_scan_exactly_once_per_attempt(stress: Stress, monkeypatch: pytest.MonkeyPatch) -> None:
    for seed in stress.seeds:
        with stress.iteration(seed) as run:
            _drain_queue_then_reclaim(run, monkeypatch)


def _drain_queue_then_reclaim(run: Iteration, monkeypatch: pytest.MonkeyPatch) -> None:
    rng = run.rng
    queued = [f"scan-{number:02d}" for number in range(rng.randint(24, 40))]
    late = [f"late-{number}" for number in range(rng.randint(3, 6))]
    dies = set(rng.sample(queued, rng.randint(WORKERS + 1, 16)))  # enough to keep all ten busy reclaiming
    retries = set(rng.sample(sorted(set(queued) - dies), rng.randint(3, 6)))
    ages = dict(zip([*queued, *late], rng.sample(range(1000), len(queued) + len(late)), strict=True))
    created = datetime.now(UTC) - timedelta(hours=1)

    def new_scan(scan_id: str) -> ScanRow:
        return ScanRow(id=scan_id, repository_id="repo", created_at=created + timedelta(seconds=ages[scan_id]))

    with run.seeding() as session:
        session.add(RepositoryRow(id="repo", name="repo", path="unused"))
        session.flush()
        session.add_all(new_scan(scan_id) for scan_id in queued)

    claims: list[tuple[str, int]] = []

    def execute(
        factory: sessionmaker[Session], _dsn: str, scan_id: str, _settings: WorkerSettings, attempt: int
    ) -> RunnerOutcome:
        claims.append((scan_id, attempt))
        run.events.record("claimed", scan=scan_id, attempt=attempt)
        if attempt == 1 and scan_id in dies:
            raise WorkerDied(scan_id)
        if attempt == 1 and scan_id in retries:
            return RunnerOutcome(error="transient", retryable=True)
        with factory() as session:
            transition_running_scan(session, scan_id, ScanStatus.SUCCEEDED, expected_attempt=attempt)
        return RunnerOutcome()

    monkeypatch.setattr(worker_module, "execute_claimed_scan", execute)

    locked_in_first_round = _drain(run, monkeypatch)
    with run.seeding() as session:
        session.execute(
            update(ScanRow)
            .where(ScanRow.status == ScanStatus.RUNNING.value)
            .values(claimed_at=ScanRow.claimed_at - timedelta(days=1))
        )
        session.add_all(new_scan(scan_id) for scan_id in late)  # reclaiming and fresh claiming at once
    locked_in_reclaim_round = _drain(run, monkeypatch)

    twice = dies | retries
    expected = Counter([(scan_id, 1) for scan_id in [*queued, *late]] + [(scan_id, 2) for scan_id in twice])
    assert Counter(claims) == expected, (
        f"claimed more than once: {sorted((Counter(claims) - expected).elements())}; "
        f"never claimed: {sorted((expected - Counter(claims)).elements())}"
    )
    final = {scan_id: (scan.status, scan.attempts) for scan_id, scan in run.scans().items()}
    assert final == {scan_id: ("succeeded", 2 if scan_id in twice else 1) for scan_id in [*queued, *late]}
    assert_invariants(run)
    # Overlap evidence: with all ten claim transactions open, ten different rows were locked.
    assert (locked_in_first_round, locked_in_reclaim_round) == ([WORKERS], [WORKERS])


def _drain(run: Iteration, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Run ten workers until they find nothing; report the rows locked while all ten held their first claim."""
    locked: list[int] = []
    barrier = threading.Barrier(
        WORKERS, action=lambda: locked.append(run.locked_scans()), timeout=BARRIER_TIMEOUT_SECONDS
    )
    worker_state = threading.local()

    def claim_in_step(session: Session, stale_cutoff: datetime, max_attempts: int) -> ScanRow | None:
        claimed = claim_queued_scan(session, stale_cutoff, max_attempts)
        if not getattr(worker_state, "claimed_before", False):
            worker_state.claimed_before = True
            barrier.wait()  # all ten claim transactions are open at this point
        return claimed

    monkeypatch.setattr(worker_module, "claim_queued_scan", claim_in_step)

    def work(actor: Actor) -> None:
        while True:
            try:
                if run_worker_once(actor.factory, "unused", _SETTINGS) is None:
                    return
            except WorkerDied:
                continue  # the next pass is a restarted worker

    actors = [run.actor(f"worker-{number}") for number in range(WORKERS)]
    run_actors({actor.name: partial(work, actor) for actor in actors}, on_failure=barrier.abort)
    return locked
