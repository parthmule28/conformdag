"""Stale reclaim racing a heartbeat at the edge of the idle window: the old attempt never acts after a reclaim.

A claim is stale when ``claimed_at`` is strictly older than the cutoff, so the rows here carry explicit claim
times and the cutoffs sit on them and one microsecond either side.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

import pytest
from sqlalchemy import update
from stress_support import (
    BARRIER_TIMEOUT_SECONDS,
    Actor,
    InProcessRunner,
    Iteration,
    Stress,
    assert_invariants,
    backend_pid,
    make_repository,
    overlap,
    run_actors,
)

from conformdag.application import ExecutionOutcome
from conformdag.platform import worker as worker_module
from conformdag.platform.domain import ScanStatus
from conformdag.platform.persistence.models import RepositoryRow, ScanRow
from conformdag.platform.persistence.scans import claim_queued_scan, heartbeat_running_scan, transition_running_scan
from conformdag.platform.worker import RunnerOutcome, WorkerSettings, run_worker_once

pytestmark = pytest.mark.stress

_SETTINGS = WorkerSettings(idle_seconds=3600, max_attempts=5, retention_keep=1000)
_MICROSECOND = timedelta(microseconds=1)
_LONG_AGO = datetime(2000, 1, 1, tzinfo=UTC)
# The cutoff relative to the claim time, and who goes first.
_CASES = (
    (_MICROSECOND, "heartbeat-holds"),
    (_MICROSECOND, "reclaim-holds"),
    (_MICROSECOND, "free"),
    (_MICROSECOND, "free"),
    (_MICROSECOND, "free"),
    (timedelta(), "reclaim-holds"),
    (timedelta(), "free"),
    (-_MICROSECOND, "free"),
)
# What a worker that lost its claim tries next: requeue, fail, or fail a runner that exited cleanly.
_LATE_OUTCOMES = (RunnerOutcome(error="transient", retryable=True), RunnerOutcome(error="broken"), RunnerOutcome())
# How a runner that lost its claim ends, one for each transition it can still try on the scan: succeeded, failed as
# incomplete, and failed on an error. Its transition for a missing repository cannot reach a scan that still exists,
# because deleting a repository deletes its scans.
_STALE_RUNNER_ENDINGS = ("complete", "incomplete", "error")


def test_the_old_attempt_cannot_refresh_or_finish_after_a_reclaim(
    stress: Stress, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = make_repository(tmp_path / "repository")
    runner = InProcessRunner(monkeypatch)
    for seed in stress.seeds:
        with stress.iteration(seed) as run:
            with run.seeding() as session:
                session.add(RepositoryRow(id="repo", name="repo", path=str(root), policy_pack=str(root / "pack.yaml")))
            owner = run.actor("owner")
            reclaimers = [run.actor(f"reclaimer-{number}") for number in range(3)]
            cases = list(_CASES)
            run.rng.shuffle(cases)
            for number, (offset, order) in enumerate(cases):
                _race(run, owner, reclaimers, f"race-{number}-{order}", offset, order)
            for ending in _STALE_RUNNER_ENDINGS:
                _runner_paused_across_a_reclaim(run, runner, owner, reclaimers[0], root, ending)
            for number, late in enumerate(_LATE_OUTCOMES):
                _worker_finishing_after_a_reclaim(run, monkeypatch, owner, reclaimers[0], f"late-{number}", late)
            assert_invariants(run)


def _add_running(run: Iteration, scan_id: str, claimed_at: datetime) -> None:
    with run.seeding() as session:
        session.add(ScanRow(id=scan_id, repository_id="repo", status="running", attempts=1, claimed_at=claimed_at))


def _beat(actor: Actor, scan_id: str, attempt: int) -> bool:
    with actor.factory() as session:
        return heartbeat_running_scan(session, scan_id, attempt)


def _reclaim(actor: Actor, cutoff: datetime, hold: Callable[[int], None] | None = None) -> tuple[str, int] | None:
    """Claim the way the worker does, and return what was claimed."""
    with actor.factory() as session:
        claimed = claim_queued_scan(session, cutoff, _SETTINGS.max_attempts)
        result = None if claimed is None else (claimed.id, claimed.attempts)
        if hold is not None:
            hold(backend_pid(session))  # the claim transaction is still open
        session.commit()
    return result


def _race(
    run: Iteration,
    owner: Actor,
    reclaimers: list[Actor],
    scan_id: str,
    offset: timedelta,
    order: str,
) -> None:
    claimed_at = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(microseconds=run.rng.randrange(10**12))
    cutoff = claimed_at + offset
    stale = offset > timedelta()
    _add_running(run, scan_id, claimed_at)
    beat = partial(_beat, owner, scan_id, 1)
    run.events.record("race", scan=scan_id, claimed_at=claimed_at.isoformat(), cutoff=cutoff.isoformat())

    if order == "heartbeat-holds":

        def beat_and_hold(pause: Callable[[int], None]) -> bool:
            owner.pause_next_commit(pause)
            return beat()

        first = reclaimers[0]
        beaten = overlap(run, (owner.name, beat_and_hold), (first.name, partial(_reclaim, first, cutoff)))
        refreshed, claims = [beaten.first], [beaten.second]
        assert not beaten.blocked, "the reclaimer queued behind a heartbeat instead of skipping the locked scan"
        assert beaten.first, "the heartbeat lost to a reclaimer that started after it"
    elif order == "reclaim-holds":
        first = reclaimers[0]
        taken = overlap(run, (first.name, partial(_reclaim, first, cutoff)), (owner.name, beat))
        refreshed, claims = [taken.second], [taken.first]
        assert taken.blocked is stale, "the heartbeat must wait for a reclaim, and only for one"
    else:
        refreshed, claims = _free_race(beat, reclaimers, cutoff)

    winners = [claim for claim in claims if claim is not None]
    run.events.record("resolved", scan=scan_id, refreshed=refreshed[0], reclaims=winners)
    if stale:
        assert winners == ([] if refreshed[0] else [(scan_id, 2)]), (
            f"{scan_id}: exactly one of heartbeat and reclaim must win, got refreshed={refreshed[0]} and {winners}"
        )
    else:
        assert refreshed[0] and not winners, f"{scan_id}: a claim that is not older than the cutoff was reclaimed"

    scan = run.scans()[scan_id]
    assert (scan.status, scan.attempts) == ("running", 2 if winners else 1)
    assert scan.claimed_at is not None and scan.claimed_at > cutoff, "whoever won must move the claim forward"
    if winners:
        _assert_old_attempt_is_fenced(run, owner, scan_id)
    else:
        assert _reclaim(reclaimers[0], cutoff) is None, "a refreshed claim was still reclaimable"


def _free_race(
    beat: Callable[[], bool], reclaimers: list[Actor], cutoff: datetime
) -> tuple[list[bool], list[tuple[str, int] | None]]:
    start = threading.Barrier(1 + len(reclaimers), timeout=BARRIER_TIMEOUT_SECONDS)
    refreshed: list[bool] = []
    claims: list[tuple[str, int] | None] = []

    def heartbeat_on_release() -> None:
        start.wait()
        refreshed.append(beat())

    def reclaim_on_release(actor: Actor) -> None:
        start.wait()
        claims.append(_reclaim(actor, cutoff))

    actors = {actor.name: partial(reclaim_on_release, actor) for actor in reclaimers}
    run_actors({"owner": heartbeat_on_release, **actors}, on_failure=start.abort)
    return refreshed, claims


def _assert_old_attempt_is_fenced(run: Iteration, owner: Actor, scan_id: str) -> None:
    def snapshot() -> tuple[object, ...]:
        scan = run.scans()[scan_id]
        columns = (scan.status, scan.attempts, scan.claimed_at, scan.finished_at, scan.error, scan.report_json)
        return (columns, run.findings(), len(run.history()))

    before = snapshot()
    applied = [_beat(owner, scan_id, 1)]
    for target in (ScanStatus.SUCCEEDED, ScanStatus.FAILED, ScanStatus.QUEUED):
        with owner.factory() as session:
            requeue = target is ScanStatus.QUEUED
            applied.append(
                transition_running_scan(session, scan_id, target, "late", requeue=requeue, expected_attempt=1)
            )
    assert applied == [False] * 4, f"the old attempt of {scan_id} acted after the reclaim: {applied}"
    assert snapshot() == before
    assert _beat(owner, scan_id, 2), "the new attempt cannot refresh its own claim"


def _runner_paused_across_a_reclaim(
    run: Iteration, runner: InProcessRunner, owner: Actor, reclaimer: Actor, root: Path, ending: str
) -> None:
    """A real runner that has scanned but not persisted when its claim is taken over."""
    scan_id = f"paused-{ending}"
    unparsable = root / "dags" / "unparsable.py"
    if ending == "incomplete":
        unparsable.write_text("def broken(:\n", encoding="utf-8")
    _add_running(run, scan_id, _LONG_AGO)
    row = partial(run.query, "SELECT * FROM scans WHERE id = :id", id=scan_id)
    reclaimed: list[dict[str, object]] = []
    earlier = run.findings()

    def lose_the_claim() -> None:
        assert _reclaim(reclaimer, _LONG_AGO + _MICROSECOND) == (scan_id, 2)
        reclaimed.extend(row())
        unparsable.unlink(missing_ok=True)  # the new attempt scans a repository that parses
        if ending == "error":
            raise OSError("the scan failed after its claim was lost")

    def run_attempt(actor: Actor, attempt: int) -> int:
        return run_actors({actor.name: partial(runner.run, actor, scan_id, attempt)})[actor.name]

    runner.stop_after_scan(owner, lose_the_claim)
    code = run_attempt(owner, 1)
    assert (runner.outcomes[owner.name] is ExecutionOutcome.INCOMPLETE) is (ending == "incomplete"), (
        f"the old scan was not the one the {ending} case needs"
    )
    assert row() == reclaimed, f"the old runner's {ending} ending changed the reclaimed scan"
    assert run.findings() == earlier, f"the old runner's {ending} ending changed the findings"
    assert code == 0

    assert run_attempt(reclaimer, 2) == 0
    scan = run.scans()[scan_id]
    assert (scan.status, scan.error, scan.complete) == ("succeeded", None, True)
    written = run.findings()
    assert written[: len(earlier)] == earlier and [finding[1] for finding in written[len(earlier) :]] == [scan_id]
    assert run_attempt(owner, 1) == 2, "the old runner was accepted again"
    assert run.findings() == written


def _worker_finishing_after_a_reclaim(
    run: Iteration,
    monkeypatch: pytest.MonkeyPatch,
    owner: Actor,
    reclaimer: Actor,
    scan_id: str,
    late: RunnerOutcome,
) -> None:
    """The real worker loop, whose runner comes back after another worker has taken the scan."""
    with run.seeding() as session:
        session.add(ScanRow(id=scan_id, repository_id="repo"))

    def lose_the_claim(
        _factory: object, _dsn: str, claimed_id: str, _settings: WorkerSettings, attempt: int
    ) -> RunnerOutcome:
        assert (claimed_id, attempt) == (scan_id, 1)
        with run.seeding() as session:
            session.execute(update(ScanRow).where(ScanRow.id == scan_id).values(claimed_at=_LONG_AGO))
        assert _reclaim(reclaimer, _LONG_AGO + _MICROSECOND) == (scan_id, 2)
        return late

    monkeypatch.setattr(worker_module, "execute_claimed_scan", lose_the_claim)
    assert run_worker_once(owner.factory, "unused", _SETTINGS) == scan_id
    scan = run.scans()[scan_id]
    assert (scan.status, scan.attempts, scan.error, scan.finished_at) == ("running", 2, None, None), (
        f"the old worker applied {late} to the reclaimed scan"
    )
