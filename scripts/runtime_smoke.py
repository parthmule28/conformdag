"""Build one real Dockerized Airflow runtime profile and load our DAGs in it.

``--image`` takes an image that is already in Docker instead of building one, as the release does.

The first container loads the DAGs we ship. The second loads what ``fix --apply`` writes for the benchmark
violations and the fix shapes. The benchmark recipe that calls the network on import is left out of both.
The runtime entrypoint reports DAG ids and import errors only, so values such as the owner are not compared here.
``airflow_values.py --check`` compares settings: Airflow still has to see the recorded values.
"""

from __future__ import annotations

import argparse
import ast
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from shutil import copyfile

from ruamel.yaml import YAML

from conformdag.benchmark import BenchmarkCase, BenchmarkManifest
from conformdag.fixing import run_fix
from conformdag.models import RuntimeManifest
from conformdag.runtime import DockerRunner, RuntimePhaseError
from devtools.demo import CONFORMING_DAG, VIOLATING_DAG

NETWORK_RECIPE = "module-scope-network-call-v1"
AUTOFIXED_POLICIES = frozenset({"AIR-DET-001", "AIR-DET-002", "AIR-DET-003", "AIR-DET-004"})


def _benchmark_cases(root: Path) -> list[BenchmarkCase]:
    text = (root / "benchmarks/synthetic/manifest.yaml").read_text(encoding="utf-8")
    manifest = BenchmarkManifest.model_validate(YAML(typ="safe").load(text))  # pyright: ignore[reportUnknownMemberType]
    return [case for case in manifest.cases if case.mutation_recipe != NETWORK_RECIPE]


def _write_own_dags(root: Path, dags: Path) -> None:
    for case in _benchmark_cases(root):
        copyfile(root / "benchmarks/synthetic" / case.fixture, dags / f"{case.id}.py")
    for source in (root / "examples/sample-repository/dags").glob("*.py"):
        copyfile(source, dags / f"sample_{source.name}")
    (dags / "demo_conforming.py").write_text(CONFORMING_DAG, encoding="utf-8")
    # The two demo DAGs replace each other in the demo workspace, so they share an id.
    violating = VIOLATING_DAG.replace("demo_governed_dag", "demo_governed_dag_violating")
    (dags / "demo_violating.py").write_text(violating, encoding="utf-8")


def _fix(root: Path, source: Path, name: str, *, must_change: bool) -> str:
    """Return ``source`` as ``fix --apply`` leaves it in a repository of its own."""
    with tempfile.TemporaryDirectory(prefix="conformdag-smoke-fix-") as temporary:
        repository = Path(temporary)
        for directory in ("dags", "policies", "standards"):
            (repository / directory).mkdir()
        copyfile(root / "policies/pack.yaml", repository / "policies/pack.yaml")
        copyfile(root / "standards/dag-authoring.md", repository / "standards/dag-authoring.md")
        (repository / "conformdag.yaml").write_text('config_version: "1"\n', encoding="utf-8")
        target = repository / "dags" / name
        copyfile(source, target)
        outcome = run_fix(repository, repository / "policies/pack.yaml", apply=True)
        if must_change and not outcome.applied_files:
            raise RuntimePhaseError(f"fix --apply changed nothing in {source.relative_to(root)}")
        return target.read_text(encoding="utf-8")


def _write_fixed_dags(root: Path, dags: Path) -> None:
    for case in _benchmark_cases(root):
        if case.label != "violation":
            continue
        source = root / "benchmarks/synthetic" / case.fixture
        name = f"{case.id}.py"
        fixed = _fix(root, source, name, must_change=case.policy_id in AUTOFIXED_POLICIES)
        (dags / name).write_text(fixed, encoding="utf-8")
    for source in (root / "tests/fixtures/fix_shapes").glob("*.py.txt"):
        name = source.name.removesuffix(".txt")
        fixed = _fix(root, source, name, must_change=not name.startswith("refused_"))
        (dags / name).write_text(fixed, encoding="utf-8")


def _declared_dag_ids(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call) and ast.unparse(node.func).rsplit(".", 1)[-1] == "DAG":
            values = node.args[:1] or [keyword.value for keyword in node.keywords if keyword.arg == "dag_id"]
            found.update(str(value.value) for value in values if isinstance(value, ast.Constant))
    if not found:
        raise RuntimePhaseError(f"no literal DAG id in {path.name}")
    return found


def _load(runner: DockerRunner, image: str, repository: Path, label: str) -> int:
    """Load ``repository/dags`` in one container and return the number of files."""
    files = sorted((repository / "dags").glob("*.py"))
    expected = {dag_id for path in files for dag_id in _declared_dag_ids(path)}
    # The container user is not the host user.
    for directory in (repository, repository / "dags"):
        directory.chmod(0o755)
    for path in files:
        path.chmod(0o644)
    manifest = RuntimeManifest(
        repository_root=repository,
        include=["dags/**/*.py"],
        exclude=["**/.git/**"],
        policy_ids=["AIR-DET-001"],
        image=image,
        supported_profile=True,
        network_enabled=False,
        timeout_seconds=600,
    )
    observations = runner.run_manifest(manifest, image, timeout_seconds=600)
    if not observations:
        raise RuntimePhaseError(f"{label}: no observation")
    payload = observations[0].payload
    import_errors: dict[str, str] = payload.get("import_errors", {})
    if import_errors:
        lines = [f"  {name}: {error.strip().splitlines()[-1]}" for name, error in sorted(import_errors.items())]
        raise RuntimePhaseError("\n".join([f"{label}: {len(lines)} file(s) do not load", *lines]))
    missing = expected - set(payload.get("dag_ids", []))
    if missing:
        raise RuntimePhaseError(f"{label}: Airflow did not load the DAGs {sorted(missing)}")
    return len(files)


def main() -> int:
    parser = argparse.ArgumentParser(description="Load the project's DAGs in a real Airflow image.")
    parser.add_argument("--image", help="use this local image instead of building one")
    arguments = parser.parse_args()
    root = Path.cwd().resolve()
    dockerfiles = {
        path.parent.name.removeprefix("airflow-"): path for path in (root / "runtime").glob("airflow-*/Dockerfile")
    }
    profile = os.environ.get("CONFORMDAG_RUNTIME_PROFILE", "")
    if profile not in dockerfiles:
        print(f"CONFORMDAG_RUNTIME_PROFILE must be one of: {', '.join(sorted(dockerfiles))}", file=sys.stderr)
        return 2
    dockerfile = dockerfiles[profile]
    image = arguments.image or f"conformdag-airflow-smoke:{profile}"
    runner = DockerRunner()
    try:
        runner.require_daemon()
        if arguments.image is None:
            build = runner.run(["build", "-f", str(dockerfile), "-t", image, str(root)], timeout_seconds=1800)
            if build.returncode != 0:
                raise RuntimePhaseError(build.stderr.strip() or "runtime image build failed")

        for label, write in (("shipped DAGs", _write_own_dags), ("fix --apply output", _write_fixed_dags)):
            with tempfile.TemporaryDirectory(prefix="conformdag-runtime-") as temporary:
                repository = Path(temporary)
                (repository / "dags").mkdir()
                write(root, repository / "dags")
                count = _load(runner, image, repository, label)
            print(f"{label}: {count} files load in Airflow {profile}")
        recording = subprocess.run(
            [
                *(sys.executable, str(root / "scripts" / "airflow_values.py")),
                *("--check", "--airflow", profile, "--image", image),
            ],
            check=False,
        )
        if recording.returncode != 0:
            raise RuntimePhaseError("Airflow no longer sees the recorded setting values")
    except RuntimePhaseError as exc:
        print(f"runtime smoke test failed: {exc}", file=sys.stderr)
        return 1

    print(f"Airflow {profile} runtime smoke test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
