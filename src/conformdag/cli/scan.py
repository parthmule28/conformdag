"""Scan command and CLI-specific execution adapters."""

import json
from pathlib import Path
from urllib.parse import urlsplit

import typer

from conformdag.application import (
    BaselineInput,
    RuntimeExecutionError,
    RuntimeExecutor,
    ScanInputError,
    ScanOptions,
    ScanOverrides,
    execute_scan,
    resolve_effective_configuration,
)
from conformdag.config import SEMANTIC_API_KEY_ENV, semantic_api_key
from conformdag.models import AirflowProfile, ProjectConfig, ProjectRuntimeConfig, RuntimeObservation, ScanReport
from conformdag.policy import PolicyValidationError
from conformdag.runtime import RuntimePhaseError, build_runtime_manifest, execute_runtime
from conformdag.scan import preview_model_context as build_model_context_preview
from conformdag.security.filesystem import PathOutsideRootError, resolve_inside
from conformdag.semantic import CachedSemanticProvider, OpenAICompatibleProvider, SemanticCache
from conformdag.semantic.cache import semantic_cache_lock_path

from .common import (
    BASELINE_OPTION,
    NO_EVIDENCE_OPTION,
    PREVIEW_MODEL_CONTEXT_OPTION,
    RUNTIME_IMAGE_OPTION,
    RUNTIME_OPTION,
    SEMANTIC_BASE_URL_OPTION,
    SEMANTIC_MODEL_OPTION,
    SEMANTIC_OPTION,
    SEMANTIC_STRUCTURED_OUTPUT_OPTION,
    emit_text,
)
from .common import fail as _fail
from .presentation import (
    parse_report_format,
    present_scan_report,
    render_context_preview,
    validate_scan_destination,
)


class _CliRuntimeExecutor:
    """Adapt the CLI's existing runtime boundary to the application protocol."""

    def validate(
        self,
        root: Path,
        config: ProjectRuntimeConfig,
        include: list[str],
        exclude: list[str],
    ) -> None:
        try:
            build_runtime_manifest(root, config, [], include, exclude)
        except RuntimePhaseError as exc:
            raise ScanInputError(str(exc)) from exc

    def execute(
        self,
        root: Path,
        config: ProjectRuntimeConfig,
        policy_ids: list[str],
        include: list[str],
        exclude: list[str],
    ) -> tuple[list[RuntimeObservation], str]:
        try:
            return execute_runtime(root, config, policy_ids, include, exclude)
        except RuntimePhaseError as exc:
            raise RuntimeExecutionError(str(exc)) from exc


def _validate_semantic_base_url(value: str) -> str:
    parsed = urlsplit(value)
    if not parsed.hostname or parsed.scheme not in {"http", "https"}:
        raise ValueError("semantic base URL must be an absolute HTTP(S) URL")
    if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("semantic base URL must use HTTPS except for a loopback endpoint")
    return value


def _note_undecided_phases(project: ProjectConfig, *, semantic: bool | None, runtime_requested: bool) -> None:
    """Say which option starts a phase that the project file asks for and the caller did not decide."""
    if project.semantic.enabled and semantic is None:
        typer.echo(
            "note: conformdag.yaml sets semantic.enabled, but semantic review starts only with --semantic",
            err=True,
        )
    if project.runtime.enabled and not runtime_requested:
        typer.echo(
            "note: conformdag.yaml sets runtime.enabled, but runtime analysis starts only with "
            "--runtime or --runtime-image",
            err=True,
        )


def _requirement(needed: str, *, unused_setting: str | None) -> str:
    """Describe a missing semantic input, naming a project setting that would not have supplied it."""
    message = f"semantic evaluation requires {needed}"
    if unused_setting is not None:
        message += f"; the {unused_setting} setting in conformdag.yaml is not used"
    return message


def _repository_cache_path(root: Path, configured: Path) -> Path:
    """Resolve the semantic cache the repository names; it and its lock file must stay inside the repository."""
    try:
        cache_path = resolve_inside(root, configured)
        resolve_inside(root, semantic_cache_lock_path(cache_path))
    except PathOutsideRootError:
        raise ValueError("semantic.cache_path leads outside the repository") from None
    return cache_path


def scan(
    path: Path = Path("."),
    policy_pack: Path | None = None,
    output: Path | None = None,
    format: str = "json",
    no_evidence: bool = NO_EVIDENCE_OPTION,
    preview_model_context: bool = PREVIEW_MODEL_CONTEXT_OPTION,
    runtime: AirflowProfile | None = RUNTIME_OPTION,
    runtime_image: str | None = RUNTIME_IMAGE_OPTION,
    semantic: bool | None = SEMANTIC_OPTION,
    semantic_base_url: str | None = SEMANTIC_BASE_URL_OPTION,
    semantic_model: str | None = SEMANTIC_MODEL_OPTION,
    semantic_structured_output: bool | None = SEMANTIC_STRUCTURED_OUTPUT_OPTION,
    baseline: Path | None = BASELINE_OPTION,
) -> None:
    """Analyze sources and render JSON, SARIF, HTML, or terminal output."""
    try:
        report_format = parse_report_format(format)
        validate_scan_destination(report_format, output)
    except ValueError as exc:
        _fail(exc)
    if preview_model_context and (
        runtime is not None or runtime_image is not None or semantic is True or output is not None
    ):
        _fail(ValueError("--preview-model-context cannot be combined with runtime, semantic, or output"))
    root = path.resolve()
    try:
        effective = resolve_effective_configuration(
            root,
            invocation_overrides=ScanOverrides(
                policy_pack=policy_pack,
                airflow_profile=runtime,
                runtime_image=runtime_image,
                semantic_enabled=semantic,
                semantic_base_url=semantic_base_url or None,
                semantic_model=semantic_model or None,
                semantic_structured_output=semantic_structured_output,
            ),
            invocation_working_directory=Path.cwd(),
        )
        if preview_model_context:
            preview = build_model_context_preview(root, effective.resolved_policy_pack)
            emit_text(render_context_preview(preview))
            return
        config = effective.project
        semantic_config = effective.semantic
        runtime_config = effective.runtime
        _note_undecided_phases(config, semantic=semantic, runtime_requested=runtime_config.enabled)
        provider = None
        provider_name = None
        if semantic_config.enabled:
            selected_base_url = semantic_config.base_url
            if not selected_base_url:
                unused = "semantic.base_url" if config.semantic.base_url else None
                raise ValueError(_requirement("--semantic-base-url", unused_setting=unused))
            selected_base_url = _validate_semantic_base_url(selected_base_url)
            if not semantic_config.model:
                raise ValueError("semantic evaluation requires semantic.model or --semantic-model")
            api_key = semantic_api_key()
            if not api_key:
                unused = "semantic.api_key_env" if config.semantic.api_key_env != SEMANTIC_API_KEY_ENV else None
                raise ValueError(_requirement(f"environment variable {SEMANTIC_API_KEY_ENV}", unused_setting=unused))
            direct_provider = OpenAICompatibleProvider(
                selected_base_url,
                semantic_config.model,
                api_key,
                native_structured_output=semantic_config.native_structured_output,
            )
            provider = CachedSemanticProvider(
                direct_provider,
                SemanticCache(_repository_cache_path(root, semantic_config.cache_path)),
                semantic_config.model,
                {
                    "temperature": semantic_config.temperature,
                    "max_output_tokens": semantic_config.max_output_tokens,
                    "native_structured_output": semantic_config.native_structured_output,
                },
            )
            # Keep connection credentials out of the report's provider identity.
            provider_name = urlsplit(selected_base_url).netloc.rsplit("@", 1)[-1]

        baseline_input = None
        if baseline is not None:
            try:
                baseline_report = ScanReport.model_validate(json.loads(baseline.read_text(encoding="utf-8")))
            except (OSError, ValueError) as exc:
                _fail(ValueError(f"cannot load baseline report {baseline}: {exc}"))
            if baseline_report.complete is not True:
                _fail(ValueError(f"baseline report {baseline} is incomplete and cannot be used"))
            baseline_input = BaselineInput(report=baseline_report)

        runtime_executor: RuntimeExecutor | None = _CliRuntimeExecutor() if runtime_config.enabled else None
        execution = execute_scan(
            ScanOptions(repository_root=root),
            effective,
            semantic_provider=provider,
            semantic_provider_name=provider_name if semantic_config.enabled else None,
            runtime_executor=runtime_executor,
            baseline=baseline_input,
        )
        report = execution.report
    except (PolicyValidationError, RuntimePhaseError, ScanInputError, ValueError) as exc:
        _fail(exc)

    present_scan_report(
        report,
        report_format,
        destination=output,
        no_evidence=no_evidence,
    )
