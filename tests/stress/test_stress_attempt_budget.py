"""Attempt budget under competing reclaimers: the scan fails once, after exactly the configured attempts.

Every worker that claims the scan dies, and the claim is aged so that all workers find it stale together. Their
claim transactions are held open at a barrier while the locked rows are counted.
"""

from __future__ import annotations

import threading
from contextlib import suppress
from datetime import datetime, timedelta
from functools import partial

import pytest
from sqlalchemy import update
from sqlalchemy.orm import Session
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
from conformdag.platform.persistence.models import RepositoryRow, ScanRow
from conformdag.platform.persistence.scans import claim_queued_scan
from conformdag.platform.worker import RunnerOutcome, WorkerSettings, run_worker_once

pytestmark = pytest.mark.stress

_BUDGETS = (1, 2, 3, 4)


def test_competing_reclaimers_exhaust_the_attempt_budget_exactly_once(
    stress: Stress, monkeypatch: pytest.MonkeyPatch
) -> None:
    for seed in stress.seeds:
        with stress.iteration(seed) as run:
            with run.seeding() as session:
                session.add(RepositoryRow(id="repo", name="repo", path="unused"))
            workers = [run.actor(f"reclaimer-{number}") for number in range(run.rng.randint(4, 8))]
            budgets = list(_BUDGETS)
            run.rng.shuffle(budgets)
            for budget in budgets:
                _exhaust(run, monkeypatch, workers, f"budget-{budget}", budget)
            assert_invariants(run)


def _exhaust(run: Iteration, monkeypatch: pytest.MonkeyPatch, workers: list[Actor], scan_id: str, budget: int) -> None:
    with run.seeding() as session:
        session.add(ScanRow(id=scan_id, repository_id="repo"))
    settings = WorkerSettings(idle_seconds=3600, max_attempts=budget)
    claims: list[tuple[str, int]] = []
    locked: list[int] = []
    barrier = threading.Barrier(
        len(workers), action=lambda: locked.append(run.locked_scans()), timeout=BARRIER_TIMEOUT_SECONDS
    )

    def claim_and_hold(session: Session, stale_cutoff: datetime, max_attempts: int) -> ScanRow | None:
        claimed = claim_queued_scan(session, stale_cutoff, max_attempts)
        barrier.wait()  # every worker's claim transaction is open here
        return claimed

    def die(_factory: object, _dsn: str, claimed_id: str, _settings: WorkerSettings, attempt: int) -> RunnerOutcome:
        claims.append((claimed_id, attempt))
        raise WorkerDied(claimed_id)

    monkeypatch.setattr(worker_module, "claim_queued_scan", claim_and_hold)
    monkeypatch.setattr(worker_module, "execute_claimed_scan", die)

    def claim_once(actor: Actor) -> None:
        with suppress(WorkerDied):
            assert run_worker_once(actor.factory, "unused", settings) is None

    last_claimed_at: datetime | None = None
    # One round per attempt, one that finds the budget spent, and one that must find nothing.
    for round_number in range(1, budget + 3):
        with run.seeding() as session:
            session.execute(
                update(ScanRow)
                .where(ScanRow.id == scan_id, ScanRow.status == "running")
                .values(claimed_at=ScanRow.claimed_at - timedelta(days=1))
            )
        if round_number == budget + 1:
            last_claimed_at = run.scans()[scan_id].claimed_at
        run.events.record("round", budget=budget, number=round_number)
        run_actors({actor.name: partial(claim_once, actor) for actor in workers}, on_failure=barrier.abort)

    assert claims == [(scan_id, attempt) for attempt in range(1, budget + 1)]
    scan = run.scans()[scan_id]
    assert (scan.status, scan.attempts, scan.error) == (
        "failed",
        budget,
        "abandoned by a previous worker; attempt budget exhausted",
    )
    assert scan.claimed_at == last_claimed_at and scan.finished_at is not None
    failures = [write for write in run.history() if write.scan_id == scan_id and write.new_status == "failed"]
    assert len(failures) == 1, f"{scan_id} was failed {len(failures)} times"
    assert locked == [1] * (budget + 1) + [0], "the workers did not all compete for the same locked scan"
