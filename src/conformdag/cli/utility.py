"""Workspace initialization, diagnostics, and version commands."""

import os
import shutil
from pathlib import Path

import typer

from conformdag import __version__
from conformdag.config import load_project_config
from conformdag.models import PolicyPack, ProjectConfig
from conformdag.policy import PolicyValidationError
from conformdag.policy.loading import resolve_project_policy_pack, select_scan_policy_pack

from .common import ExitCode, console


def init(path: Path = Path("."), force: bool = False) -> None:
    """Create a safe starter configuration and policy-pack scaffold."""
    root = path.resolve()
    files = {
        root / "conformdag.yaml": (
            'config_version: "1"\n'
            "scan:\n"
            "  policy_pack: policies/pack.yaml\n"
            "  include:\n"
            '    - "dags/**/*.py"\n'
            "  exclude:\n"
            '    - "**/.venv/**"\n'
            '    - "**/.git/**"\n'
            '    - "**/vendor/**"\n'
            '    - "**/generated/**"\n'
        ),
        root / "conformdag-workspace.yaml": (
            "# ConformDAG platform workspace (optional - only the platform reads this).\n"
            'schema_version: "1"\n'
            "# repositories:\n"
            "#   - name: core-dags\n"
            "#     path: ./dags-repo\n"
            "#     policy_pack: ./policies/pack.yaml\n"
            "# policy_packs:\n"
            "#   - name: org\n"
            "#     path: ./policies/pack.yaml\n"
        ),
        root / "policies" / "pack.yaml": ('schema_version: "1"\nid: default\nversion: 0.1.0\npolicies: []\n'),
        root / "standards" / "dag-authoring.md": "# DAG Authoring Standards\n",
        root / ".conformdag" / "suppressions.yaml": "suppressions: []\n",
        root / ".conformdag" / ".gitignore": (
            "# ConformDAG generates these. Commit suppressions.yaml.\n"
            "agent-verdict-cache.json\n"
            "benchmark-report.json\n"
            "benchmark-report.md\n"
            "packs/\n"
            "report.sarif\n"
            "semantic-cache.json\n"
            "semantic-cache.json.lock\n"
            ".semantic-cache.json.*.tmp\n"
        ),
    }
    for target, content in files.items():
        if target.exists() and not force:
            typer.echo(f"skipped {target}")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        typer.echo(f"created {target}")


def doctor() -> None:
    """Diagnose the local workspace: config, pack, registry, provenance, runtime."""
    root = Path.cwd()
    rows: list[tuple[str, str, str]] = []

    config: ProjectConfig | None = None
    config_path = root / "conformdag.yaml"
    try:
        # The loader sees a link even when its target is missing, so it can refuse one that leads outside.
        loaded = load_project_config(config_path) if config_path.is_symlink() or config_path.is_file() else None
        if loaded is None or not config_path.is_file():
            raise OSError(f"config file not found: {config_path}")
        config = loaded
        rows.append(("config", "PASS", "conformdag.yaml parses"))
    except (OSError, ValueError) as exc:
        rows.append(("config", "FAIL", str(exc)))

    pack: PolicyPack | None = None
    try:
        selected_pack = (
            resolve_project_policy_pack(config.scan.policy_pack, scan_root=root) if config is not None else None
        )
        pack = select_scan_policy_pack(selected_pack, root)
        rows.append(("pack", "PASS", f"{pack.id} {pack.version} ({len(pack.policies)} policies)"))
    except PolicyValidationError as exc:
        rows.append(("pack", "FAIL", str(exc)))

    if pack is not None and config is not None:
        # Loading the pack verified its provenance.
        rows.append(("provenance", "PASS", "all policy provenance resolves"))

    docker = shutil.which("docker")
    rows.append(
        (
            "docker",
            "PASS" if docker else "WARN",
            "docker binary found" if docker else "docker not found; runtime checks unavailable",
        )
    )

    dsn = os.environ.get("CONFORMDAG_PLATFORM_DSN")
    if not dsn:
        rows.append(("platform-dsn", "WARN", "CONFORMDAG_PLATFORM_DSN is not set; platform reachability not checked"))
    else:
        try:
            from sqlalchemy import create_engine
            from sqlalchemy.engine import Engine
            from sqlalchemy.exc import SQLAlchemyError
        except ImportError as exc:  # pragma: no cover - exercised without the platform extra
            rows.append(("platform-dsn", "FAIL", f"platform extra is not installed: {exc}"))
        else:
            engine: Engine | None = None
            try:
                engine = create_engine(dsn)
                with engine.connect():
                    pass
            except (ImportError, OSError, SQLAlchemyError, ValueError) as exc:
                rows.append(("platform-dsn", "FAIL", f"cannot reach configured DSN: {exc}"))
            else:
                rows.append(("platform-dsn", "PASS", "configured platform DSN is reachable"))
            finally:
                if engine is not None:
                    engine.dispose()

    for label, status, detail in rows:
        style = {"PASS": "green", "WARN": "yellow", "FAIL": "red"}[status]
        console.print(f"[{style}]{status}[/] {label}: {detail}")
    if any(status == "FAIL" for _, status, _ in rows):
        raise typer.Exit(code=ExitCode.COMMAND_FAILURE)


def version() -> None:
    """Show the installed ConformDAG version."""
    typer.echo(__version__)
