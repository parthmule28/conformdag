"""Time the main work of ConformDAG on a generated repository and print one table.

Usage: python -m scripts.benchmark_consolidation [--files 240] [--cases 10] [--scans 50] [--only TEXT]

Each scenario runs in a new process, so its peak memory is its own. The numbers describe one
machine. No test and no gate reads them.
"""

from __future__ import annotations

import argparse
import multiprocessing
import os
import platform
import resource
import shutil
import statistics
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from conformdag import __version__
from conformdag.analysis.cache import ParseCache
from conformdag.fixing.engine import run_fix
from conformdag.platform.aggregates import build_overview, build_repository_trends
from conformdag.platform.domain import ScanStatus
from conformdag.platform.persistence.migrations import create_session_factory, initialize_session_factory
from conformdag.platform.persistence.models import RepositoryRow, ScanRow, new_id, utcnow
from conformdag.platform.runner import execute_scan
from conformdag.platform.services.scans import scan_history
from conformdag.scan import scan_repository

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "benchmarks" / "synthetic" / "fixtures"
CONFIG = 'config_version: "1"\nscan:\n  policy_pack: policies/pack.yaml\n  include: ["dags/**/*.py"]\n'
RUFF_POLICY = """  - id: AIR-BENCH-RUFF
    title: Ruff Airflow rules
    version: 1.0.0
    status: ACTIVE
    severity: low
    ownership: {{owner: platform}}
    source: {source}
    invariant: The selected Ruff rules pass.
    enforcement: {{type: deterministic, deterministic_checks: [ruff-air]}}
    configuration: {{kind: ruff-air, rules: [AIR]}}
"""


@dataclass(frozen=True)
class Options:
    """Sizes of the generated input."""

    files: int
    cases: int
    large_files: int
    fix_files: int
    scans: int
    rounds: int


@dataclass(frozen=True)
class Measurement:
    """One row of the result."""

    name: str
    seconds: list[float]
    peak_mib: float


def _repository(root: Path, files: int, cases: int, *, ruff: bool = False) -> Path:
    """Fill ``root`` with files of ``cases`` synthetic cases each, every file with its own content."""
    fixtures = sorted(FIXTURES.rglob("*.py"))
    for number in range(files):
        source = fixtures[number % len(fixtures)]
        target = root / "dags" / f"group_{number // 100:03}" / f"{source.parent.name}_{number:05}.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        content = [fixtures[(number + step) % len(fixtures)].read_text(encoding="utf-8") for step in range(cases)]
        target.write_text("\n".join([*content, f"# file {number}\n"]), encoding="utf-8")
    shutil.copytree(ROOT / "standards", root / "standards")
    pack = (ROOT / "policies" / "pack.yaml").read_text(encoding="utf-8")
    if ruff:
        source_line = next(line for line in pack.splitlines() if line.strip().startswith("source: "))
        pack = f"{pack.rstrip()}\n{RUFF_POLICY.format(source=source_line.strip().removeprefix('source: '))}"
    (root / "policies").mkdir()
    (root / "policies" / "pack.yaml").write_text(pack, encoding="utf-8")
    (root / "conformdag.yaml").write_text(CONFIG, encoding="utf-8")
    return root


def _timed(rounds: int, work: Callable[[], object]) -> list[float]:
    seconds: list[float] = []
    for _ in range(rounds):
        started = time.perf_counter()
        work()
        seconds.append(time.perf_counter() - started)
    return seconds


def _cold_scan(options: Options, scratch: Path) -> list[float]:
    root = _repository(scratch / "repository", options.files, options.cases)
    return _timed(options.rounds, lambda: scan_repository(root))


def _warm_scan(options: Options, scratch: Path) -> list[float]:
    root = _repository(scratch / "repository", options.files, options.cases)
    cache = ParseCache(scratch / "cache")
    scan_repository(root, parse_cache=cache)
    return _timed(options.rounds, lambda: scan_repository(root, parse_cache=cache))


def _ruff_scan(options: Options, scratch: Path) -> list[float]:
    root = _repository(scratch / "repository", options.files, options.cases, ruff=True)
    return _timed(options.rounds, lambda: scan_repository(root))


def _large_scan(options: Options, scratch: Path) -> list[float]:
    root = _repository(scratch / "repository", options.large_files, options.cases)
    return _timed(1, lambda: scan_repository(root))


def _fix(options: Options, scratch: Path) -> list[float]:
    root = _repository(scratch / "repository", options.fix_files, options.cases)
    return _timed(options.rounds, lambda: run_fix(root))


def _platform(options: Options, scratch: Path) -> tuple[str, str, Callable[[], None]]:
    """Register one repository and return its database, its id and a function that runs one scan."""
    root = _repository(scratch / "repository", options.files, options.cases)
    dsn = f"sqlite:///{scratch / 'platform.db'}"
    os.environ["CONFORMDAG_WORKER_PARSE_CACHE_DIR"] = str(scratch / "cache")
    factory = initialize_session_factory(dsn)
    repository_id = new_id()
    with factory() as session:
        session.add(RepositoryRow(id=repository_id, name="benchmark", path=str(root)))
        session.commit()

    def scan() -> None:
        scan_id = new_id()
        with factory() as session:
            session.add(
                ScanRow(
                    id=scan_id,
                    repository_id=repository_id,
                    status=ScanStatus.RUNNING.value,
                    attempts=1,
                    claimed_at=utcnow(),
                )
            )
            session.commit()
        if execute_scan(scan_id, dsn, 1) != 0:
            raise RuntimeError("the platform scan did not succeed")

    return dsn, repository_id, scan


def _platform_scan(options: Options, scratch: Path) -> list[float]:
    _, _, scan = _platform(options, scratch)
    scan()
    return _timed(options.rounds, scan)


def _filled_platform(options: Options, scratch: Path) -> tuple[str, str]:
    dsn, repository_id, scan = _platform(options, scratch)
    scan()
    with create_session_factory(dsn)() as session:
        first = session.query(ScanRow).one()
        for _ in range(options.scans - 1):
            session.add(
                ScanRow(
                    id=new_id(),
                    repository_id=repository_id,
                    status=first.status,
                    attempts=1,
                    finished_at=first.finished_at,
                    complete=True,
                    report_json=first.report_json,
                )
            )
        session.commit()
    return dsn, repository_id


def _history(options: Options, scratch: Path) -> list[float]:
    dsn, repository_id = _filled_platform(options, scratch)

    def read() -> None:
        with create_session_factory(dsn)() as session:
            scan_history(session, repository_id, limit=50, offset=0)

    return _timed(options.rounds, read)


def _trends(options: Options, scratch: Path) -> list[float]:
    dsn, repository_id = _filled_platform(options, scratch)

    def read() -> None:
        with create_session_factory(dsn)() as session:
            build_repository_trends(session, repository_id, utcnow(), 30)

    return _timed(options.rounds, read)


def _overview(options: Options, scratch: Path) -> list[float]:
    dsn, _ = _filled_platform(options, scratch)

    def read() -> None:
        with create_session_factory(dsn)() as session:
            build_overview(session, utcnow(), 30)

    return _timed(options.rounds, read)


SCENARIOS: dict[str, Callable[[Options, Path], list[float]]] = {
    "Scan": _cold_scan,
    "Scan with a warm parse cache": _warm_scan,
    "Scan with a Ruff policy": _ruff_scan,
    "Scan of the large repository": _large_scan,
    "Fix without --apply": _fix,
    "Platform scan with a warm parse cache": _platform_scan,
    "Scan history page": _history,
    "Repository trends": _trends,
    "Dashboard overview": _overview,
}


def _measure(name: str, options: Options) -> Measurement:
    with tempfile.TemporaryDirectory(prefix="conformdag-benchmark-") as scratch:
        seconds = SCENARIOS[name](options, Path(scratch))
    return Measurement(name, seconds, resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024)


def main() -> int:
    """Run every scenario, or those whose name contains ``--only``."""
    parser = argparse.ArgumentParser(description="Time the main work of ConformDAG on a generated repository.")
    parser.add_argument("--files", type=int, default=240, help="Python files in the normal repository")
    parser.add_argument("--cases", type=int, default=10, help="synthetic cases in each file, 2 to 5 lines each")
    parser.add_argument("--large-files", type=int, default=2000, help="Python files in the large repository")
    parser.add_argument("--fix-files", type=int, default=60, help="Python files in the repository that is fixed")
    parser.add_argument("--scans", type=int, default=50, help="stored scans for the dashboard scenarios")
    parser.add_argument("--rounds", type=int, default=5, help="measured runs; the large repository has one")
    parser.add_argument("--only", default="", help="run the scenarios whose name contains this text")
    arguments = parser.parse_args()
    options = Options(
        files=arguments.files,
        cases=arguments.cases,
        large_files=arguments.large_files,
        fix_files=arguments.fix_files,
        scans=arguments.scans,
        rounds=arguments.rounds,
    )
    print(f"ConformDAG {__version__}, Python {platform.python_version()}, {platform.system()} {platform.machine()},")
    print(f"{os.cpu_count()} CPUs, {options}\n")
    print("| Scenario | Median (s) | Lowest (s) | Highest (s) | Peak memory (MiB) |\n| --- | --- | --- | --- | --- |")
    spawn = multiprocessing.get_context("spawn")
    for name in SCENARIOS:
        if arguments.only.lower() not in name.lower():
            continue
        with ProcessPoolExecutor(max_workers=1, mp_context=spawn) as pool:
            row = pool.submit(_measure, name, options).result()
        median, low, high = statistics.median(row.seconds), min(row.seconds), max(row.seconds)
        print(f"| {row.name} | {median:.3f} | {low:.3f} | {high:.3f} | {row.peak_mib:.0f} |", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
