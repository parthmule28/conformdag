"""Retention while scans complete: the newest reports stay, the baseline stays usable, no fingerprint is lost.

Retention prunes every report older than the newest ``keep``, a baseline's included. That is the platform
design (artifacts are bounded, findings are kept), so "protected" means here that the newest reports are never
pruned, and that the baseline keeps its identity, eligibility and fingerprints through its finding rows.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import cast

import pytest
from sqlalchemy.orm import Session, sessionmaker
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

from conformdag.baselines import Baseline
from conformdag.platform import runner as runner_module
from conformdag.platform import worker as worker_module
from conformdag.platform.persistence.baselines import eligible_baseline
from conformdag.platform.persistence.models import FindingRow, RepositoryRow, ScanRow
from conformdag.platform.services.baselines import set_baseline
from conformdag.platform.worker import RunnerOutcome, WorkerSettings, run_worker_once

pytestmark = pytest.mark.stress

# What the runner itself uses to turn the baseline scan into fingerprints.
_RUNNER_BASELINE = cast("Callable[[Session, str, str | None], Baseline | None]", runner_module.__dict__["_baseline"])


def test_retention_keeps_the_baseline_usable_while_workers_complete_scans(
    stress: Stress, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = make_repository(tmp_path / "repository", dags=2, gate=True)
    runner = InProcessRunner(monkeypatch)
    for seed in stress.seeds:
        with stress.iteration(seed) as run:
            _Retention(run, monkeypatch, runner, root).check()


def _created_times() -> Iterator[datetime]:
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    while True:
        moment += timedelta(minutes=1)
        yield moment


def _add_history(session: Session, scan_id: str, created_at: datetime) -> None:
    """An old finished scan with a report and two findings nothing else has."""
    session.add(
        ScanRow(
            id=scan_id,
            repository_id="repo",
            status="succeeded",
            complete=True,
            created_at=created_at,
            finished_at=created_at,
            report_json={"scan": scan_id},
        )
    )
    session.flush()
    session.add_all(
        FindingRow(
            scan_id=scan_id,
            repository_id="repo",
            policy_id="AIR-DET-001",
            policy_version="1.0.0",
            status="fail",
            severity="high",
            fingerprint=f"{scan_id}-finding-{number}",
        )
        for number in range(2)
    )


class _Retention:
    def __init__(self, run: Iteration, monkeypatch: pytest.MonkeyPatch, runner: InProcessRunner, root: Path) -> None:
        self.run = run
        self.runner = runner
        self.root = root
        self.keep = run.rng.randint(2, 4)
        self.settings = WorkerSettings(idle_seconds=3600, retention_keep=self.keep)
        self.created = _created_times()
        self.actors: dict[str, Actor] = {}
        self.gates: dict[str, bool | None] = {}
        self.after_runner: dict[str, Callable[[], None]] = {}
        monkeypatch.setattr(worker_module, "execute_claimed_scan", self._execute)

    def _execute(
        self, _factory: sessionmaker[Session], _dsn: str, scan_id: str, _settings: WorkerSettings, attempt: int
    ) -> RunnerOutcome:
        """Stand in for the child process: the real runner, on the calling worker's connections."""
        worker = threading.current_thread().name
        assert self.runner.run(self.actors[worker], scan_id, attempt) == 0
        self.gates[scan_id] = self.runner.gate_passed[worker]
        self.after_runner.pop(worker, lambda: None)()
        return RunnerOutcome()

    def _actor(self, name: str) -> Actor:
        self.actors[name] = self.run.actor(name)
        return self.actors[name]

    def _work(self, actor: Actor) -> str | None:
        return run_worker_once(actor.factory, "unused", self.settings)

    def _queue(self, *scan_ids: str) -> None:
        with self.run.seeding() as session:
            session.add_all(
                ScanRow(id=scan_id, repository_id="repo", created_at=next(self.created)) for scan_id in scan_ids
            )

    def check(self) -> None:
        baseline = self._seed()
        self._complete_while_another_worker_holds_its_pruning(baseline)
        self._complete_freely_while_a_reader_resolves_the_baseline(baseline)
        assert_invariants(self.run, pruning=True)

    def _seed(self) -> Baseline:
        """Old history, then a real baseline scan, then just enough newer scans that it gets pruned."""
        run = self.run
        with run.seeding() as session:
            session.add(
                RepositoryRow(id="repo", name="repo", path=str(self.root), policy_pack=str(self.root / "pack.yaml"))
            )
            session.flush()
            for number in range(run.rng.randint(3, 6)):
                _add_history(session, f"old-{number}", next(self.created))
            session.add(
                ScanRow(
                    id="baseline",
                    repository_id="repo",
                    status="running",
                    attempts=1,
                    claimed_at=datetime.now(UTC),
                    created_at=next(self.created),
                )
            )
            session.flush()
            for number in range(self.keep - 2):
                _add_history(session, f"recent-{number}", next(self.created))

        setup = self._actor("setup")
        assert self.runner.run(setup, "baseline", 1) == 0
        with setup.factory() as session:
            set_baseline(session, "repo", "baseline")
            session.commit()
        with run.session() as session:
            baseline = _RUNNER_BASELINE(session, "repo", "baseline")
        assert baseline is not None and len(baseline.fingerprints) == 2
        return baseline

    def _complete_while_another_worker_holds_its_pruning(self, baseline: Baseline) -> None:
        self._queue("first", "second")
        leader, follower = self._actor("leader"), self._actor("follower")
        earlier = self.run.findings()

        def complete_and_hold_retention(pause: Callable[[int], None]) -> str | None:
            self.after_runner[leader.name] = partial(leader.pause_next_commit, pause)
            return self._work(leader)

        outcome = overlap(
            self.run, (leader.name, complete_and_hold_retention), (follower.name, partial(self._work, follower))
        )
        assert (outcome.first, outcome.second) == ("first", "second")
        assert outcome.blocked, "the second worker's retention did not wait for the first's uncommitted pruning"
        self._assert_retained(baseline, earlier)

    def _complete_freely_while_a_reader_resolves_the_baseline(self, baseline: Baseline) -> None:
        """The baseline's report is already pruned here, so these scans resolve it from its finding rows."""
        late = [f"late-{number}" for number in range(self.run.rng.randint(3, 6))]
        self._queue(*late)
        workers = [self._actor(f"worker-{number}") for number in range(self.run.rng.randint(2, 3))]
        reader = self._actor("reader")
        earlier = self.run.findings()
        start = threading.Barrier(len(workers) + 1, timeout=BARRIER_TIMEOUT_SECONDS)
        others_still_working = threading.Semaphore(len(workers) - 1)
        finished = threading.Event()
        handled: list[str] = []

        def work(actor: Actor) -> None:
            start.wait()
            try:
                while (scan_id := self._work(actor)) is not None:
                    handled.append(scan_id)
            finally:
                if not others_still_working.acquire(blocking=False):
                    finished.set()  # this was the last worker

        def read() -> None:
            start.wait()
            reads = 0
            while not finished.is_set() or not reads:
                with reader.factory() as session:
                    assert _RUNNER_BASELINE(session, "repo", "baseline") == baseline
                reads += 1
            self.run.events.record("baseline reads", count=reads)

        run_actors(
            {reader.name: read, **{actor.name: partial(work, actor) for actor in workers}}, on_failure=start.abort
        )
        assert sorted(handled) == late
        self._assert_retained(baseline, earlier)

    def _assert_retained(self, baseline: Baseline, earlier: list[tuple[int, str, str]]) -> None:
        scans = self.run.scans()
        newest = sorted(scans.values(), key=lambda scan: (scan.created_at, scan.id), reverse=True)[: self.keep]
        with_report = {scan_id for scan_id, scan in scans.items() if scan.report_json is not None}
        assert with_report == {scan.id for scan in newest}, "the reports kept are not exactly the newest ones"
        assert "baseline" not in with_report
        assert set(earlier) <= set(self.run.findings()), "pruning lost or rewrote finding rows"
        assert self.gates and all(passed is True for passed in self.gates.values()), (
            f"findings that the baseline knows were reported as new: {self.gates}"
        )
        with self.run.session() as session:
            assert eligible_baseline(session, "repo", "baseline") is not None
            assert _RUNNER_BASELINE(session, "repo", "baseline") == baseline, "the baseline lost its fingerprints"
