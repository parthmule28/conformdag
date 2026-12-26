"""Keep the configuration reference aligned with concrete environment consumers."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

_REPOSITORY = Path(__file__).resolve().parents[2]
_CONFIGURATION_DOC = Path("docs/configuration.md")
_VARIABLE_NAME = r"CONFORMDAG_[A-Z0-9_]+|POSTGRES_SUPERUSER_PASSWORD|XDG_CACHE_HOME"
_VARIABLE = re.compile(rf"(?:{_VARIABLE_NAME})")
_WORKFLOW_REFERENCE = re.compile(
    r"(?:^\s*(?=[A-Z][A-Z0-9_]*\s*:)|(?<!\$)\$\{?|\b(?:vars|secrets)\."
    r"""|\bos\.environ(?:\[|\.get\()["']|\bgithub_env\.write\(f["'](?=[A-Z][A-Z0-9_]*=))"""
    rf"({_VARIABLE_NAME})\b"
)
_COMPOSE_INTERPOLATION = re.compile(r"(?<!\$)\$\{([A-Z][A-Z0-9_]*)")
_MISE_INTERPOLATION = re.compile(r"(?<!\$)\$([A-Z][A-Z0-9_]*)")
_DYNAMIC_AGENT_KEY_DEFAULT = ("CONFORMDAG_AGENT_API_KEY_ENV", "CONFORMDAG_MODEL_API_KEY")


def _is_os_environ(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "environ"
        and isinstance(node.value, ast.Name)
        and node.value.id == "os"
    )


def _environment_getter(node: ast.Call) -> bool:
    function = node.func
    if not isinstance(function, ast.Attribute):
        return False
    if function.attr == "get" and _is_os_environ(function.value):
        return True
    return function.attr == "getenv" and isinstance(function.value, ast.Name) and function.value.id == "os"


def _literal_name(node: ast.expr, constants: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    return None


def _add_reference(
    root: Path,
    references: dict[str, list[str]],
    name: str,
    source: Path,
    line: int,
) -> None:
    if _VARIABLE.fullmatch(name):
        reference = f"{source.relative_to(root)}:{line}"
        if reference not in references.setdefault(name, []):
            references[name].append(reference)


def _python_references(root: Path) -> dict[str, list[str]]:
    sources = sorted([*root.joinpath("src").rglob("*.py"), *root.joinpath("scripts").rglob("*.py")])
    parsed = {source: ast.parse(source.read_text(encoding="utf-8")) for source in sources}
    constants: dict[str, str] = {}
    for tree in parsed.values():
        for node in tree.body:
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                for target in node.targets:
                    if isinstance(target, ast.Name) and _VARIABLE.fullmatch(node.value.value):
                        constants[target.id] = node.value.value
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
                and _VARIABLE.fullmatch(node.value.value)
            ):
                constants[node.target.id] = node.value.value

    references: dict[str, list[str]] = {}
    for source, tree in parsed.items():
        for node in tree.body:
            if not isinstance(node, ast.Assign) or not isinstance(node.value, (ast.List, ast.Tuple)):
                continue
            if not any(isinstance(target, ast.Name) and target.id == "_ENV_ALLOWLIST" for target in node.targets):
                continue
            for item in node.value.elts:
                if isinstance(item, ast.Constant) and isinstance(item.value, str):
                    _add_reference(root, references, item.value, source, node.lineno)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _environment_getter(node) and node.args:
                name = _literal_name(node.args[0], constants)
                if name is not None:
                    _add_reference(root, references, name, source, node.lineno)
                if name == _DYNAMIC_AGENT_KEY_DEFAULT[0] and len(node.args) > 1:
                    fallback = _literal_name(node.args[1], constants)
                    if fallback == _DYNAMIC_AGENT_KEY_DEFAULT[1]:
                        _add_reference(root, references, fallback, source, node.lineno)
            elif isinstance(node, ast.Subscript) and _is_os_environ(node.value) and isinstance(node.ctx, ast.Load):
                name = _literal_name(node.slice, constants)
                if name is not None:
                    _add_reference(root, references, name, source, node.lineno)
    return references


def _text_references(root: Path, relative: Path, pattern: re.Pattern[str]) -> dict[str, list[str]]:
    source = root / relative
    references: dict[str, list[str]] = {}
    if not source.is_file():
        return references
    for line_number, line in enumerate(source.read_text(encoding="utf-8").splitlines(), start=1):
        if line.lstrip().startswith("#"):
            continue
        for name in {match.group(1) for match in pattern.finditer(line)}:
            references.setdefault(name, []).append(f"{relative}:{line_number}")
    return references


def _merge_references(target: dict[str, list[str]], other: dict[str, list[str]]) -> None:
    for name, locations in other.items():
        target.setdefault(name, []).extend(locations)


def _consumer_references(root: Path) -> dict[str, list[str]]:
    references = _python_references(root)
    _merge_references(
        references,
        _text_references(root, Path("deploy/docker-compose.yml"), _COMPOSE_INTERPOLATION),
    )
    _merge_references(references, _text_references(root, Path("mise.toml"), _MISE_INTERPOLATION))
    workflows = root / ".github" / "workflows"
    for workflow in sorted([*workflows.glob("*.yml"), *workflows.glob("*.yaml")]):
        _merge_references(references, _text_references(root, workflow.relative_to(root), _WORKFLOW_REFERENCE))
    return references


def _documented_names(root: Path) -> tuple[set[str], list[str]]:
    source = root / _CONFIGURATION_DOC
    if not source.is_file():
        return set(), []
    names: set[str] = set()
    problems: list[str] = []
    for line_number, line in enumerate(source.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.startswith("|"):
            continue
        columns = [column.strip() for column in line.strip("|").split("|")]
        if not columns:
            continue
        match = re.fullmatch(r"`([A-Z][A-Z0-9_]*)`", columns[0])
        if match is None:
            continue
        name = match.group(1)
        names.add(name)
        if len(columns) != 5 or any(not column for column in columns[1:]):
            problems.append(f"{_CONFIGURATION_DOC}:{line_number}: {name} needs a where/default/required/secret cell")
    return names, problems


def _assert_inventory_consistent(root: Path) -> None:
    consumers = _consumer_references(root)
    documented, malformed_rows = _documented_names(root)
    missing = sorted(set(consumers) - documented)
    unused = sorted(documented - set(consumers))
    if not (missing or unused or malformed_rows):
        return
    details = ["configuration inventory drift:"]
    if missing:
        details.append("  consumers without a row:")
        details.extend(f"    {name}: {', '.join(consumers[name])}" for name in missing)
    if unused:
        details.append(f"  rows without a consumer: {', '.join(unused)}")
    details.extend(f"  malformed row: {problem}" for problem in malformed_rows)
    raise AssertionError("\n".join(details))


def _scratch_inventory(root: Path) -> Path:
    source = root / "src" / "conformdag" / "settings.py"
    source.parent.mkdir(parents=True)
    source.write_text('import os\n\nos.environ.get("CONFORMDAG_PLATFORM_DSN")\n', encoding="utf-8")
    docs = root / _CONFIGURATION_DOC
    docs.parent.mkdir(parents=True)
    docs.write_text(
        "| `CONFORMDAG_PLATFORM_DSN` | API and worker | unset | API and worker startup | Yes |\n",
        encoding="utf-8",
    )
    return docs


def test_configuration_reference_matches_all_environment_consumers() -> None:
    _assert_inventory_consistent(_REPOSITORY)


def test_inventory_rejects_a_consumer_without_a_documented_row(tmp_path: Path) -> None:
    _scratch_inventory(tmp_path)
    _assert_inventory_consistent(tmp_path)
    source = tmp_path / "src" / "conformdag" / "settings.py"
    source.write_text(
        source.read_text(encoding="utf-8") + 'os.environ.get("CONFORMDAG_UNDOCUMENTED")\n',
        encoding="utf-8",
    )

    with pytest.raises(AssertionError, match="CONFORMDAG_UNDOCUMENTED"):
        _assert_inventory_consistent(tmp_path)


def test_inventory_rejects_a_documented_row_without_a_consumer(tmp_path: Path) -> None:
    docs = _scratch_inventory(tmp_path)
    docs.write_text(
        docs.read_text(encoding="utf-8") + "| `CONFORMDAG_UNUSED` | API | unset | never | No |\n",
        encoding="utf-8",
    )

    with pytest.raises(AssertionError, match="CONFORMDAG_UNUSED"):
        _assert_inventory_consistent(tmp_path)


def test_inventory_counts_workflow_inputs_but_not_comments_or_diagnostics(tmp_path: Path) -> None:
    _scratch_inventory(tmp_path)
    workflow = tmp_path / ".github" / "workflows" / "ci.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(
        """\
# Example: ${{ vars.CONFORMDAG_STALE }}
jobs:
  run:
    if: ${{ vars.CONFORMDAG_ENABLED == 'true' }}
    env:
      CONFORMDAG_STAGE: test
    steps:
      - run: |
          echo "CONFORMDAG_OLD_NAME is no longer used"
          run-check "$CONFORMDAG_TASK_INPUT"
          github_env.write(f"CONFORMDAG_TEST_POSTGRES_DSN={dsn}\\n")
""",
        encoding="utf-8",
    )

    assert set(_consumer_references(tmp_path)) == {
        "CONFORMDAG_ENABLED",
        "CONFORMDAG_PLATFORM_DSN",
        "CONFORMDAG_STAGE",
        "CONFORMDAG_TASK_INPUT",
        "CONFORMDAG_TEST_POSTGRES_DSN",
    }
