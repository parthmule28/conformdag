"""Cancellation racing completion: exactly one terminal state wins and a late result never overwrites it.

Completion is the real runner (scan, ingest, fenced transition) and cancellation is the service the API calls.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import pytest
from stress_support import (
    BARRIER_TIMEOUT_SECONDS,
    Actor,
    InProcessRunner,
    Iteration,
    Stress,
    assert_invariants,
    make_repository,
    overlap,
    run_actors,
)

from conformdag.platform.domain import ScanStatus
from conformdag.platform.persistence.models import RepositoryRow, ScanRow
from conformdag.platform.persistence.scans import heartbeat_running_scan, transition_running_scan
from conformdag.platform.services import ConflictError
from conformdag.platform.services.scans import cancel_scan

pytestmark = pytest.mark.stress

# The runner records a completed scan as succeeded, and an incomplete one as failed.
_RESULTS = {"succeeds": "succeeded", "fails": "failed"}
# Who commits first, where the race is forced, and how often the free race runs per iteration.
_ORDERS = ("completion-first", "cancel-first", "cancel-before-persist", "free", "free")


def test_cancellation_racing_completion_leaves_one_winner_that_nothing_overwrites(
    stress: Stress, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repositories = {
        "succeeds": make_repository(tmp_path / "succeeds", dags=2),
        "fails": make_repository(tmp_path / "fails", dags=1, broken=True),
    }
    runner = InProcessRunner(monkeypatch)
    for seed in stress.seeds:
        with stress.iteration(seed) as run:
            with run.seeding() as session:
                session.add_all(
                    RepositoryRow(id=kind, name=kind, path=str(root), policy_pack=str(root / "pack.yaml"))
                    for kind, root in repositories.items()
                )
            completer, canceller = run.actor("completer"), run.actor("canceller")
            pairs = [(kind, order) for kind in _RESULTS for order in _ORDERS]
            run.rng.shuffle(pairs)
            for number, (kind, order) in enumerate(pairs):
                _race_one_pair(run, runner, completer, canceller, f"pair-{number:02d}-{kind}-{order}", kind, order)
            assert_invariants(run)


def _cancel(canceller: Actor, scan_id: str) -> bool:
    with canceller.factory() as session:
        try:
            cancel_scan(session, scan_id)
        except ConflictError:
            return False
    return True


def _race_one_pair(
    run: Iteration,
    runner: InProcessRunner,
    completer: Actor,
    canceller: Actor,
    scan_id: str,
    kind: str,
    order: str,
) -> None:
    with run.seeding() as session:
        session.add(ScanRow(id=scan_id, repository_id=kind, status="running", attempts=1, claimed_at=datetime.now(UTC)))
    complete = partial(runner.run, completer, scan_id, 1)
    cancel = partial(_cancel, canceller, scan_id)
    run.events.record("race", scan=scan_id)

    if order == "completion-first":

        def complete_and_hold(pause: Callable[[int], None]) -> int:
            completer.pause_next_commit(pause)
            return complete()

        outcome = overlap(run, (completer.name, complete_and_hold), (canceller.name, cancel))
        cancelled = outcome.second
        assert outcome.blocked, "the cancellation did not wait for the completion's uncommitted write"
        assert not cancelled, "a cancellation that lost the race was applied"
    elif order == "cancel-first":

        def cancel_and_hold(pause: Callable[[int], None]) -> bool:
            canceller.pause_next_commit(pause)
            return cancel()

        outcome = overlap(run, (canceller.name, cancel_and_hold), (completer.name, complete))
        cancelled = outcome.first
        assert outcome.blocked, "the runner did not wait for the cancellation's uncommitted write"
        assert cancelled
    else:
        cancelled = _race_at_persist(runner, completer, canceller, scan_id, forced=order != "free")
        assert cancelled or order == "free"

    _assert_single_winner(run, scan_id, kind, cancelled)
    _assert_late_results_change_nothing(run, runner, completer, canceller, scan_id)


def _race_at_persist(
    runner: InProcessRunner, completer: Actor, canceller: Actor, scan_id: str, *, forced: bool
) -> bool:
    """Cancel when the runner has scanned and is about to persist. Forced: the cancel commits first."""
    if forced:
        cancelled: list[bool] = []
        runner.stop_after_scan(completer, lambda: cancelled.append(_cancel(canceller, scan_id)))
        run_actors({completer.name: partial(runner.run, completer, scan_id, 1)})
        return cancelled == [True]
    start = threading.Barrier(2, timeout=BARRIER_TIMEOUT_SECONDS)

    def wait_for_the_canceller() -> None:
        start.wait()

    runner.stop_after_scan(completer, wait_for_the_canceller)

    def cancel_on_release() -> bool:
        start.wait()
        return _cancel(canceller, scan_id)

    results = run_actors(
        {completer.name: partial(runner.run, completer, scan_id, 1), canceller.name: cancel_on_release},
        on_failure=start.abort,
    )
    return results[canceller.name] is True


def _assert_single_winner(run: Iteration, scan_id: str, kind: str, cancelled: bool) -> None:
    scan = run.scans()[scan_id]
    findings = [row for row in run.findings() if row[1] == scan_id]
    # The runner writes its report and then the status as two updates of one transaction, so count status changes.
    changes = [
        (write.old_status, write.new_status)
        for write in run.history()
        if write.scan_id == scan_id and write.old_status != write.new_status
    ]
    run.events.record("resolved", scan=scan_id, status=scan.status, cancel_applied=cancelled)

    expected = ScanStatus.CANCELLED.value if cancelled else _RESULTS[kind]
    assert (scan.status, changes) == (expected, [("running", expected)]), (
        f"{scan_id} did not end exactly once as {expected}"
    )
    if cancelled:
        assert (scan.report_json, scan.result_fingerprint, scan.complete, findings) == (None, None, None, [])
    else:
        assert scan.report_json is not None and scan.result_fingerprint is not None
        assert scan.complete is (kind == "succeeds")
        assert findings, "the winning completion lost its findings"


def _assert_late_results_change_nothing(
    run: Iteration,
    runner: InProcessRunner,
    completer: Actor,
    canceller: Actor,
    scan_id: str,
) -> None:
    """Replay every write the same attempt could still try after the scan is over."""

    def snapshot() -> tuple[object, ...]:
        scan = run.scans()[scan_id]
        columns = (scan.status, scan.error, scan.finished_at, scan.result_fingerprint, scan.report_json)
        return (columns, run.findings(), len(run.history()))

    before = snapshot()
    applied: list[object] = [_cancel(canceller, scan_id)]
    with completer.factory() as session:
        applied.append(heartbeat_running_scan(session, scan_id, 1))
    for target in (ScanStatus.SUCCEEDED, ScanStatus.FAILED, ScanStatus.QUEUED):
        with completer.factory() as session:
            requeue = target is ScanStatus.QUEUED
            applied.append(
                transition_running_scan(session, scan_id, target, "late", requeue=requeue, expected_attempt=1)
            )
    assert applied == [False] * 5, f"a late write to {scan_id} was applied"
    assert runner.run(completer, scan_id, 1) == 2, "the runner accepted a finished scan"
    assert snapshot() == before
