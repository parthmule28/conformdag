"""Record what Airflow sees in the setting shapes, or compare a new run with the recording.

Usage: python scripts/airflow_values.py [--check] [--airflow VERSION] [--image IMAGE]

The shapes are DAG files under tests/fixtures/airflow_values/shapes. They end in ``.py.txt`` so that
the Python tools leave them as written. This script runs itself inside the Airflow image to load them,
with no network and a read-only file system. Without ``--check`` it rewrites recording.json.
Every supported Airflow version has to see the same values, so all are compared with one recording.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Final

ROOT: Final = Path(__file__).resolve().parent.parent
FIXTURES: Final = ROOT / "tests" / "fixtures" / "airflow_values"
SHAPES: Final = FIXTURES / "shapes"
RECORDING: Final = FIXTURES / "recording.json"
RECORDED_VERSION: Final = "3.3.0"


def base_image(airflow_version: str = RECORDED_VERSION) -> str:
    """Return the pinned Airflow image that the runtime image is built from."""
    dockerfile = ROOT / "runtime" / f"airflow-{airflow_version}" / "Dockerfile"
    match = re.search(r"^FROM (\S+)$", dockerfile.read_text(encoding="utf-8"), re.MULTILINE)
    if match is None:
        raise ValueError(f"no FROM line in {dockerfile}")
    return match.group(1)


def record(image: str, shapes: Path = SHAPES) -> dict[str, Any]:
    """Load every shape in the image and return what Airflow sees, keyed by shape name."""
    from conformdag.runtime import DockerRunner, RuntimePhaseError

    with tempfile.TemporaryDirectory(prefix="conformdag-shapes-") as temporary:
        staged = Path(temporary)
        for shape in sorted(shapes.glob("*.py.txt")):
            shutil.copyfile(shape, staged / shape.name.removesuffix(".txt"))
        # The container user is not the user who owns the temporary directory.
        staged.chmod(0o755)
        for copy in staged.iterdir():
            copy.chmod(0o644)
        result = DockerRunner().run(
            [
                "run",
                "--rm",
                "--network=none",
                "--read-only",
                "--user=airflow",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges:true",
                # Hosts with SELinux refuse to read the two mounts without it.
                "--security-opt=label=disable",
                "--tmpfs",
                "/tmp:rw,noexec,nosuid,size=64m",  # noqa: S108 - bounded container tmpfs
                "--env",
                "AIRFLOW_HOME=/tmp/airflow",
                "--mount",
                f"type=bind,src={staged},dst=/shapes,readonly",
                "--mount",
                f"type=bind,src={Path(__file__).resolve()},dst=/airflow_values.py,readonly",
                "--entrypoint",
                "python",
                image,
                "/airflow_values.py",
                "--inside",
                "/shapes",
            ],
            timeout_seconds=600,
        )
    if result.returncode != 0:
        raise RuntimePhaseError(result.stderr.strip() or "the Airflow container failed")
    return json.loads(result.stdout)


def differences(recorded: object, seen: object, where: str = "") -> list[str]:
    """Return one line for each value that differs between two recordings."""
    if isinstance(recorded, dict) and isinstance(seen, dict):
        return [
            line
            for key in sorted(set(recorded) | set(seen))
            for line in differences(recorded.get(key), seen.get(key), f"{where}/{key}")
        ]
    if isinstance(recorded, list) and isinstance(seen, list) and len(recorded) == len(seen):
        return [
            line
            for index, (old, new) in enumerate(zip(recorded, seen, strict=True))
            for line in differences(old, new, f"{where}[{index}]")
        ]
    return [] if recorded == seen else [f"{where}: recorded {recorded!r}, Airflow now {seen!r}"]


def _load(directory: Path) -> dict[str, Any]:
    """Runs in the container: import each shape and read its DAGs as the scheduler would."""
    from airflow.sdk.definitions._internal.contextmanager import DagContext
    from airflow.sdk.definitions.dag import DAG
    from airflow.serialization.serialized_objects import DagSerialization

    # Airflow converts a start date to UTC, so keep what the file wrote.
    written: dict[int, object] = {}
    original = DAG.__init__

    def remember_start_date(self: Any, *args: Any, **kwargs: Any) -> None:
        defaults = kwargs.get("default_args") or {}
        start = kwargs["start_date"] if "start_date" in kwargs else defaults.get("start_date")
        original(self, *args, **kwargs)
        written[id(self)] = start

    DAG.__init__ = remember_start_date

    def seconds(value: Any) -> float | None:
        return None if value is None else value.total_seconds()

    def start_date(value: object) -> dict[str, Any]:
        if value is None:
            return {"start_date": None, "start_aware": None}
        if isinstance(value, datetime):
            return {"start_date": value.date().isoformat(), "start_aware": value.tzinfo is not None}
        # Airflow parses a string into a date with a timezone.
        return {"start_date": str(value)[:10], "start_aware": True}

    def describe(dag: Any) -> dict[str, Any]:
        scheduled = DagSerialization.from_dict(DagSerialization.to_dict(dag))
        return {
            "id": dag.dag_id,
            "tags": sorted(dag.tags),
            "catchup": bool(dag.catchup),
            "owner": dag.default_args.get("owner"),
            **start_date(written.get(id(dag))),
            "tasks": {
                task_id.rsplit(".", 1)[-1]: {
                    "retries": task.retries,
                    "retry_delay": seconds(task.retry_delay),
                    "execution_timeout": seconds(task.execution_timeout),
                }
                for task_id, task in scheduled.task_dict.items()
            },
        }

    shapes: dict[str, Any] = {}
    for path in sorted(directory.glob("*.py")):
        spec = importlib.util.spec_from_file_location(f"shape_{path.stem}", path)
        if spec is None or spec.loader is None:
            raise ValueError(f"cannot load {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        DagContext.current_autoregister_module_name = spec.name
        DagContext.autoregistered_dags.clear()
        spec.loader.exec_module(module)
        registered = [dag for dag, _ in DagContext.autoregistered_dags]
        found = {id(value): value for value in [*vars(module).values(), *registered] if isinstance(value, DAG)}
        shapes[path.stem] = {"dags": sorted((describe(dag) for dag in found.values()), key=lambda dag: dag["id"])}
    return shapes


def _inside(directory: Path) -> int:
    # Airflow logs to stdout; keep stdout for the result.
    result = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    from airflow import __version__

    json.dump({"airflow_version": __version__, "shapes": _load(directory)}, result)
    result.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="compare with the recording instead of writing it")
    parser.add_argument("--airflow", default=RECORDED_VERSION, help="Airflow version the image has to have")
    parser.add_argument("--image", help="Airflow image to load the shapes in, instead of the pinned base image")
    parser.add_argument("--inside", type=Path, help=argparse.SUPPRESS)
    arguments = parser.parse_args()
    if arguments.inside is not None:
        return _inside(arguments.inside)

    seen = record(arguments.image or base_image(arguments.airflow))
    if seen["airflow_version"] != arguments.airflow:
        print(f"the image has Airflow {seen['airflow_version']}, not {arguments.airflow}", file=sys.stderr)
        return 1
    if not arguments.check:
        RECORDING.write_text(json.dumps(seen, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"recorded {len(seen['shapes'])} shapes in {RECORDING.relative_to(ROOT)}")
        return 0
    changed = differences(json.loads(RECORDING.read_text(encoding="utf-8"))["shapes"], seen["shapes"])
    if changed:
        print(*changed, sep="\n", file=sys.stderr)
        return 1
    print(f"Airflow {arguments.airflow} sees the {len(seen['shapes'])} shapes as recorded")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
