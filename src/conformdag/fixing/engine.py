"""Verify-by-rescan fix orchestration over an isolated patched copy."""

from __future__ import annotations

import ast
import io
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ruamel.yaml import YAML

from conformdag.analysis import ParseIssueCode, discover_python_files
from conformdag.analysis.discovery import decode_source, parser_text
from conformdag.checks.registry import AUTOFIX_KINDS, PROPOSED_ONLY_KINDS
from conformdag.config import load_project_config
from conformdag.fixing.codemods import (
    CodemodRefusal,
    generate_spans,
    timedelta_import_span,
)
from conformdag.fixing.specs import EditSpan, apply_spans, render_diff_bytes, render_unified_diff
from conformdag.models import (
    EnforcementType,
    Finding,
    FindingStatus,
    ProjectConfig,
    RemediationAction,
    ScanReport,
)
from conformdag.policy import resolve_configured_policy_pack, select_policy_pack
from conformdag.scan import scan_repository

MAX_FIX_ITERATIONS = 3
_CHANGED_ON_DISK = "the file changed on disk after the scan; it was not overwritten"


def _empty_patches() -> list[FilePatch]:
    return []


def _empty_strings() -> list[str]:
    return []


def _empty_proposed_moves() -> list[ProposedMove]:
    return []


def _empty_not_fixable() -> list[NotFixable]:
    return []


def _empty_residuals() -> list[ResidualFailure]:
    return []


@dataclass(frozen=True)
class FilePatch:
    """A verified patch for one file, with its deterministic unified diff.

    ``original`` and ``updated`` are the whole file, with its own line ends and byte
    order mark; ``codec`` turns them into the file's bytes.
    """

    path: str
    original: str
    updated: str
    diff: str
    codec: str = "utf-8"

    @property
    def diff_bytes(self) -> bytes:
        """The diff of the file's bytes, which ``git apply`` needs when the file is not UTF-8."""
        return render_diff_bytes(self.path, self.original.encode(self.codec), self.updated.encode(self.codec))


@dataclass(frozen=True)
class _Source:
    """One source file as it was read before the scan."""

    data: bytes
    codec: str
    text: str


def _read_source(path: Path) -> _Source:
    data = path.read_bytes()
    codec, text = decode_source(data)
    return _Source(data, codec, text)


@dataclass(frozen=True)
class ProposedMove:
    """A proposed-only structural move diff that is never applied."""

    path: str
    diff: str
    policy_id: str


@dataclass(frozen=True)
class NotFixable:
    """A finding the fixability matrix marks as manual."""

    policy_id: str
    path: str
    fix_kind: str
    reason: str


@dataclass(frozen=True)
class ResidualFailure:
    """A fixable finding whose patch failed generation or verification."""

    policy_id: str
    path: str
    fix_kind: str
    iterations: int
    reason: str = ""


@dataclass
class FixOutcome:
    """Complete fix-engine result for one run."""

    apply: bool
    initial_report: ScanReport
    patches: list[FilePatch] = field(default_factory=_empty_patches)
    applied_files: list[str] = field(default_factory=_empty_strings)
    proposed_moves: list[ProposedMove] = field(default_factory=_empty_proposed_moves)
    not_fixable: list[NotFixable] = field(default_factory=_empty_not_fixable)
    residuals: list[ResidualFailure] = field(default_factory=_empty_residuals)
    verification_report: ScanReport | None = None

    @property
    def clean(self) -> bool:
        return not self.residuals


def _is_autofix_target(finding: Finding) -> bool:
    payload = finding.fix
    return (
        finding.status is FindingStatus.FAIL
        and not finding.suppressed
        and finding.enforcement is EnforcementType.DETERMINISTIC
        and payload is not None
        and payload.action is not RemediationAction.MANUAL
        and payload.fix_kind in AUTOFIX_KINDS
    )


def _autofix_targets_by_file(report: ScanReport) -> dict[str, list[Finding]]:
    targets: dict[str, list[Finding]] = {}
    for finding in report.findings:
        if finding.location.file is None or not _is_autofix_target(finding):
            continue
        targets.setdefault(finding.location.file.as_posix(), []).append(finding)
    return targets


def run_fix(
    repository_root: Path,
    policy_pack: Path | None = None,
    *,
    apply: bool = False,
    max_iterations: int = MAX_FIX_ITERATIONS,
) -> FixOutcome:
    """Scan, generate deterministic patches, verify by re-scan, and optionally apply.

    The engine never mutates the repository during verification: patches are
    applied to an isolated temporary copy that is re-scanned with the same scan
    engine until clean or ``max_iterations`` is reached. Only verified patches
    are returned, and only verified patches are written when ``apply`` is set.

    Args:
        repository_root: Root of the repository to scan and fix.
        policy_pack: Explicit policy pack path or bundled alias; defaults to the
            project configuration's pack.
        apply: Write verified patches to the real sources when True.
        max_iterations: Upper bound on patch-and-rescan refinement rounds.

    Returns:
        A complete FixOutcome with verified patches, proposed-only moves,
        not-fixable findings, and residual failures.
    """
    root = repository_root.resolve()
    config = load_project_config(root / "conformdag.yaml")
    pack_path = resolve_configured_policy_pack(
        policy_pack if policy_pack is not None else config.scan.policy_pack,
        scan_root=root,
        from_cli=policy_pack is not None,
    )
    _ = select_policy_pack(pack_path, root)

    files, discovery_issues = discover_python_files(
        root,
        config.scan.include,
        config.scan.exclude,
        config.scan.follow_internal_symlinks,
    )
    sources = {source.relative_path: _read_source(source.path) for source in files}
    # A file that cannot be decoded joins the verification copy, where it fails the scan as a syntax error does.
    undecodable = {
        issue.path: (root / issue.path).read_bytes()
        for issue in discovery_issues
        if issue.code is ParseIssueCode.INVALID_SOURCE
    }
    initial_report = scan_repository(root, pack_path)

    outcome = FixOutcome(apply=apply, initial_report=initial_report)
    _record_not_fixable(outcome, initial_report)
    _record_proposed_moves(outcome, {relative: source.text for relative, source in sources.items()})

    targets = _autofix_targets_by_file(initial_report)
    if targets:
        verified, residuals, verification = _verify_patches(
            config, pack_path, sources, undecodable, initial_report, max_iterations
        )
        outcome.residuals = residuals
        outcome.verification_report = verification
        _finalize_patches(outcome, sources, verified)
        if apply and outcome.patches:
            _write_patches(root, outcome, sources, targets)
    return outcome


def _patch_candidates(
    original: dict[str, str],
    patched: dict[str, str],
    open_targets: dict[str, list[Finding]],
    iteration: int,
) -> tuple[dict[str, str], list[ResidualFailure]]:
    """Generate patched content for every open target file from its current text.

    Findings are applied one at a time against the accumulated file text, so
    each codemod anchors on the content produced by the previous edit and
    generated spans never collide across findings. Any conflicting span set
    discards the whole file candidate into a residual.
    """
    candidates: dict[str, str] = {}
    residuals: list[ResidualFailure] = []
    for relative, findings in sorted(open_targets.items()):
        source = patched.get(relative, original.get(relative))
        if source is None:
            continue
        current = source
        candidate: str | None = None
        for finding in findings:
            payload = finding.fix
            reason = ""
            result = None
            content = parser_text(current)
            try:
                result = generate_spans(content, payload) if payload is not None else None
            except SyntaxError as exc:
                # The parser's message can quote the source.
                line = f" (line {exc.lineno})" if exc.lineno else ""
                reason = f"codemod could not parse the current source{line}"
            except CodemodRefusal as exc:
                reason = str(exc)
            if result is None:
                residuals.append(
                    ResidualFailure(
                        policy_id=finding.policy_id,
                        path=relative,
                        fix_kind=payload.fix_kind if payload else "unknown",
                        iterations=iteration,
                        reason=reason,
                    )
                )
                continue
            finding_spans, import_needed = result
            if import_needed:
                import_span = timedelta_import_span(content)
                if import_span not in finding_spans:
                    finding_spans = [*finding_spans, import_span]
            try:
                current = apply_spans(current, _dedup_spans(finding_spans))
            except ValueError as exc:
                residuals.append(
                    ResidualFailure(
                        policy_id=",".join(sorted({finding.policy_id for finding in findings})),
                        path=relative,
                        fix_kind=",".join(sorted({finding.fix.fix_kind for finding in findings if finding.fix})),
                        iterations=iteration,
                        reason=str(exc),
                    )
                )
                candidate = None
                break
            candidate = current
        if candidate is not None:
            candidates[relative] = candidate
    return candidates, residuals


def _write_problem(source: _Source, updated: str) -> str | None:
    """Return why ``updated`` cannot be written without changing anything else, or None."""
    try:
        if source.text.encode(source.codec) != source.data:
            return f"the {source.codec} codec does not write this file back byte for byte"
        data = updated.encode(source.codec)
    except UnicodeEncodeError as exc:
        return f"the file's encoding ({source.codec}) cannot represent {exc.object[exc.start]!r}"
    try:
        reread = decode_source(data)
    except ValueError:
        return "Python could not read the patched file in its declared encoding"
    if reread != (source.codec, updated):
        return "Python would read the patched file in another encoding"
    return None


def _refuse_unwritable(
    candidates: dict[str, str],
    sources: Mapping[str, _Source],
    open_targets: dict[str, list[Finding]],
    iteration: int,
) -> list[ResidualFailure]:
    """Drop the candidates that cannot be written faithfully and report their findings."""
    refused: list[ResidualFailure] = []
    for relative in sorted(candidates):
        reason = _write_problem(sources[relative], candidates[relative])
        if reason is not None:
            del candidates[relative]
            refused.extend(_residuals(relative, open_targets[relative], iteration, reason))
    return refused


def _verify_patches(
    config: ProjectConfig,
    pack_path: Path,
    sources: Mapping[str, _Source],
    undecodable: Mapping[str, bytes],
    initial_report: ScanReport,
    max_iterations: int,
) -> tuple[dict[str, str], list[ResidualFailure], ScanReport | None]:
    """Iteratively patch and re-scan an isolated copy, keeping only verified files."""
    original = {relative: source.text for relative, source in sources.items()}
    stored = {**undecodable, **{relative: source.data for relative, source in sources.items()}}
    patched: dict[str, str] = {}
    verified: dict[str, str] = {}
    residuals: list[ResidualFailure] = []
    latest: ScanReport | None = None

    for iteration in range(1, max_iterations + 1):
        open_targets = {
            relative: findings
            for relative, findings in _autofix_targets_by_file(latest or initial_report).items()
            if relative not in verified
        }
        candidates, generation_residuals = _patch_candidates(original, patched, open_targets, iteration)
        residuals.extend(generation_residuals)
        residuals.extend(_refuse_unwritable(candidates, sources, open_targets, iteration))
        if not candidates:
            break
        patched.update(candidates)
        written = {relative: text.encode(sources[relative].codec) for relative, text in patched.items()}
        latest = _scan_patched_copy(config, pack_path, {**stored, **written})
        if latest.complete is not True:
            residuals.extend(_incomplete_verification_residuals(open_targets, set(candidates), latest, iteration))
            break
        clean_files = {relative for relative in candidates if relative not in _autofix_targets_by_file(latest)}
        verified.update((relative, patched[relative]) for relative in clean_files)
        if not set(candidates) - set(verified):
            break

    _record_unverified_residuals(patched, verified, latest, max_iterations, residuals)
    return verified, _dedup_residuals(residuals), latest


def _record_unverified_residuals(
    patched: dict[str, str],
    verified: dict[str, str],
    latest: ScanReport | None,
    max_iterations: int,
    residuals: list[ResidualFailure],
) -> None:
    if latest is None:
        return
    remaining = _autofix_targets_by_file(latest)
    for relative in sorted(set(patched) - set(verified)):
        for finding in remaining.get(relative, []):
            payload = finding.fix
            residuals.append(
                ResidualFailure(
                    policy_id=finding.policy_id,
                    path=relative,
                    fix_kind=payload.fix_kind if payload else "unknown",
                    iterations=max_iterations,
                )
            )


def _dedup_spans(spans: list[EditSpan]) -> list[EditSpan]:
    """Deduplicate identical spans so a repeated edit is applied exactly once.

    Args:
        spans: Edit spans generated for one file.

    Returns:
        The spans with identical duplicates removed; every distinct span is
        kept and stays subject to ``apply_spans`` conflict checks.
    """
    unique: list[EditSpan] = []
    for span in spans:
        if span not in unique:
            unique.append(span)
    return unique


def _incomplete_verification_residuals(
    open_targets: dict[str, list[Finding]],
    candidate_files: set[str],
    report: ScanReport,
    iteration: int,
) -> list[ResidualFailure]:
    """Convert every candidate finding into a residual when the verification scan is incomplete."""
    reason = _incomplete_reason(report)
    return [
        residual
        for relative, findings in sorted(open_targets.items())
        if relative in candidate_files
        for residual in _residuals(relative, findings, iteration, reason)
    ]


def _residuals(relative: str, findings: list[Finding], iteration: int, reason: str) -> list[ResidualFailure]:
    return [
        ResidualFailure(
            policy_id=finding.policy_id,
            path=relative,
            fix_kind=finding.fix.fix_kind if finding.fix else "unknown",
            iterations=iteration,
            reason=reason,
        )
        for finding in findings
    ]


def _incomplete_reason(report: ScanReport) -> str:
    """Name the first fatal issue of an incomplete verification scan, without its message, which can quote a file."""
    for issue in report.issues:
        if issue.fatal:
            where = f" in {issue.path.as_posix()}" if issue.path else ""
            return f"the patched copy's scan is incomplete: {issue.code}{where}"
    return "scan of the patched copy is incomplete"  # pragma: no cover - scan marks fatal issues


def _dedup_residuals(
    residuals: list[ResidualFailure],
) -> list[ResidualFailure]:
    seen: set[tuple[str, str, str]] = set()
    unique: list[ResidualFailure] = []
    for item in residuals:
        identity = (item.policy_id, item.path, item.fix_kind)
        if identity in seen:
            continue
        seen.add(identity)
        unique.append(item)
    return unique


def _project_config_text(config: ProjectConfig) -> str:
    payload: dict[str, object] = {
        "config_version": "1",
        "scan": {
            "include": config.scan.include,
            "exclude": config.scan.exclude,
            "follow_internal_symlinks": config.scan.follow_internal_symlinks,
        },
    }
    if config.runtime.airflow_version is not None:
        payload["runtime"] = {"airflow_version": config.runtime.airflow_version.value}
    stream = io.StringIO()
    yaml = YAML()
    yaml.dump(payload, stream)  # pyright: ignore[reportUnknownMemberType]
    return stream.getvalue()


def _scan_patched_copy(config: ProjectConfig, pack_path: Path, files: Mapping[str, bytes]) -> ScanReport:
    """Re-scan the isolated patched copy with the same single scan engine."""
    with tempfile.TemporaryDirectory(prefix="conformdag-verify-") as temp:
        temp_root = Path(temp)
        (temp_root / "conformdag.yaml").write_text(_project_config_text(config), encoding="utf-8")
        for relative, data in files.items():
            target = temp_root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        return scan_repository(temp_root, pack_path)


def _record_not_fixable(outcome: FixOutcome, report: ScanReport) -> None:
    for finding in report.findings:
        payload = finding.fix
        if (
            finding.status is not FindingStatus.FAIL
            or finding.suppressed
            or finding.enforcement is not EnforcementType.DETERMINISTIC
            or payload is None
            or payload.action is not RemediationAction.MANUAL
            or payload.fix_kind in PROPOSED_ONLY_KINDS
        ):
            continue
        outcome.not_fixable.append(
            NotFixable(
                policy_id=finding.policy_id,
                path=finding.location.file.as_posix() if finding.location.file else "",
                fix_kind=payload.fix_kind,
                reason=payload.hint or payload.action.value,
            )
        )


def _record_proposed_moves(outcome: FixOutcome, contents: dict[str, str]) -> None:
    for finding in outcome.initial_report.findings:
        payload = finding.fix
        relative = finding.location.file.as_posix() if finding.location.file else None
        if (
            finding.status is not FindingStatus.FAIL
            or finding.suppressed
            or payload is None
            or payload.fix_kind not in PROPOSED_ONLY_KINDS
            or payload.action is not RemediationAction.MOVE_STATEMENT
            or relative is None
            or relative not in contents
        ):
            continue
        result = generate_spans(parser_text(contents[relative]), payload)
        if result is None:
            outcome.not_fixable.append(
                NotFixable(
                    policy_id=finding.policy_id,
                    path=relative,
                    fix_kind=payload.fix_kind,
                    reason="no safe structural move could be proposed",
                )
            )
            continue
        spans, _ = result
        updated = apply_spans(contents[relative], _dedup_spans(spans))
        outcome.proposed_moves.append(
            ProposedMove(
                path=relative,
                diff=render_unified_diff(relative, contents[relative], updated),
                policy_id=finding.policy_id,
            )
        )


def _finalize_patches(
    outcome: FixOutcome,
    sources: Mapping[str, _Source],
    verified: dict[str, str],
) -> None:
    for relative in sorted(verified):
        source = sources[relative]
        if verified[relative] == source.text:
            continue
        outcome.patches.append(
            FilePatch(
                path=relative,
                original=source.text,
                updated=verified[relative],
                diff=render_unified_diff(relative, source.text, verified[relative]),
                codec=source.codec,
            )
        )


def _write_patches(
    root: Path,
    outcome: FixOutcome,
    sources: Mapping[str, _Source],
    targets: dict[str, list[Finding]],
) -> None:
    """Write the verified patches, withdrawing those whose file changed on disk."""
    updated = {patch.path: patch.updated for patch in outcome.patches}
    outcome.applied_files = _apply_verified(root, updated, sources)
    for patch in outcome.patches:
        if patch.path not in outcome.applied_files:
            outcome.residuals.extend(_residuals(patch.path, targets[patch.path], 1, _CHANGED_ON_DISK))
    outcome.patches = [patch for patch in outcome.patches if patch.path in outcome.applied_files]


def _holds(path: Path, data: bytes) -> bool:
    try:
        return path.read_bytes() == data
    except OSError:
        return False


def _apply_verified(root: Path, verified: dict[str, str], sources: Mapping[str, _Source]) -> list[str]:
    """Write verified contents after parsing each one as a final safety assertion.

    Args:
        root: Repository root to write into.
        verified: Verified per-file contents.
        sources: The files as read before the scan. A file that no longer holds those
            bytes is left alone.

    Returns:
        The sorted repository-relative paths that were written.

    Raises:
        ValueError: If any verified content is not parsable Python; in that
            case nothing is written.
    """
    for relative, content in sorted(verified.items()):
        try:
            ast.parse(parser_text(content))
        except SyntaxError as exc:
            raise ValueError(f"refusing to apply unparsable verified content for {relative}: {exc}") from exc
    written: list[str] = []
    for relative, content in sorted(verified.items()):
        source = sources[relative]
        if _holds(root / relative, source.data):
            (root / relative).write_bytes(content.encode(source.codec))
            written.append(relative)
    return written
