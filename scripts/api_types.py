"""Generate and check the committed OpenAPI and TypeScript API artifacts."""

from __future__ import annotations

import argparse
import copy
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import cast

type JSONValue = None | bool | int | float | str | list[JSONValue] | dict[str, JSONValue]
type JSONObject = dict[str, JSONValue]

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"
GENERATED = FRONTEND / "src" / "generated"
OPENAPI_JSON = GENERATED / "openapi.json"
API_SCHEMA_TYPES = GENERATED / "api-schema.ts"

FALLBACK_METHODS = frozenset({"delete", "get", "head", "patch", "post", "put"})
FALLBACK_OPERATION_IDS = {
    "/api": "_api_fallback_api_get",
    "/api/{rest}": "_api_fallback_api__rest__get",
}
FALLBACK_GENERATOR_IDS = {
    "/api": {method: f"conformdag_api_fallback_root_{method}" for method in FALLBACK_METHODS},
    "/api/{rest}": {method: f"conformdag_api_fallback_rest_{method}" for method in FALLBACK_METHODS},
}
_ENV_ALLOWLIST = ("PATH", "HOME", "TMPDIR", "TMP", "TEMP", "LANG", "LC_ALL", "SYSTEMROOT", "WINDIR")


def _clean_environment(*, python_path: str | None = None) -> dict[str, str]:
    """Keep process execution deterministic and exclude operator secrets/proxies."""
    environment = {name: os.environ[name] for name in _ENV_ALLOWLIST if name in os.environ}
    environment["PYTHONHASHSEED"] = "0"
    environment["PYTHONUTF8"] = "1"
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    if python_path is not None:
        environment["PYTHONPATH"] = python_path
    return environment


def export_openapi() -> bytes:
    """Export the live app in a fresh empty cwd with hash seed zero and no secrets."""
    with tempfile.TemporaryDirectory(prefix="conformdag-openapi-export-") as directory:
        command = [sys.executable, str(ROOT / "scripts" / "export_openapi.py"), "--worker"]
        try:
            result = subprocess.run(
                command,
                check=True,
                cwd=directory,
                env=_clean_environment(python_path=str(ROOT / "src")),
                capture_output=True,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            if isinstance(exc, subprocess.CalledProcessError):
                detail = exc.stderr.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"OpenAPI exporter failed: {detail or exc}") from exc
            raise RuntimeError(f"could not start OpenAPI exporter: {exc}") from exc
    raw = result.stdout
    try:
        parsed = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"OpenAPI exporter returned invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("OpenAPI exporter did not return an object")
    if not raw.endswith(b"\n") or b"\r" in raw:
        raise RuntimeError("OpenAPI exporter output must use UTF-8 LF with a trailing newline")
    return raw


def _check_local_references(value: JSONValue, location: str = "$") -> None:
    """Reject remote or malformed references before the local-only generator runs."""
    if isinstance(value, dict):
        reference = value.get("$ref")
        if reference is not None and (not isinstance(reference, str) or not reference.startswith("#/")):
            raise ValueError(f"non-local OpenAPI reference at {location}: {reference!r}")
        for key, child in value.items():
            _check_local_references(child, f"{location}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _check_local_references(child, f"{location}[{index}]")


def _validate_unique_parameters(document: JSONObject) -> None:
    """Enforce operation/path parameter uniqueness without relaxing generator lint."""
    paths_value = document.get("paths")
    if not isinstance(paths_value, dict):
        raise ValueError("OpenAPI document is missing its paths object")
    for path, path_value in paths_value.items():
        if not isinstance(path_value, dict):
            raise ValueError(f"invalid OpenAPI path item: {path!r}")
        path_parameters = path_value.get("parameters", [])
        if not isinstance(path_parameters, list):
            raise ValueError(f"path parameters must be a list: {path}")
        for method, operation_value in path_value.items():
            if method in {"parameters", "summary", "description", "servers", "$ref"}:
                continue
            if not isinstance(operation_value, dict):
                raise ValueError(f"invalid operation at {path} {method}")
            operation_parameters = operation_value.get("parameters", [])
            if not isinstance(operation_parameters, list):
                raise ValueError(f"operation parameters must be a list: {path} {method}")
            seen: set[tuple[str, str]] = set()
            for parameter in [*path_parameters, *operation_parameters]:
                if not isinstance(parameter, dict):
                    raise ValueError(f"invalid parameter at {path} {method}")
                if "$ref" in parameter:
                    ref = parameter["$ref"]
                    if not isinstance(ref, str) or not ref.startswith("#/"):
                        raise ValueError(f"non-local parameter reference at {path} {method}: {ref!r}")
                    identity = ("$ref", ref)
                else:
                    name = parameter.get("name")
                    location = parameter.get("in")
                    if not isinstance(name, str) or not isinstance(location, str):
                        raise ValueError(f"parameter requires string name/in at {path} {method}")
                    identity = (name, location)
                if identity in seen:
                    raise ValueError(f"duplicate operation parameter at {path} {method}: {identity}")
                seen.add(identity)


def project_for_types(raw: object) -> JSONObject:
    """Make only the approved fallback operationId edits on a deep copy."""
    if not isinstance(raw, dict):
        raise ValueError("OpenAPI document must be an object")
    document = cast("JSONObject", raw)
    _check_local_references(document)
    _validate_unique_parameters(document)
    projected = copy.deepcopy(document)
    paths_value = projected.get("paths")
    if not isinstance(paths_value, dict):
        raise ValueError("OpenAPI document is missing its paths object")

    for path, expected_id in FALLBACK_OPERATION_IDS.items():
        path_value = paths_value.get(path)
        if not isinstance(path_value, dict):
            raise ValueError(f"expected fallback path is missing: {path}")
        methods = {method for method in path_value if method not in {"parameters", "summary", "description"}}
        if methods != set(FALLBACK_METHODS):
            raise ValueError(f"unexpected methods at fallback {path}: {sorted(methods)}")
        for method, generated_id in FALLBACK_GENERATOR_IDS[path].items():
            operation_value = path_value.get(method)
            if not isinstance(operation_value, dict):
                raise ValueError(f"invalid fallback operation: {path} {method}")
            if operation_value.get("operationId") != expected_id:
                raise ValueError(f"unexpected fallback operationId at {path} {method}")
            operation_value["operationId"] = generated_id

    operation_ids: dict[str, str] = {}
    for path, path_value in paths_value.items():
        if not isinstance(path_value, dict):
            raise ValueError(f"invalid OpenAPI path item: {path}")
        for method, operation_value in path_value.items():
            if method in {"parameters", "summary", "description", "servers", "$ref"}:
                continue
            if not isinstance(operation_value, dict):
                raise ValueError(f"invalid operation at {path} {method}")
            operation_id = operation_value.get("operationId")
            if not isinstance(operation_id, str):
                raise ValueError(f"operation has no string operationId at {path} {method}")
            previous = operation_ids.get(operation_id)
            if previous is not None:
                raise ValueError(f"duplicate operationId {operation_id!r} at {previous} and {path} {method}")
            operation_ids[operation_id] = f"{path} {method}"
    return projected


def _serialized_json(document: JSONObject) -> bytes:
    return (json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def generate_types(projected: JSONObject) -> bytes:
    """Generate types from an in-memory, already projected local OpenAPI document."""
    script = FRONTEND / "scripts" / "generate-api-types.mjs"
    try:
        result = subprocess.run(
            ["node", str(script)],
            check=True,
            cwd=FRONTEND,
            env=_clean_environment(),
            input=_serialized_json(projected),
            capture_output=True,
        )
    except OSError as exc:
        raise RuntimeError(f"could not start openapi-typescript: {exc}") from exc
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"openapi-typescript failed: {detail or exc}") from exc
    generated = result.stdout
    try:
        generated.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuntimeError("openapi-typescript output is not UTF-8") from exc
    if not generated.endswith(b"\n") or b"\r" in generated:
        raise RuntimeError("openapi-typescript output must use LF with a trailing newline")
    return generated


def build_artifacts() -> dict[Path, bytes]:
    """Build both artifacts fully in memory before any checked-in path is touched."""
    raw = export_openapi()
    parsed: object = json.loads(raw)
    if not isinstance(parsed, dict):
        raise RuntimeError("OpenAPI exporter did not return an object")
    projected = project_for_types(cast("JSONObject", parsed))
    return {
        OPENAPI_JSON: raw,
        API_SCHEMA_TYPES: generate_types(projected),
    }


def stale_outputs(expected: dict[Path, bytes]) -> list[Path]:
    """Return missing or byte-stale generated outputs without modifying them."""
    return [path for path, content in expected.items() if not path.is_file() or path.read_bytes() != content]


def _redirect_outputs(expected: dict[Path, bytes], output_dir: Path | None) -> dict[Path, bytes]:
    if output_dir is None:
        return expected
    return {output_dir / path.name: content for path, content in expected.items()}


def _write_outputs(expected: dict[Path, bytes]) -> None:
    """Stage every output first, then atomically replace only the designated files."""
    paths = list(expected)
    if not paths:
        return
    parents = {path.parent for path in paths}
    if len(parents) != 1:
        raise ValueError("generated API artifacts must share one output directory")
    output_dir = paths[0].parent
    output_dir.mkdir(parents=True, exist_ok=True)
    staged: dict[Path, Path] = {}
    originals = {path: path.read_bytes() if path.exists() else None for path in paths}
    committed: list[Path] = []
    try:
        for path, content in expected.items():
            descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=output_dir)
            temp_path = Path(temporary)
            staged[path] = temp_path
            with os.fdopen(descriptor, "wb") as file:
                file.write(content)
        for path in paths:
            os.replace(staged[path], path)
            committed.append(path)
    except OSError as exc:
        for path in reversed(committed):
            original = originals[path]
            if original is None:
                path.unlink(missing_ok=True)
            else:
                descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.rollback.", dir=output_dir)
                with os.fdopen(descriptor, "wb") as file:
                    file.write(original)
                os.replace(temporary, path)
        raise RuntimeError(f"could not update generated API artifacts: {exc}") from exc
    finally:
        for temporary in staged.values():
            temporary.unlink(missing_ok=True)


def run_update(output_dir: Path | None = None) -> None:
    """Update outputs only after export, projection, and generation all succeed."""
    expected = _redirect_outputs(build_artifacts(), output_dir)
    _write_outputs(expected)


def run_check(output_dir: Path | None = None) -> None:
    """Regenerate both outputs in memory and report drift without writing files."""
    expected = _redirect_outputs(build_artifacts(), output_dir)
    stale = stale_outputs(expected)
    if stale:
        rendered = ", ".join(str(path) for path in stale)
        raise SystemExit(f"stale generated API artifacts (run the API type update command): {rendered}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="verify both generated files without updating them")
    arguments = parser.parse_args()
    if arguments.check:
        run_check()
    else:
        run_update()


if __name__ == "__main__":
    main()
