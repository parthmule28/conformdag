"""Regression tests for the generated OpenAPI snapshots and TypeScript types."""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Protocol, cast

import pytest


class ApiTypesModule(Protocol):
    """Typed surface of the standalone generator script."""

    def export_openapi(self) -> bytes: ...

    def project_for_types(self, raw: dict[str, object]) -> dict[str, object]: ...

    def generate_types(self, projected: dict[str, object]) -> bytes: ...

    def stale_outputs(self, expected: dict[Path, bytes]) -> list[Path]: ...

    def build_artifacts(self) -> dict[Path, bytes]: ...

    def run_update(self, output_dir: Path | None = None) -> None: ...

    def run_check(self, output_dir: Path | None = None) -> None: ...


_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "api_types.py"
_SPEC = importlib.util.spec_from_file_location("conformdag_api_types", _SCRIPT)
if _SPEC is None or _SPEC.loader is None:
    raise RuntimeError(f"could not load API type generator script: {_SCRIPT}")
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)
api_types = cast("ApiTypesModule", _MODULE)
_FRONTEND = Path(__file__).resolve().parents[1] / "frontend"
_GENERATOR_READY = (
    shutil.which("node") is not None and (_FRONTEND / "node_modules" / "openapi-typescript" / "package.json").is_file()
)
_requires_generator = pytest.mark.skipif(
    not _GENERATOR_READY,
    reason="install frontend development dependencies with npm ci to run generator integration tests",
)


def _fallback_operation_ids(document: dict[str, object]) -> dict[tuple[str, str], str]:
    paths = cast("dict[str, object]", document["paths"])
    found: dict[tuple[str, str], str] = {}
    for path in ("/api", "/api/{rest}"):
        operations = cast("dict[str, object]", paths[path])
        for method, operation_value in operations.items():
            operation = cast("dict[str, object]", operation_value)
            found[(path, method)] = cast("str", operation["operationId"])
    return found


def test_openapi_export_is_seeded_isolated_and_complete(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PYTHONHASHSEED", "random")
    monkeypatch.setenv("CONFORMDAG_PLATFORM_TOKEN", "must-not-enter-the-export")
    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", "postgresql://must-not-be-used")
    monkeypatch.setenv("CONFORMDAG_WORKSPACE", "/must-not-be-loaded/workspace.yaml")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "conformdag-workspace.yaml").write_text("must-not-be-loaded: [", encoding="utf-8")

    first = api_types.export_openapi()
    second = api_types.export_openapi()

    assert first == second
    assert first.endswith(b"\n")
    assert b"must-not-enter-the-export" not in first
    document = cast("dict[str, object]", json.loads(first))
    assert len(cast("dict[str, object]", document["paths"])) == 22
    assert (
        len(
            cast(
                "dict[str, object]",
                cast("dict[str, object]", document["components"])["schemas"],
            )
        )
        == 76
    )
    raw_ids = set(_fallback_operation_ids(document).values())
    assert raw_ids == {"_api_fallback_api_get", "_api_fallback_api__rest__get"}


def test_projection_changes_only_the_twelve_known_fallback_operation_ids() -> None:
    raw_bytes = api_types.export_openapi()
    raw = cast("dict[str, object]", json.loads(raw_bytes))
    untouched = copy.deepcopy(raw)

    projected = api_types.project_for_types(raw)

    assert raw == untouched
    assert set(cast("dict[str, object]", projected["paths"])) == set(cast("dict[str, object]", raw["paths"]))
    assert projected["components"] == raw["components"]
    raw_ids = _fallback_operation_ids(raw)
    projected_ids = _fallback_operation_ids(projected)
    assert len(projected_ids) == 12
    expected_ids = {
        (path, method): f"conformdag_api_fallback_{suffix}_{method}"
        for path, suffix in (("/api", "root"), ("/api/{rest}", "rest"))
        for method in ("delete", "get", "head", "patch", "post", "put")
    }
    assert projected_ids == expected_ids
    assert set(raw_ids.values()) == {"_api_fallback_api_get", "_api_fallback_api__rest__get"}
    assert all(raw_ids[key] != projected_ids[key] for key in raw_ids)
    normalized = copy.deepcopy(projected)
    normalized_paths = cast("dict[str, object]", normalized["paths"])
    for (path, method), operation_id in raw_ids.items():
        cast("dict[str, object]", cast("dict[str, object]", normalized_paths[path])[method])["operationId"] = (
            operation_id
        )
    assert normalized == raw


def test_projection_fails_closed_on_unexpected_duplicate_operation_ids() -> None:
    raw = cast("dict[str, object]", json.loads(api_types.export_openapi()))
    paths = cast("dict[str, object]", raw["paths"])
    health = cast("dict[str, object]", cast("dict[str, object]", paths["/api/v1/health"])["get"])
    overview = cast("dict[str, object]", cast("dict[str, object]", paths["/api/v1/overview"])["get"])
    overview["operationId"] = cast("str", health["operationId"])

    with pytest.raises(ValueError, match="duplicate operationId"):
        api_types.project_for_types(raw)


def test_projection_rejects_nonlocal_references() -> None:
    raw = cast("dict[str, object]", json.loads(api_types.export_openapi()))
    schemas = cast("dict[str, object]", cast("dict[str, object]", raw["components"])["schemas"])
    schemas["InjectedExternalReference"] = {"$ref": "https://example.invalid/schema.json"}

    with pytest.raises(ValueError, match="non-local"):
        api_types.project_for_types(raw)


def test_projection_rejects_duplicate_parameters() -> None:
    raw = cast("dict[str, object]", json.loads(api_types.export_openapi()))
    paths = cast("dict[str, object]", raw["paths"])
    operation = cast("dict[str, object]", cast("dict[str, object]", paths["/api/v1/overview"])["get"])
    parameters = cast("list[object]", operation["parameters"])
    parameters.append(copy.deepcopy(parameters[0]))

    with pytest.raises(ValueError, match="duplicate operation parameter"):
        api_types.project_for_types(raw)


@pytest.mark.parametrize("duplicate_kind", ["operationId", "parameters"])
@_requires_generator
def test_redocly_generator_config_rejects_duplicate_ids_and_parameters(duplicate_kind: str) -> None:
    raw = cast("dict[str, object]", json.loads(api_types.export_openapi()))
    projected = api_types.project_for_types(raw)
    paths = cast("dict[str, object]", projected["paths"])
    health = cast("dict[str, object]", cast("dict[str, object]", paths["/api/v1/health"])["get"])
    overview = cast("dict[str, object]", cast("dict[str, object]", paths["/api/v1/overview"])["get"])
    if duplicate_kind == "operationId":
        health["operationId"] = overview["operationId"]
    else:
        parameters = cast("list[object]", overview["parameters"])
        parameters.append(copy.deepcopy(parameters[0]))

    with pytest.raises(RuntimeError, match="openapi-typescript failed"):
        api_types.generate_types(projected)


@_requires_generator
def test_empty_unconstrained_context_object_generates_unknown_dictionary() -> None:
    raw = cast("dict[str, object]", json.loads(api_types.export_openapi()))
    projected = api_types.project_for_types(raw)
    generated = api_types.generate_types(projected).decode("utf-8")

    assert generated.startswith("/**\n * This file was auto-generated by openapi-typescript.")
    assert "ctx?: Record<string, unknown>;" in generated
    assert "ctx?: Record<string, never>;" not in generated
    assert "GateUpsertRequest:" in generated
    assert 'type: "no-new-findings";' in generated
    assert "matching_findings?: number;" in generated
    assert "PolicyUpsertRequest:" in generated
    assert "check_config?: {" in generated
    assert "configuration?: {" in generated
    assert "tags?: string[] | null;" in generated
    assert "[key: string]: unknown;" in generated
    assert "export enum " not in generated
    assert "additionalProperties" not in generated
    empty_objects = [location for location, value in _walk(raw) if _is_unconstrained_object(value)]
    assert empty_objects == ["$.components.schemas.ValidationError.properties.ctx"]


def _walk(value: object, location: str = "$") -> list[tuple[str, object]]:
    found = [(location, value)]
    if isinstance(value, dict):
        mapping = cast("dict[str, object]", value)
        for key, child in mapping.items():
            found.extend(_walk(child, f"{location}.{key}"))
    elif isinstance(value, list):
        sequence = cast("list[object]", value)
        for index, child in enumerate(sequence):
            found.extend(_walk(child, f"{location}[{index}]"))
    return found


def _is_unconstrained_object(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    schema = cast("dict[str, object]", value)
    return schema.get("type") == "object" and not any(
        key in schema for key in ("properties", "additionalProperties", "allOf", "anyOf", "oneOf")
    )


@pytest.mark.parametrize(
    ("changed_name", "changed_content"),
    [
        ("openapi.json", None),
        ("api-schema.ts", None),
        ("openapi.json", b"stale snapshot\n"),
        ("api-schema.ts", b"stale types\n"),
    ],
)
def test_check_reports_each_missing_or_stale_output_independently(
    tmp_path: Path, changed_name: str, changed_content: bytes | None
) -> None:
    json_path = tmp_path / "openapi.json"
    types_path = tmp_path / "api-schema.ts"
    expected = {json_path: b'{"openapi":"3.1.0"}\n', types_path: b"export interface paths {}\n"}
    for path, content in expected.items():
        path.write_bytes(content)
    changed_path = tmp_path / changed_name
    if changed_content is None:
        changed_path.unlink()
    else:
        changed_path.write_bytes(changed_content)
    before = {path: path.read_bytes() if path.exists() else None for path in (json_path, types_path)}

    stale = api_types.stale_outputs(expected)

    assert stale == [changed_path]
    assert {path: path.read_bytes() if path.exists() else None for path in (json_path, types_path)} == before


@pytest.mark.parametrize("failure_stage", ["exporter", "generator"])
def test_exporter_or_generator_failure_does_not_mutate_existing_outputs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure_stage: str
) -> None:
    json_path = tmp_path / "openapi.json"
    types_path = tmp_path / "api-schema.ts"
    json_path.write_bytes(b"existing snapshot\n")
    types_path.write_bytes(b"existing types\n")
    before = {path: path.read_bytes() for path in (json_path, types_path)}
    real_exporter = api_types.export_openapi

    if failure_stage == "exporter":

        def fail_export() -> bytes:
            raise RuntimeError("simulated export failure")

        monkeypatch.setattr(api_types, "export_openapi", fail_export)
        failure_message = "simulated export failure"
    else:

        def fail_generation(_document: dict[str, object]) -> bytes:
            raise RuntimeError("simulated generator failure")

        monkeypatch.setattr(api_types, "export_openapi", real_exporter)
        monkeypatch.setattr(api_types, "generate_types", fail_generation)
        failure_message = "simulated generator failure"

    with pytest.raises(RuntimeError, match=failure_message):
        api_types.run_update(tmp_path)

    assert {path: path.read_bytes() for path in before} == before


def test_check_failure_does_not_repair_or_mutate_outputs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    json_path = tmp_path / "openapi.json"
    types_path = tmp_path / "api-schema.ts"
    json_path.write_bytes(b"stale snapshot\n")
    types_path.write_bytes(b"stale types\n")
    before = {path: path.read_bytes() for path in (json_path, types_path)}
    monkeypatch.setattr(
        api_types,
        "build_artifacts",
        lambda: {json_path: b"fresh snapshot\n", types_path: b"fresh types\n"},
    )

    with pytest.raises(SystemExit, match="stale generated API artifacts"):
        api_types.run_check()

    assert {path: path.read_bytes() for path in before} == before


def test_successful_check_does_not_rewrite_outputs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    json_path = tmp_path / "openapi.json"
    types_path = tmp_path / "api-schema.ts"
    expected = {json_path: b"fresh snapshot\n", types_path: b"fresh types\n"}
    for path, content in expected.items():
        path.write_bytes(content)
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino) for path in expected}
    monkeypatch.setattr(api_types, "build_artifacts", lambda: expected)

    api_types.run_check(tmp_path)

    assert {path: (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino) for path in expected} == before


def test_update_writes_both_artifacts_after_build_succeeds(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    json_path = tmp_path / "openapi.json"
    types_path = tmp_path / "api-schema.ts"
    expected = {json_path: b"fresh snapshot\n", types_path: b"fresh types\n"}
    monkeypatch.setattr(api_types, "build_artifacts", lambda: expected)

    api_types.run_update(tmp_path)

    assert {path: path.read_bytes() for path in expected} == expected


@_requires_generator
def test_check_command_works_from_another_cwd_and_ambient_seed(tmp_path: Path) -> None:
    environment = os.environ.copy()
    environment["PYTHONHASHSEED"] = "random"
    environment["CONFORMDAG_PLATFORM_TOKEN"] = "must-not-enter-the-export"

    result = subprocess.run(
        [sys.executable, str(_SCRIPT), "--check"],
        check=False,
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
