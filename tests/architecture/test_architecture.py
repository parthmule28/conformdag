"""The import-layering validator: what it rejects, how it fails, and the state of the real tree."""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Protocol, cast

import pytest

_REPOSITORY = Path(__file__).resolve().parents[2]
_SCRIPT = _REPOSITORY / "scripts" / "verify_architecture.py"


class Verifier(Protocol):
    """Typed surface of the standalone validator script."""

    AllowedImport: Callable[[str, str, str], object]
    FRAMEWORKS: frozenset[str]
    LAYERS: dict[str, str]
    RULES: dict[str, frozenset[str]]

    def check(self, root: Path, exceptions: Sequence[object] = ...) -> list[str]: ...


def _load_verifier() -> Verifier:
    spec = importlib.util.spec_from_file_location("conformdag_verify_architecture", _SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load the architecture validator: {_SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclass looks its module up here
    spec.loader.exec_module(module)
    return cast("Verifier", module)


verifier = _load_verifier()


def _package(root: Path, files: dict[str, str]) -> Path:
    """Write files under ``root/src/conformdag`` and make every directory a package."""
    package = root / "src" / "conformdag"
    package.mkdir(parents=True)
    for name, source in files.items():
        path = package / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    for directory in [package, *(entry for entry in package.rglob("*") if entry.is_dir())]:
        (directory / "__init__.py").touch()
    return root


def _check(root: Path, files: dict[str, str]) -> list[str]:
    return verifier.check(_package(root, files), exceptions=())


def _run(*arguments: str, cwd: Path = _REPOSITORY) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_SCRIPT), *arguments], cwd=cwd, check=False, capture_output=True, text=True
    )


def test_allowed_imports_pass(tmp_path: Path) -> None:
    files = {
        "models/report.py": "import logging\nimport platform\n",
        "security/redaction.py": "import re\n",
        "analysis/discovery.py": "from conformdag.security import redaction\n",
        "scan.py": "from conformdag import __version__\nfrom .analysis import discovery\n",
        "application/scan.py": (
            "from typing import TYPE_CHECKING\n"
            "from conformdag.scan import scan_repository\n"
            "if TYPE_CHECKING:\n"
            "    from conformdag.models import report\n"
        ),
        "cli/app.py": (
            "import typer\nimport uvicorn\nimport sqlalchemy\n"
            "from conformdag.platform import app\nfrom conformdag.benchmark import run\n"
        ),
        "benchmark/__init__.py": "",
        "platform/app.py": "from fastapi import FastAPI\nfrom starlette.types import Scope\n",
        "platform/routes/scans.py": "import fastapi\nfrom conformdag.platform.services import scans\n",
        "platform/services/scans.py": (
            "from sqlalchemy.orm import Session\nfrom conformdag.platform.persistence import models\n"
        ),
        "platform/persistence/models.py": "import sqlalchemy\n",
        "platform/migrations/env.py": "from alembic import context\n",
        "semantic/provider.py": "import httpx\n",
        "agent/pr.py": "import httpx\n",
        "runtime/docker.py": "import docker\n",
    }

    assert _check(tmp_path, files) == []


@pytest.mark.parametrize(
    ("source", "line", "imported"),
    [
        ("import conformdag.platform.db\n", 1, "conformdag.platform.db"),
        ("import conformdag.platform.db as database\n", 1, "conformdag.platform.db"),
        ("from conformdag.platform import db\n", 1, "conformdag.platform.db"),
        ("from conformdag.platform.db import ScanRow\n", 1, "conformdag.platform.db"),
        ("from conformdag import platform\n", 1, "conformdag.platform"),
        ("from .. import platform\n", 1, "conformdag.platform"),
        ("from ..platform import db\n", 1, "conformdag.platform.db"),
        ("def load():\n    from conformdag.platform import db\n", 2, "conformdag.platform.db"),
        (
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from conformdag.platform import db\n",
            3,
            "conformdag.platform.db",
        ),
        ('import importlib\nimportlib.import_module("conformdag.platform.db")\n', 2, "conformdag.platform.db"),
        ('from importlib import import_module\nimport_module("conformdag.platform.db")\n', 2, "conformdag.platform.db"),
        ('__import__("conformdag.platform.db")\n', 1, "conformdag.platform.db"),
        ('import importlib\nimportlib.import_module(name="conformdag.platform.db")\n', 2, "conformdag.platform.db"),
        ('__import__(name="conformdag.platform.db")\n', 1, "conformdag.platform.db"),
    ],
    ids=[
        "import",
        "import-as",
        "from-package-import-module",
        "from-module-import-name",
        "from-root-import-package",
        "relative-package",
        "relative-module",
        "inside-function",
        "type-checking",
        "importlib-import-module",
        "imported-import-module",
        "dunder-import",
        "importlib-import-module-keyword",
        "dunder-import-keyword",
    ],
)
def test_each_import_form_is_reported(tmp_path: Path, source: str, line: int, imported: str) -> None:
    violations = _check(tmp_path, {"checks/evaluate.py": source, "platform/db.py": ""})

    assert violations == [
        f"src/conformdag/checks/evaluate.py:{line}: checks imports {imported} (rule: checks must not import platform)"
    ]


def test_relative_import_in_a_package_init_starts_at_that_package(tmp_path: Path) -> None:
    violations = _check(
        tmp_path,
        {"platform/routes/__init__.py": "from ..persistence import models\n", "platform/persistence/models.py": ""},
    )

    assert violations == [
        "src/conformdag/platform/routes/__init__.py:1: platform.routes imports conformdag.platform.persistence.models "
        "(rule: platform.routes must not import platform.persistence)"
    ]


def test_a_package_without_an_init_file_still_resolves(tmp_path: Path) -> None:
    root = _package(
        tmp_path,
        {
            "platform/routes/scans.py": "from conformdag.platform import migrations\n",
            "platform/migrations/env.py": "",
        },
    )
    (root / "src" / "conformdag" / "platform" / "migrations" / "__init__.py").unlink()

    assert verifier.check(root, exceptions=()) == [
        "src/conformdag/platform/routes/scans.py:1: platform.routes imports conformdag.platform.migrations "
        "(rule: platform.routes must not import platform.persistence)"
    ]


_OUTWARD = (
    "typer",
    "fastapi",
    "starlette",
    "sqlalchemy",
    "alembic",
    "conformdag.platform",
    "conformdag.cli",
    "conformdag.agent",
)


@pytest.mark.parametrize(
    ("module", "imported"),
    [
        # Core and application never import transport frameworks or adapters.
        *[("application/scan.py", target) for target in _OUTWARD],
        *[("scan.py", target) for target in _OUTWARD],
        ("scan.py", "conformdag.benchmark"),
        # Analysis and checks never import platform.
        ("analysis/discovery.py", "conformdag.platform.app"),
        ("checks/common.py", "conformdag.platform.persistence.models"),
        # Models import no adapter and no higher layer.
        ("models/report.py", "conformdag.security"),
        ("models/report.py", "conformdag.checks"),
        ("models/report.py", "conformdag.application"),
        ("models/report.py", "conformdag.platform"),
        ("models/report.py", "httpx"),
        ("models/report.py", "docker"),
        # Security imports nothing from platform, agent, cli or application.
        ("security/redaction.py", "conformdag.platform"),
        ("security/redaction.py", "conformdag.agent"),
        ("security/redaction.py", "conformdag.cli"),
        ("security/redaction.py", "conformdag.application"),
        # Platform persistence never imports the layers above it.
        ("platform/persistence/scans.py", "conformdag.platform.routes"),
        ("platform/persistence/scans.py", "conformdag.platform.services"),
        ("platform/persistence/scans.py", "conformdag.platform.app"),
        ("platform/persistence/scans.py", "conformdag.platform.worker"),
        ("platform/persistence/scans.py", "conformdag.platform.runner"),
        # Framework ownership.
        ("platform/demo.py", "typer"),
        ("agent/pr.py", "fastapi"),
        ("cli/app.py", "alembic"),
        ("agent/pr.py", "sqlalchemy"),
        # Services do not serialize HTTP and routes do not own SQL or evaluation.
        ("platform/services/scans.py", "fastapi"),
        ("platform/services/scans.py", "conformdag.platform.contracts"),
        ("platform/services/scans.py", "conformdag.checks"),
        ("platform/routes/scans.py", "sqlalchemy"),
        ("platform/routes/scans.py", "conformdag.platform.persistence.models"),
        ("platform/routes/scans.py", "conformdag.scan"),
        # The worker owns no finding semantics; the runner starts no second scan.
        ("platform/worker.py", "conformdag.gates"),
        ("platform/runner.py", "conformdag.scan"),
        # The inward direction holds inside the core too.
        ("scan.py", "conformdag.application"),
        ("checks/common.py", "conformdag.policy"),
    ],
)
def test_layer_rules_reject_the_import(tmp_path: Path, module: str, imported: str) -> None:
    violations = _check(tmp_path, {module: f"import {imported}\n"})

    assert len(violations) == 1, violations
    assert violations[0].startswith(f"src/conformdag/{module}:1: ")
    assert f" imports {imported} (rule: " in violations[0]


def test_every_rule_names_a_real_layer_or_framework() -> None:
    layers = set(verifier.LAYERS.values())

    assert set(verifier.RULES) == layers
    # A misspelt target would switch its rule off without any other sign.
    assert {target for row in verifier.RULES.values() for target in row} <= layers | verifier.FRAMEWORKS


def test_third_party_violation_names_the_layers_that_may_import_it(tmp_path: Path) -> None:
    violations = _check(tmp_path, {"application/scan.py": "from fastapi.responses import Response\n"})

    assert violations == [
        "src/conformdag/application/scan.py:1: application imports fastapi.responses "
        "(rule: only platform.app, platform.routes may import fastapi)"
    ]


def test_modules_outside_every_layer_are_violations(tmp_path: Path) -> None:
    violations = _check(tmp_path, {"shortcut.py": "", "extras/tool.py": "", "platform/helpers.py": ""})

    rule = "(rule: every module under src/conformdag belongs to a layer)"
    assert violations == [
        f"src/conformdag/extras/__init__.py:1: conformdag.extras is in no layer {rule}",
        f"src/conformdag/extras/tool.py:1: conformdag.extras.tool is in no layer {rule}",
        f"src/conformdag/platform/helpers.py:1: conformdag.platform.helpers is in no layer {rule}",
        f"src/conformdag/shortcut.py:1: conformdag.shortcut is in no layer {rule}",
    ]


def test_violations_are_ordered_by_path_then_line(tmp_path: Path) -> None:
    violations = _check(
        tmp_path,
        {"scan.py": "import typer\n", "application/scan.py": "\n" * 8 + "import typer\nimport fastapi\n"},
    )

    assert [violation.split(": ")[0] for violation in violations] == [
        "src/conformdag/application/scan.py:9",
        "src/conformdag/application/scan.py:10",
        "src/conformdag/scan.py:1",
    ]


def test_an_exception_covers_only_its_own_importer_and_target(tmp_path: Path) -> None:
    root = _package(
        tmp_path,
        {
            "compat/cli.py": "from conformdag.cli import policy\nfrom conformdag.cli import app\n",
            "compat/checks.py": "from conformdag.cli import policy\n",
            "cli/app.py": "",
            "cli/policy.py": "",
        },
    )
    allowed = verifier.AllowedImport("conformdag.compat.cli", "conformdag.cli.policy", "historical alias")

    assert verifier.check(root, exceptions=[allowed]) == [
        "src/conformdag/compat/checks.py:1: compat imports conformdag.cli.policy (rule: compat must not import cli)",
        "src/conformdag/compat/cli.py:2: compat imports conformdag.cli.app (rule: compat must not import cli)",
    ]


@pytest.mark.parametrize(
    "source", ["", "from conformdag.models import report\n"], ids=["import-removed", "import-now-allowed"]
)
def test_an_exception_that_suppresses_nothing_is_an_error(tmp_path: Path, source: str) -> None:
    root = _package(tmp_path, {"scan.py": source, "models/report.py": ""})
    stale = verifier.AllowedImport("conformdag.scan", "conformdag.models.report", "no longer needed")

    assert verifier.check(root, exceptions=[stale]) == [
        "stale exception: conformdag.scan -> conformdag.models.report suppresses no violation; remove it"
    ]


def test_missing_package_is_bad_input(tmp_path: Path) -> None:
    result = _run(str(tmp_path))

    assert result.returncode == 2
    assert "src/conformdag" in result.stderr


def test_unparsable_file_is_bad_input(tmp_path: Path) -> None:
    result = _run(str(_package(tmp_path, {"models/report.py": "def broken(:\n"})))

    assert result.returncode == 2
    assert "src/conformdag/models/report.py:1:" in result.stderr


def test_relative_import_beyond_the_package_is_bad_input(tmp_path: Path) -> None:
    result = _run(str(_package(tmp_path, {"scan.py": "from ... import platform\n"})))

    assert result.returncode == 2
    assert "src/conformdag/scan.py:1: relative import beyond the top-level package" in result.stderr


def test_the_repository_has_no_violations() -> None:
    result = _run()

    assert result.returncode == 0, result.stderr


def test_violations_planted_in_a_copy_of_the_repository_are_reported(tmp_path: Path) -> None:
    shutil.copytree(_REPOSITORY / "src", tmp_path / "src", ignore=shutil.ignore_patterns("__pycache__", "static"))
    plants = {
        "application/scan.py": "import fastapi",
        "checks/evaluate.py": "def _planted():\n    from conformdag.platform import db",
        "newthing.py": "VALUE = 1",
        "policy/editing.py": "import typer",
    }
    for name, code in plants.items():
        with (tmp_path / "src" / "conformdag" / name).open("a", encoding="utf-8") as stream:
            stream.write(f"\n{code}\n")

    result = _run(str(tmp_path))

    assert result.returncode == 1
    assert [re.sub(r":\d+: ", ": ", line) for line in result.stderr.splitlines()] == [
        "src/conformdag/application/scan.py: application imports fastapi "
        "(rule: only platform.app, platform.routes may import fastapi)",
        "src/conformdag/checks/evaluate.py: checks imports conformdag.platform.db "
        "(rule: checks must not import platform)",
        "src/conformdag/newthing.py: conformdag.newthing is in no layer "
        "(rule: every module under src/conformdag belongs to a layer)",
        "src/conformdag/policy/editing.py: policy imports typer (rule: only cli may import typer)",
    ]
