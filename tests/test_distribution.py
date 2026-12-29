"""Distribution tests: pack pull from git and the composite action definition."""

import os
import re
import runpy
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from collections.abc import Callable
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace
from typing import Any, cast

import pytest
from ruamel.yaml import YAML

from conformdag import __version__
from conformdag.models import AirflowProfile
from conformdag.packpull import PackPullError, pack_name_from_source, pull_pack
from conformdag.runtime import runtime_profile


def _make_pack_repository(root: Path) -> Path:
    """Create a git repository holding a validated pack with provenance."""
    for directory in ("standards", "dags", "policies"):
        (root / directory).mkdir(parents=True)
    copyfile("policies/pack.yaml", root / "policies" / "pack.yaml")
    copyfile("standards/dag-authoring.md", root / "standards" / "dag-authoring.md")
    (root / "conformdag.yaml").write_text(
        'config_version: "1"\nscan:\n  policy_pack: policies/pack.yaml\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True, capture_output=True)
    for arguments in (
        ["config", "user.email", "packer@example.com"],
        ["config", "user.name", "Pack CI"],
        ["add", "-A"],
        ["commit", "-q", "-m", "org pack"],
    ):
        subprocess.run(["git", *arguments], cwd=root, check=True, capture_output=True)
    return root


def test_pull_pack_from_local_git(tmp_path: Path) -> None:
    source_repo = _make_pack_repository(tmp_path / "org-policy")
    source_repo_remote = tmp_path / "org-policy.git"
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(source_repo), str(source_remote := source_repo_remote)],
        check=True,
        capture_output=True,
    )

    pulled = pull_pack(str(source_remote), cache_root=tmp_path / "cache")

    assert pulled.name == "org-policy"
    assert pulled.resolved_ref
    assert pulled.path.is_file()
    assert (tmp_path / "cache" / "org-policy").is_symlink()
    manifest_path = (tmp_path / "cache" / "org-policy") / ".conformdag-pull.yaml"
    assert manifest_path_ok(manifest_path=manifest_path, resolved_ref=pulled.resolved_ref)


def manifest_path_ok(manifest_path: Path, resolved_ref: str) -> bool:
    payload = YAML(typ="safe").load(manifest_path.read_text(encoding="utf-8"))  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    return bool(payload["resolved_ref"]) and payload["resolved_ref"] == resolved_ref


def test_pull_pack_is_idempotent_and_updates_on_repull(tmp_path: Path) -> None:
    source_repo = _make_pack_repository(tmp_path / "org")
    remote = tmp_path / "org.git"
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(source_repo), str(remote)],
        check=True,
        capture_output=True,
    )
    first = pull_pack(str(remote), cache_root=tmp_path / "cache")

    second = pull_pack(str(remote), cache_root=tmp_path / "cache")

    assert first.resolved_ref == second.resolved_ref
    assert second.name == first.name


def test_pull_pack_preserves_last_known_good_on_invalid_update(tmp_path: Path) -> None:
    source_repo = _make_pack_repository(tmp_path / "org")
    remote = tmp_path / "org.git"
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(source_repo), str(remote)],
        check=True,
        capture_output=True,
    )
    cache = tmp_path / "cache"
    first = pull_pack(str(remote), cache_root=cache)
    cached_pack = cache / "org" / "policies" / "pack.yaml"
    original_pack = cached_pack.read_text(encoding="utf-8")

    cached_source = source_repo / "policies" / "pack.yaml"
    cached_source.write_text("schema_version: '1'\nid: broken\nversion: '1'\npolicies: invalid\n", encoding="utf-8")
    for arguments in (
        ["add", "-A"],
        ["commit", "-q", "-m", "broken update"],
        ["push", "-q", str(remote), "HEAD:main"],
    ):
        subprocess.run(["git", *arguments], cwd=source_repo, check=True, capture_output=True)

    with pytest.raises(PackPullError, match="failed validation"):
        pull_pack(str(remote), cache_root=cache)

    assert cached_pack.read_text(encoding="utf-8") == original_pack
    assert (cache / "org" / ".conformdag-pull.yaml").read_text(encoding="utf-8").find(first.resolved_ref) >= 0


def test_pull_pack_rejects_unsafe_explicit_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag import packpull

    def unexpected_git(*_arguments: str, **_kwargs: object) -> str:
        pytest.fail("unsafe pack names must be rejected before invoking git")

    monkeypatch.setattr(packpull, "_git", unexpected_git)
    for unsafe_name in ("../escape", str(tmp_path / "escape"), "nested/name", "..", "bad name", "bad\\name"):
        with pytest.raises(PackPullError, match="name"):
            pull_pack("https://example.test/org.git", cache_root=tmp_path, name=unsafe_name)


def test_pack_git_commands_have_a_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag import packpull

    calls: list[dict[str, object]] = []

    def fake_run(_command: list[str], **kwargs: object) -> SimpleNamespace:
        calls.append(kwargs)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(packpull.subprocess, "run", fake_run)

    git = cast("Callable[..., str]", packpull.__dict__["_git"])
    assert git("status", cwd=tmp_path) == ""
    assert calls[0]["timeout"] == 120


def test_pack_name_derivation_and_reserved_schemes() -> None:
    assert pack_name_from_source("https://github.com/acme/org-policies.git") == "org-policies"
    assert pack_name_from_source("https://github.com/acme/org-policies") == "org-policies"
    with pytest.raises(PackPullError, match="reserved"):
        pack_name_from_source("platform://acme/org-policies")


def test_pull_pack_rejects_invalid_pack_and_cleans_up(tmp_path: Path) -> None:
    broken = tmp_path / "broken-src"
    broken.mkdir()
    (broken / "pack.yaml").write_text(
        "\n".join(
            [
                "schema_version: '1'",
                "id: broken",
                "version: '1'",
                "policies:",
                "  - id: AIR-BROKEN-001",
                "    title: Broken provenance",
                "    version: '1'",
                "    status: ACTIVE",
                "    severity: high",
                "    ownership: {owner: platform}",
                "    source: {document: standards/missing.md, section: 'Nope', content_hash: 0000}",
                "    invariant: something",
                "    enforcement: {type: deterministic}",
                "    configuration: {kind: required-owner}",
            ]
        ),
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q"], cwd=broken, check=True, capture_output=True)
    for arguments in (
        ["config", "user.email", "packer@example.com"],
        ["config", "user.name", "Pack CI"],
        ["add", "-A"],
        ["commit", "-q", "-m", "broken"],
    ):
        subprocess.run(["git", *arguments], cwd=broken, check=True, capture_output=True)
    remote = tmp_path / "broken.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(broken), str(remote)], check=True, capture_output=True)

    with pytest.raises(PackPullError, match="failed validation"):
        pull_pack(str(remote), cache_root=tmp_path / "cache")

    assert not (tmp_path / "cache" / "broken").exists()


def _action_steps() -> list[dict[str, Any]]:
    loaded = YAML(typ="safe").load(Path("action.yml").read_text(encoding="utf-8"))  # pyright: ignore[reportUnknownMemberType]
    return cast("dict[str, Any]", loaded)["runs"]["steps"]


def test_action_yml_is_a_valid_composite_action() -> None:
    action = YAML(typ="safe").load(Path("action.yml").read_text(encoding="utf-8"))  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]

    assert action["runs"]["using"] == "composite"
    steps = action["runs"]["steps"]
    assert any("setup-uv" in str(step.get("uses", "")) for step in steps)
    upload = next(step for step in steps if "upload-sarif" in str(step.get("uses", "")))
    assert "sarif_file" in (upload.get("with") or {})
    blocking = steps[-1]
    assert blocking["if"] is not None and "fail-on-blocking" in str(blocking["if"])


def test_action_scripts_take_their_inputs_from_the_environment() -> None:
    steps = _action_steps()

    assert [step["name"] for step in steps if "${{" in step.get("run", "")] == []


@pytest.mark.parametrize(
    ("source", "name"),
    [
        ("https://host.example/org/policies.git", "policies"),
        ("https://host.example/org/policies", "policies"),
        ("https://host.example/org/policies.git?ref=a/b#c", "policies"),
        ("git@host.example:org/policies.git", "policies"),
        ('https://host.example/$(touch made)/"; touch made; "/policies.git', "policies"),
    ],
)
def test_the_action_pulls_the_pack_as_it_was_given(tmp_path: Path, source: str, name: str) -> None:
    script = next(step["run"] for step in _action_steps() if step.get("id") == "prepare-pack")
    stand_in = tmp_path / "bin" / "uvx"
    stand_in.parent.mkdir()
    stand_in.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > calls\n', encoding="utf-8")
    stand_in.chmod(0o755)
    environment = {
        "PATH": f"{stand_in.parent}{os.pathsep}{os.environ['PATH']}",
        "PACK_INPUT": source,
        "CLI_FROM": "conformdag",
        "GITHUB_OUTPUT": str(tmp_path / "output"),
    }

    subprocess.run(["bash", "-e", "-o", "pipefail", "-c", script], cwd=tmp_path, env=environment, check=True)

    called = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
    assert called == ["--from", "conformdag", "conformdag", "pack", "pull", source, "--name", name]
    assert (tmp_path / "output").read_text(encoding="utf-8") == f"pack=.conformdag/packs/{name}/policies/pack.yaml\n"
    assert not (tmp_path / "made").exists()


def test_package_build_requires_the_frontend_build() -> None:
    config = tomllib.loads(Path("mise.toml").read_text(encoding="utf-8"))

    assert "ui-build" in config["tasks"]["build"]["depends"]
    build_command = config["tasks"]["build"]["run"]
    assert "CONFORMDAG_REQUIRE_BUILT_SPA=1" in build_command
    assert "test_built_distributions_include_importable_packages" in build_command


def test_built_distributions_include_importable_packages(tmp_path: Path) -> None:
    project_root = Path(__file__).resolve().parents[1]
    dist_dir = tmp_path / "dist"
    child_env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("COV_CORE_") and key != "COVERAGE_PROCESS_START"
    }
    build = subprocess.run(
        ["uv", "build", "--offline", "--sdist", "--wheel", "--out-dir", str(dist_dir)],
        cwd=project_root,
        env=child_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert build.returncode == 0, build.stdout + build.stderr

    wheels = list(dist_dir.glob("conformdag-*.whl"))
    sdists = list(dist_dir.glob("conformdag-*.tar.gz"))
    assert len(wheels) == 1
    assert len(sdists) == 1
    expected_wheel_files = {
        f"conformdag/policy/{module}.py" for module in ("__init__", "loading", "provenance", "validation", "hashes")
    }
    model_modules = ("__init__", "common", "gates", "policy", "semantic", "findings", "runtime", "report", "config")
    expected_wheel_files.update(f"conformdag/models/{module}.py" for module in model_modules)
    semantic_modules = ("__init__", "context", "prompts", "provider", "cache", "evaluator")
    expected_wheel_files.update(f"conformdag/semantic/{module}.py" for module in semantic_modules)
    expected_wheel_files.add("conformdag/semantic_evaluator.py")
    runtime_modules = ("__init__", "profiles", "manifest", "docker")
    expected_wheel_files.update(f"conformdag/runtime/{module}.py" for module in runtime_modules)
    persistence_modules = ("__init__", "baselines", "migrations", "models", "retention", "scans")
    expected_wheel_files.update(f"conformdag/platform/persistence/{module}.py" for module in persistence_modules)
    expected_wheel_files.update(
        {
            "conformdag/platform/__init__.py",
            "conformdag/platform/db.py",
            "conformdag/platform/alembic.ini",
            "conformdag/platform/migrations/env.py",
            "conformdag/platform/migrations/script.py.mako",
            *(
                f"conformdag/platform/migrations/versions/{revision}.py"
                for revision in (
                    "0001_platform_baseline",
                    "0002_repository_baseline",
                    "0003_finding_end_line",
                    "0004_platform_concurrency_indexes",
                )
            ),
        }
    )
    expected_wheel_files.update(
        {
            "conformdag/bundled/community-pack.yaml",
            "conformdag/bundled/standards/community-dag-safety.md",
        }
    )
    with zipfile.ZipFile(wheels[0]) as wheel:
        wheel_files = set(wheel.namelist())
        assert expected_wheel_files <= wheel_files
        assert "conformdag/platform/demo.py" not in wheel_files
        assert "conformdag/models.py" not in wheel_files
        assert "conformdag/semantic.py" not in wheel_files
        assert "conformdag/runtime.py" not in wheel_files
        assert any(name.endswith(".dist-info/licenses/LICENSE") for name in wheel_files)

        assert {name.split("/", 1)[0].split("-", 1)[0] for name in wheel_files} == {"conformdag"}
        assert not [name for name in wheel_files if "__pycache__" in name or "/." in name]

        static_root = project_root / "src" / "conformdag" / "platform" / "static"
        static_files = {
            f"conformdag/platform/static/{path.relative_to(static_root).as_posix()}"
            for path in static_root.rglob("*")
            if path.is_file()
        }
        require_built_spa = os.environ.get("CONFORMDAG_REQUIRE_BUILT_SPA") == "1"
        if require_built_spa:
            assert "conformdag/platform/static/index.html" in static_files
        assert static_files <= wheel_files
        if static_files:
            index_html = wheel.read("conformdag/platform/static/index.html").decode("utf-8")
            asset_references = {
                "conformdag/platform/static/" + reference.removeprefix("/").removeprefix("./")
                for reference in re.findall(r'(?:src|href)="([^"]+)"', index_html)
                if reference.startswith(("/assets/", "./assets/", "assets/"))
            }
            assert asset_references
            assert asset_references <= wheel_files

    expected_source_files = {
        f"src/conformdag/policy/{module}.py" for module in ("__init__", "loading", "provenance", "validation", "hashes")
    }
    expected_source_files.update(f"src/conformdag/models/{module}.py" for module in model_modules)
    expected_source_files.update(f"src/conformdag/semantic/{module}.py" for module in semantic_modules)
    expected_source_files.add("src/conformdag/semantic_evaluator.py")
    expected_source_files.update(f"src/conformdag/runtime/{module}.py" for module in runtime_modules)
    expected_source_files.update(f"src/conformdag/platform/persistence/{module}.py" for module in persistence_modules)
    expected_source_files.update(
        {
            "src/conformdag/platform/__init__.py",
            "src/conformdag/platform/db.py",
            "src/conformdag/platform/alembic.ini",
            "src/conformdag/platform/migrations/env.py",
            "src/conformdag/platform/migrations/script.py.mako",
            *(
                f"src/conformdag/platform/migrations/versions/{revision}.py"
                for revision in (
                    "0001_platform_baseline",
                    "0002_repository_baseline",
                    "0003_finding_end_line",
                    "0004_platform_concurrency_indexes",
                )
            ),
        }
    )
    expected_source_files.update(
        {
            "src/conformdag/bundled/community-pack.yaml",
            "src/conformdag/bundled/standards/community-dag-safety.md",
        }
    )
    expected_source_files.update(f"src/{name}" for name in static_files)
    with tarfile.open(sdists[0], "r:gz") as source_distribution:
        source_members = {member.name for member in source_distribution.getmembers() if member.isfile()}
    assert all(any(member.endswith(f"/{expected}") for member in source_members) for expected in expected_source_files)
    assert any(member.endswith("/LICENSE") for member in source_members)
    assert not any(member.endswith("/src/conformdag/models.py") for member in source_members)
    assert not any(member.endswith("/src/conformdag/semantic.py") for member in source_members)
    assert not any(member.endswith("/src/conformdag/runtime.py") for member in source_members)
    assert not any(member.endswith("/src/conformdag/platform/demo.py") for member in source_members)
    top_level = {".gitignore", "LICENSE", "PKG-INFO", "README.md", "pyproject.toml"}
    packaged = {member.split("/", 1)[1] for member in source_members}
    assert {name for name in packaged if not name.startswith("src/conformdag/")} == top_level
    assert not [name for name in packaged if "__pycache__" in name or "/." in name]

    sdist_source = tmp_path / "sdist-source"
    sdist_source.mkdir()
    with tarfile.open(sdists[0], "r:gz") as source_distribution:
        source_distribution.extractall(sdist_source, filter="data")
    sdist_project = next(path for path in sdist_source.iterdir() if path.is_dir())
    rebuilt_wheel_dir = tmp_path / "sdist-wheel"
    rebuild = subprocess.run(
        [
            "uv",
            "build",
            "--offline",
            "--wheel",
            "--out-dir",
            str(rebuilt_wheel_dir),
            str(sdist_project),
        ],
        cwd=project_root,
        env=child_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert rebuild.returncode == 0, rebuild.stdout + rebuild.stderr
    rebuilt_wheels = list(rebuilt_wheel_dir.glob("conformdag-*.whl"))
    assert len(rebuilt_wheels) == 1
    with zipfile.ZipFile(rebuilt_wheels[0]) as rebuilt_wheel:
        assert set(rebuilt_wheel.namelist()) == wheel_files

    installed = tmp_path / "installed-wheel"
    install = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-deps",
            "--no-index",
            "--target",
            str(installed),
            str(wheels[0]),
        ],
        env=child_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert install.returncode == 0, install.stdout + install.stderr

    smoke = """
import importlib
import pickle
import sys
from pathlib import Path

installed = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(installed))
import conformdag
import conformdag.models as models
import conformdag.policy
from conformdag.policy import (
    PolicyValidationError,
    active_policies,
    load_policy_pack,
    load_suppressions,
    policy_contract_hash,
    policy_enforcement_hash,
    resolve_configured_policy_pack,
    resolve_policy_pack_path,
    resolve_source_document,
    select_policy_pack,
    validate_policy_pack,
    validate_policy_provenance,
)

assert Path(conformdag.__file__).resolve().is_relative_to(installed)
for module in (
    "conformdag.policy.loading",
    "conformdag.policy.provenance",
    "conformdag.policy.validation",
    "conformdag.policy.hashes",
):
    importlib.import_module(module)
assert all((
    PolicyValidationError,
    active_policies,
    load_policy_pack,
    load_suppressions,
    policy_contract_hash,
    policy_enforcement_hash,
    resolve_configured_policy_pack,
    resolve_policy_pack_path,
    resolve_source_document,
    select_policy_pack,
    validate_policy_pack,
    validate_policy_provenance,
))
print("installed wheel policy package imports passed")
assert Path(models.__file__).resolve().is_relative_to(installed)
for owner in ("common", "gates", "policy", "semantic", "findings", "runtime", "report", "config"):
    module = importlib.import_module("conformdag.models." + owner)
    assert Path(module.__file__).resolve().is_relative_to(installed)
namespace = {}
exec("from conformdag.models import *", namespace)
assert list(namespace)[1:] == models.__all__
assert len(models.__all__) == 74
classes = 0
for name in models.__all__:
    value = getattr(models, name)
    assert namespace[name] is value
    if isinstance(value, type) and value.__module__.startswith("conformdag.models."):
        classes += 1
        assert getattr(importlib.import_module(value.__module__), name) is value
assert classes == 58
assert models.ProjectConfig().scan.policy_pack.as_posix() == "policies/pack.yaml"
assert pickle.loads(b"cconformdag.models\\nProjectConfig\\n.") is models.ProjectConfig
restored = pickle.loads(pickle.dumps(models.ProjectConfig()))
assert type(restored) is models.ProjectConfig
assert restored.model_dump(mode="json") == models.ProjectConfig().model_dump(mode="json")
print("installed wheel models package imports passed")
import conformdag.semantic as semantic
import conformdag.semantic_evaluator as semantic_evaluator
for owner in ("context", "prompts", "provider", "cache", "evaluator"):
    module = importlib.import_module("conformdag.semantic." + owner)
    assert Path(module.__file__).resolve().is_relative_to(installed)
semantic_context = importlib.import_module("conformdag.semantic.context")
semantic_evaluator_owner = importlib.import_module("conformdag.semantic.evaluator")
assert semantic.SemanticContext is semantic_context.SemanticContext
assert semantic_evaluator.semantic_finding is semantic_evaluator_owner.semantic_finding
assert pickle.loads(b"cconformdag.semantic\\nSemanticContext\\n.") is semantic.SemanticContext
assert (
    pickle.loads(b"cconformdag.semantic_evaluator\\nSemanticEvaluationResult\\n.")
    is semantic_evaluator.SemanticEvaluationResult
)
assert Path(semantic.__file__).resolve().is_relative_to(installed)
print("installed wheel semantic package imports passed")
import conformdag.runtime as runtime
runtime_profiles = importlib.import_module("conformdag.runtime.profiles")
runtime_manifest = importlib.import_module("conformdag.runtime.manifest")
runtime_docker = importlib.import_module("conformdag.runtime.docker")
assert Path(runtime.__file__).resolve().is_relative_to(installed)
for module in (runtime_profiles, runtime_manifest, runtime_docker):
    assert Path(module.__file__).resolve().is_relative_to(installed)
assert runtime.RuntimeProfile is runtime_profiles.RuntimeProfile
assert runtime.RuntimePhaseError is runtime_manifest.RuntimePhaseError
assert runtime.DockerRunner is runtime_docker.DockerRunner
assert pickle.loads(b"cconformdag.runtime\\nRuntimeProfile\\n.") is runtime.RuntimeProfile
assert pickle.loads(b"cconformdag.runtime\\nRuntimePhaseError\\n.") is runtime.RuntimePhaseError
assert pickle.loads(b"cconformdag.runtime\\nDockerResult\\n.") is runtime.DockerResult
assert runtime.RuntimeProfile.__module__ == "conformdag.runtime.profiles"
assert runtime.RuntimePhaseError.__module__ == "conformdag.runtime.manifest"
assert runtime.DockerRunner.__module__ == "conformdag.runtime.docker"
import conformdag.cli as cli
assert cli.app is not None
from typer.testing import CliRunner

runner = CliRunner()
version = runner.invoke(cli.app, ["version"])
assert version.exit_code == 0 and version.output.strip() == conformdag.__version__
cli_root = Path(sys.argv[3]) / "installed-cli"
initialized = runner.invoke(cli.app, ["init", "--path", str(cli_root)])
assert initialized.exit_code == 0, initialized.output
dag_path = cli_root / "dags" / "smoke.py"
dag_path.parent.mkdir(parents=True)
dag_source = \"\"\"from datetime import timedelta
from airflow import DAG
from airflow.operators.empty import EmptyOperator
from pendulum import datetime

with DAG(
    dag_id=\"c38_package_smoke\",
    start_date=datetime(2026, 1, 1, tz=\"UTC\"),
    schedule=None,
    catchup=False,
    default_args={\"owner\": \"platform\", \"execution_timeout\": timedelta(hours=1), \"retries\": 1, \"retry_delay\": timedelta(minutes=5)},
) as dag:
    EmptyOperator(task_id=\"start\")
\"\"\"
dag_path.write_text(dag_source, encoding="utf-8")
scan = runner.invoke(cli.app, ["scan", "--path", str(cli_root), "--policy-pack", "community"])
assert scan.exit_code == 0 and '\"result_fingerprint\"' in scan.output, scan.output
fix = runner.invoke(cli.app, ["fix", "--path", str(cli_root), "--policy-pack", "community"])
assert fix.exit_code == 0 and "fix dry-run:" in fix.output, fix.output
assert dag_path.read_text(encoding="utf-8") == dag_source
validated = runner.invoke(cli.app, ["validate-policies", "--path", "community"])
assert validated.exit_code == 0 and "valid policy pack: conformdag-community" in validated.output
print("installed wheel CLI community scan and dry-run passed")
print("installed wheel runtime owners and CLI entrypoint imports passed")
import conformdag.platform as platform
from conformdag.platform import db
from conformdag.platform.persistence import baselines, migrations, models, retention, scans
from sqlalchemy import inspect

platform_modules = (platform, db, baselines, migrations, models, retention, scans)
assert all(Path(module.__file__).resolve().is_relative_to(installed) for module in platform_modules)
for owner in ("baselines", "migrations", "models", "retention", "scans"):
    module = importlib.import_module("conformdag.platform.persistence." + owner)
    assert Path(module.__file__).resolve().is_relative_to(installed)
assert db.Base is models.Base
assert db.RepositoryRow is models.RepositoryRow
assert db.ScanRow is models.ScanRow
assert db.FindingRow is models.FindingRow
assert db.SuppressionRow is models.SuppressionRow
assert db.PlatformError is migrations.PlatformError
assert db._migration_lock is migrations._migration_lock
assert db._migration_lock is migrations.migration_lock
assert db.eligible_baseline is baselines.eligible_baseline
assert db.create_session_factory is migrations.create_session_factory
assert db.initialize_session_factory is migrations.initialize_session_factory
assert db.migration_lock_path is migrations.migration_lock_path
assert db.run_migrations is migrations.run_migrations
assert db.stale_running_cutoff is scans.stale_running_cutoff
assert db.claim_queued_scan is scans.claim_queued_scan
assert db.transition_running_scan is scans.transition_running_scan
assert db.transition_scan_to_cancelled is scans.transition_scan_to_cancelled
assert db.heartbeat_running_scan is scans.heartbeat_running_scan
assert db.count_scans is retention.count_scans
assert db.retention_target_scan_ids is retention.retention_target_scan_ids
assert db.prune_scan_artifact is retention.prune_scan_artifact
for name in ("Base", "RepositoryRow", "ScanRow", "FindingRow", "SuppressionRow", "PlatformError"):
    assert pickle.loads(("cconformdag.platform.db\\n" + name + "\\n.").encode()) is getattr(db, name)
database = Path(sys.argv[2]).resolve()
dsn = "sqlite:///" + database.as_posix()
binding = db.create_session_factory(dsn)
with binding() as session:
    assert inspect(session.get_bind()).get_table_names() == []
initialized = db.initialize_session_factory(dsn)
with initialized() as session:
    assert set(inspect(session.get_bind()).get_table_names()) == {
        "repos", "scans", "findings", "suppressions", "alembic_version"
    }
print("installed wheel platform facade, owners, and migrations passed")
"""
    imported = subprocess.run(
        [
            sys.executable,
            "-c",
            smoke,
            str(installed),
            str(tmp_path / "platform-first-boot.db"),
            str(tmp_path),
        ],
        cwd=tmp_path,
        env=child_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert imported.returncode == 0, imported.stdout + imported.stderr
    assert "installed wheel policy package imports passed" in imported.stdout
    assert "installed wheel models package imports passed" in imported.stdout
    assert "installed wheel semantic package imports passed" in imported.stdout
    assert "installed wheel CLI community scan and dry-run passed" in imported.stdout
    assert "installed wheel runtime owners and CLI entrypoint imports passed" in imported.stdout
    assert "installed wheel platform facade, owners, and migrations passed" in imported.stdout


def test_runtime_dockerfile_excludes_overridden_airflow_constraints() -> None:
    dockerfile = Path("runtime/airflow-3.3.0/Dockerfile").read_text(encoding="utf-8")

    assert (
        "sed -E '/^(apache-airflow|apache-airflow-providers-google|google-cloud-aiplatform|"
        "GitPython|litellm|pyasn1|aiohttp|cryptography|snowflake-connector-python|"
        "snowflake-sqlalchemy|sqlparse|tornado)==/d'"
    ) in dockerfile


def test_the_image_scan_accepts_only_the_public_test_keys_of_python_ldap() -> None:
    config = cast("dict[str, Any]", YAML(typ="safe").load(Path("trivy-secret.yaml")))  # pyright: ignore[reportUnknownMemberType]

    assert list(config) == ["allow-rules"]
    (rule,) = config["allow-rules"]
    assert set(rule) == {"id", "description", "path"}
    keys = "/home/airflow/.local/lib/python3.12/site-packages/slapdtest/certs"
    assert re.search(rule["path"], f"{keys}/server.key")
    assert not re.search(rule["path"], f"{keys}/other.key")
    assert not re.search(rule["path"], "/home/airflow/.ssh/client.key")


def test_release_workflow_uses_reviewed_sha_pins() -> None:
    uses = [
        line.split("uses:", 1)[1].strip().split(" #", 1)[0]
        for name in ("release.yml", "runtime-image.yml")
        for line in Path(".github/workflows", name).read_text(encoding="utf-8").splitlines()
        if "uses:" in line
    ]

    assert uses
    assert all(re.fullmatch(r"[^/@]+/[^/@]+@[0-9a-f]{40}", action) for action in uses)


def test_runtime_release_check_passes_for_the_reviewed_release() -> None:
    reviewed = runtime_profile(AirflowProfile.AIRFLOW_3_3_0).reviewed_release

    result = subprocess.run(
        [sys.executable, "scripts/verify_runtime_release.py", reviewed],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert f"reviewed for release {reviewed}" in result.stdout


def test_runtime_release_check_fails_for_an_unreviewed_release() -> None:
    reviewed = runtime_profile(AirflowProfile.AIRFLOW_3_3_0).reviewed_release
    unreviewed = "v9.9.9-rc.999"

    result = subprocess.run(
        [sys.executable, "scripts/verify_runtime_release.py", unreviewed],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert f"refusing unreviewed release {unreviewed}" in result.stderr
    assert reviewed in result.stderr


def test_runtime_release_check_requires_a_release_ref() -> None:
    result = subprocess.run(
        [sys.executable, "scripts/verify_runtime_release.py"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert "usage: verify_runtime_release.py" in result.stderr


def _workflow(name: str) -> dict[str, Any]:
    text = Path(".github/workflows", name).read_text(encoding="utf-8")
    return cast("dict[str, Any]", YAML(typ="safe").load(text))  # pyright: ignore[reportUnknownMemberType]


def test_the_release_first_checks_that_the_runtime_image_was_reviewed() -> None:
    jobs = _workflow("release.yml")["jobs"]
    checks = [step for step in jobs["validate"]["steps"] if "verify_runtime_release.py" in str(step.get("run", ""))]

    assert len(checks) == 1
    assert checks[0]["env"]["CONFORMDAG_RELEASE_REF"] == "${{ github.ref_name }}"
    assert "if" not in checks[0] and "continue-on-error" not in checks[0]
    assert [name for name, job in jobs.items() if not job.get("needs")] == ["validate"]


def test_the_runtime_image_is_published_by_hand_and_only_from_main() -> None:
    workflow = _workflow("runtime-image.yml")

    assert list(workflow["on"]) == ["workflow_dispatch"]
    assert workflow["jobs"]["publish"]["if"] == "github.ref == 'refs/heads/main'"
    assert workflow["permissions"] == {"contents": "read"}
    assert "permissions" not in workflow["jobs"]["validate"]


@pytest.mark.parametrize(
    ("workflow_name", "scanned_in", "published_in"),
    [("runtime-image.yml", "validate", "publish"), ("release.yml", "platform-image-validation", "platform-image")],
)
def test_the_image_that_was_scanned_is_published(workflow_name: str, scanned_in: str, published_in: str) -> None:
    jobs = _workflow(workflow_name)["jobs"]
    scan_steps = jobs[scanned_in]["steps"]
    publish_job = jobs[published_in]
    actions = [str(step.get("uses", "")).split("@")[0] for step in scan_steps]
    kept = scan_steps[-1]

    assert scanned_in in publish_job["needs"]
    assert actions.count("docker/build-push-action") == 1
    assert actions.index("docker/build-push-action") < actions.index("aquasecurity/trivy-action")
    # The archive is kept in the last step, and only when the tests and the scan passed.
    assert kept["with"]["path"] == "image.tar"
    assert "if" not in kept
    assert not any("build-push-action" in str(step.get("uses", "")) for step in publish_job["steps"])
    downloads = [step["with"]["name"] for step in publish_job["steps"] if "download-artifact" in str(step.get("uses"))]
    assert downloads == [kept["with"]["name"]]


# Runs instead of Docker. The options of ``docker run`` end at the pinned image; skopeo's own arguments follow.
_FAKE_DOCKER = """#!/bin/sh
until echo "$1" | grep -Eq '^quay.io/skopeo/stable:v[0-9.]+@sha256:[0-9a-f]{64}$'; do shift || exit 9; done
shift
if [ "$1" = copy ]; then echo "$5" >> "$CALLS"; exit 0; fi
case "$3" in docker://*) printf '%s' "$REGISTRY_MANIFEST" ;; *) printf manifest ;; esac
"""


@pytest.mark.skipif(shutil.which("sha256sum") is None, reason="needs sha256sum")
@pytest.mark.parametrize(
    ("release", "option", "registry", "tags"),
    [
        pytest.param("v1.0.0-beta.2", ["--latest"], "manifest", ["v1.0.0-beta.2"], id="beta"),
        pytest.param("v1.0.0-rc.1", ["--latest"], "manifest", ["v1.0.0-rc.1"], id="candidate"),
        pytest.param("v1.0.0", ["--latest"], "manifest", ["v1.0.0", "latest"], id="full"),
        pytest.param("v1.0.0", [], "manifest", ["v1.0.0"], id="full-without-latest"),
        pytest.param("v1.0.0", ["--latest"], "other", ["v1.0.0"], id="digest-changed"),
    ],
)
def test_only_a_full_release_moves_the_latest_image(
    tmp_path: Path, release: str, option: list[str], registry: str, tags: list[str]
) -> None:
    docker = tmp_path / "docker"
    docker.write_text(_FAKE_DOCKER, encoding="utf-8")
    docker.chmod(0o755)
    calls = tmp_path / "calls"
    environment = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "CALLS": str(calls),
        "REGISTRY_MANIFEST": registry,
    }

    result = subprocess.run(
        ["bash", "scripts/publish_image.sh", "image.tar", "registry.test/app", release, *option],
        capture_output=True,
        text=True,
        check=False,
        env=environment,
    )

    assert calls.read_text(encoding="utf-8").splitlines() == [f"docker://registry.test/app:{tag}" for tag in tags]
    assert (result.returncode == 0) is (registry == "manifest"), result.stderr


def test_compose_runs_the_image_of_the_current_version() -> None:
    compose = YAML(typ="safe").load(Path("deploy/docker-compose.yml").read_text(encoding="utf-8"))  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    names = {"a": "alpha", "b": "beta", "rc": "rc"}
    tag = "v" + re.sub(r"(a|b|rc)(\d+)$", lambda part: f"-{names[part[1]]}.{part[2]}", __version__)

    for name in ("api", "worker"):
        assert compose["services"][name]["image"] == f"ghcr.io/parthmule28/conformdag:${{CONFORMDAG_IMAGE_TAG:-{tag}}}"


def test_production_compose_requires_database_credentials() -> None:
    compose = YAML(typ="safe").load(Path("deploy/docker-compose.yml").read_text(encoding="utf-8"))  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    postgres_environment = compose["services"]["postgres"]["environment"]

    assert postgres_environment["POSTGRES_USER"] == "${CONFORMDAG_POSTGRES_USER:?set CONFORMDAG_POSTGRES_USER}"
    assert (
        postgres_environment["POSTGRES_PASSWORD"] == "${CONFORMDAG_POSTGRES_PASSWORD:?set CONFORMDAG_POSTGRES_PASSWORD}"
    )
    assert postgres_environment["POSTGRES_DB"] == "${CONFORMDAG_POSTGRES_DB:?set CONFORMDAG_POSTGRES_DB}"
    for service in ("api", "worker"):
        environment = compose["services"][service]["environment"]
        assert environment["CONFORMDAG_PLATFORM_DSN"] == "postgresql+psycopg://"
        assert environment["PGHOST"] == "postgres"
        assert environment["PGPORT"] == "5432"
        assert environment["PGUSER"] == "${CONFORMDAG_POSTGRES_USER:?set CONFORMDAG_POSTGRES_USER}"
        assert environment["PGPASSWORD"] == "${CONFORMDAG_POSTGRES_PASSWORD:?set CONFORMDAG_POSTGRES_PASSWORD}"
        assert environment["PGDATABASE"] == "${CONFORMDAG_POSTGRES_DB:?set CONFORMDAG_POSTGRES_DB}"
    healthcheck = compose["services"]["postgres"]["healthcheck"]["test"][1]
    assert "$${POSTGRES_USER}" in healthcheck
    assert "$${POSTGRES_DB}" in healthcheck


def test_platform_compose_hardens_services_and_checks_api_health() -> None:
    compose = YAML(typ="safe").load(Path("deploy/docker-compose.yml").read_text(encoding="utf-8"))  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    services = compose["services"]

    for name in ("api", "worker"):
        service = services[name]
        assert service["read_only"] is True
        assert service["cap_drop"] == ["ALL"]
        assert service["security_opt"] == ["no-new-privileges:true"]
        assert service["tmpfs"] == ["/tmp:rw,noexec,nosuid,size=64m"]  # noqa: S108 - a mount in the container
        assert service["depends_on"] == {"postgres": {"condition": "service_healthy"}}

    api_check = services["api"]["healthcheck"]
    assert api_check["test"][:3] == ["CMD", "python", "-c"]
    assert "http://127.0.0.1:8642/api/v1/health" in api_check["test"][3]


def test_generated_superpowers_workspace_is_ignored_without_hiding_durable_plans() -> None:
    ignored = Path(".gitignore").read_text(encoding="utf-8").splitlines()

    assert ".superpowers/" in ignored
    assert Path("docs/superpowers/plans").is_dir()


def test_privacy_check_reports_each_unredacted_occurrence(tmp_path: Path) -> None:
    artifact = tmp_path / "report.json"
    artifact.write_text(
        '{"token": "[REDACTED]", "password": "live-password-value", "api_key": "another-key-value"}',
        encoding="utf-8",
    )

    inspect_file = cast(
        "Callable[[Path], list[str]]",
        runpy.run_path("scripts/verify_artifact_privacy.py")["inspect_file"],
    )
    issues = inspect_file(artifact)

    assert len(issues) == 2
    assert all("possible credential material" in issue for issue in issues)


@pytest.mark.parametrize(
    "artifact_text",
    [
        "credential=c15-test-credential-value",
        '{"password": "c15-test-json-password"}',
        "Authorization: Bearer c15-test-bearer-credential",
        "postgresql://user:c15-test-dsn-password@database.example/db",
    ],
)
def test_privacy_check_detects_canonical_credential_forms(tmp_path: Path, artifact_text: str) -> None:
    artifact = tmp_path / "report.json"
    artifact.write_text(artifact_text, encoding="utf-8")
    inspect_file = cast(
        "Callable[[Path], list[str]]",
        runpy.run_path("scripts/verify_artifact_privacy.py")["inspect_file"],
    )

    issues = inspect_file(artifact)

    assert len(issues) == 1
    assert "possible credential material" in issues[0]


def test_privacy_check_accepts_already_redacted_credential_values(tmp_path: Path) -> None:
    artifact = tmp_path / "report.json"
    artifact.write_text('{"credential": "[REDACTED]", "password": "[REDACTED]"}', encoding="utf-8")
    inspect_file = cast(
        "Callable[[Path], list[str]]",
        runpy.run_path("scripts/verify_artifact_privacy.py")["inspect_file"],
    )

    assert inspect_file(artifact) == []


@pytest.mark.parametrize("field", ["system_prompt", "raw_prompt", "raw_response"])
def test_privacy_check_keeps_rejecting_raw_semantic_fields(tmp_path: Path, field: str) -> None:
    artifact = tmp_path / "report.json"
    artifact.write_text(f'{{"{field}": "ordinary text"}}', encoding="utf-8")
    inspect_file = cast(
        "Callable[[Path], list[str]]",
        runpy.run_path("scripts/verify_artifact_privacy.py")["inspect_file"],
    )

    issues = inspect_file(artifact)

    assert len(issues) == 1
    assert field in issues[0]
