"""Verify-by-rescan fix orchestration over an isolated patched copy."""

from __future__ import annotations

import ast
import contextlib
import io
import json
import tempfile
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from ruamel.yaml import YAML

from conformdag.analysis import ParseIssueCode, discover_python_files
from conformdag.analysis.discovery import decode_source, parser_text
from conformdag.checks.registry import AUTOFIX_KINDS, PROPOSED_ONLY_KINDS
from conformdag.config import load_project_config
from conformdag.fixing.codemods import (
    CodemodRefusal,
    generate_spans,
    needs_timedelta_import,
    timedelta_import_span,
)
from conformdag.fixing.guard import PatchRefused, check_patch
from conformdag.fixing.specs import EditSpan, apply_spans, render_diff_bytes, render_unified_diff
from conformdag.models import (
    EnforcementType,
    Finding,
    FindingStatus,
    ProjectConfig,
    RemediationAction,
    RemediationPayload,
    ScanReport,
)
from conformdag.policy import resolve_configured_policy_pack
from conformdag.policy.loading import resolve_project_policy_pack, select_scan_policy_pack
from conformdag.scan import scan_repository
from conformdag.security.filesystem import PathOutsideRootError, resolve_inside

MAX_FIX_ITERATIONS = 3
_CHANGED_ON_DISK = "the file changed on disk after the scan; it was not overwritten, so run fix again"
_BY_HAND = "make the change by hand"
_STILL_REPORTED = f"still reported after the change, so this file was not changed; {_BY_HAND}"
_OWNER_NOT_FIXED = (
    "this DAG has an owner finding that is not fixed, so no owner tag is written; fix the owner, then run fix again"
)
_PROBLEMS = (FindingStatus.FAIL, FindingStatus.ERROR)


def _empty_patches() -> list[FilePatch]:
    return []


def _empty_strings() -> list[str]:
    return []


def _empty_findings() -> list[Finding]:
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
    line: int | None = None
    finding: Finding | None = field(default=None, compare=False, repr=False)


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
    # The findings of the first scan whose fix is in one of the patches.
    fixed: list[Finding] = field(default_factory=_empty_findings)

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
    pack_path = (
        resolve_project_policy_pack(config.scan.policy_pack, scan_root=root)
        if policy_pack is None
        else resolve_configured_policy_pack(policy_pack, scan_root=root, from_cli=True)
    )
    _ = select_scan_policy_pack(pack_path, root)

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
        verified, fixing, residuals, verification = _verify_patches(
            config, pack_path, sources, undecodable, initial_report, max_iterations
        )
        outcome.residuals = residuals
        outcome.verification_report = verification
        _finalize_patches(outcome, sources, verified)
        if apply and outcome.patches:
            _write_patches(root, outcome, sources, fixing)
        fixed = {id(finding) for patch in outcome.patches for finding in fixing[patch.path]}
        outcome.fixed = [finding for finding in initial_report.findings if id(finding) in fixed]
    return outcome


class _Refusal(NamedTuple):
    """A finding that got no edit, and why."""

    relative: str
    finding: Finding
    reason: str


def _owner_findings(report: ScanReport) -> dict[str, list[Finding]]:
    """Group by file the findings about a DAG's owner that the report still has, suppressed ones included."""
    return {
        relative: [finding for finding in found if finding.fix and finding.fix.fix_kind == "required-owner"]
        for relative, found in _problems_by_file(report).items()
    }


def _waits_for_the_owner(payload: RemediationPayload, unowned: list[Finding]) -> bool:
    """Return whether an edit would tag a DAG with its owner while a finding about that owner is not fixed."""
    if payload.fix_kind != "required-tags":
        return False
    tags: list[str] = json.loads(payload.value or "[]")
    return any(tag.split(":", 1)[0] == "owner" for tag in tags) and any(
        finding.fix is not None and finding.fix.target == payload.target for finding in unowned
    )


def _patch_candidates(
    original: dict[str, str],
    patched: dict[str, str],
    open_targets: dict[str, list[Finding]],
    owners: Mapping[str, list[Finding]] | None = None,
) -> tuple[dict[str, str], list[_Refusal]]:
    """Generate patched content for every open target file from its current text.

    Findings are applied one at a time against the accumulated file text, so
    each codemod anchors on the content produced by the previous edit and
    generated spans never collide across findings. No edit moves a line; the
    import that does is added after them all. A finding that gets no edit is
    returned with the reason. Any conflicting span set discards the whole file
    candidate and refuses each of its findings. ``owners`` holds the owner
    findings of the current text; a tags finding gets no owner tag for a DAG
    whose owner finding got no edit.
    """
    candidates: dict[str, str] = {}
    refusals: list[_Refusal] = []
    for relative, findings in sorted(open_targets.items()):
        source = patched.get(relative, original.get(relative))
        if source is None:
            continue
        current = source
        candidate: str | None = None
        uses_timedelta = False
        unowned = list((owners or {}).get(relative, []))
        # The owner goes in first, because the owner tag repeats it.
        for finding in sorted(findings, key=lambda item: item.fix is None or item.fix.fix_kind != "required-owner"):
            payload = finding.fix
            reason = f"no edit fits the reported call; {_BY_HAND}"
            result = None
            content = parser_text(current)
            try:
                result = generate_spans(content, payload) if payload is not None else None
            except SyntaxError as exc:
                # The parser's message can quote the source.
                line = f" (line {exc.lineno})" if exc.lineno else ""
                reason = f"codemod could not parse the current source{line}; {_BY_HAND}"
            except CodemodRefusal as exc:
                reason = str(exc)
            if result is not None and payload is not None and _waits_for_the_owner(payload, unowned):
                result, reason = None, _OWNER_NOT_FIXED
            if result is None:
                refusals.append(_Refusal(relative, finding, reason))
                continue
            finding_spans, edit_uses_timedelta = result
            try:
                current = apply_spans(current, _dedup_spans(finding_spans))
            except ValueError as exc:
                listed = {id(refusal.finding) for refusal in refusals}
                refusals.extend(
                    _Refusal(relative, item, f"{exc}; {_BY_HAND}") for item in findings if id(item) not in listed
                )
                candidate = None
                break
            candidate = current
            uses_timedelta = uses_timedelta or edit_uses_timedelta
            unowned = [other for other in unowned if other is not finding]
        if candidate is not None and uses_timedelta:
            # Added last, so that each edit above finds its call on the reported line. A candidate
            # that does not parse gets no import; the guard refuses it.
            with contextlib.suppress(SyntaxError):
                content = parser_text(candidate)
                if needs_timedelta_import(content):
                    candidate = apply_spans(candidate, [timedelta_import_span(content)])
        if candidate is not None:
            candidates[relative] = candidate
    return candidates, refusals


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


def _refuse_unwritable(candidates: dict[str, str], sources: Mapping[str, _Source]) -> dict[str, str]:
    """Drop the candidates that cannot be written faithfully and return why, by file."""
    refused: dict[str, str] = {}
    for relative in sorted(candidates):
        reason = _write_problem(sources[relative], candidates[relative])
        if reason is not None:
            del candidates[relative]
            refused[relative] = f"{reason}; {_BY_HAND}"
    return refused


def _original_line(line: int, added_line: int | None) -> int:
    """Number a line of a patched file as the scanned file does. The added import line is line 0."""
    if added_line is None or line < added_line:
        return line
    return line - 1 if line > added_line else 0


def _in_original_lines(finding: Finding, added_line: int | None) -> RemediationPayload | None:
    """Return a finding's payload with the line number the scanned file has."""
    payload = finding.fix
    if payload is None or payload.target is None:
        return payload
    line = max(1, _original_line(payload.target.line, added_line))
    return payload.model_copy(update={"target": payload.target.model_copy(update={"line": line})})


def _refuse_unreported(
    candidates: dict[str, str],
    sources: Mapping[str, _Source],
    reported: Mapping[str, list[RemediationPayload]],
    owners: Mapping[str, list[Finding]],
    added_lines: dict[str, int | None],
) -> dict[str, str]:
    """Drop the candidates that change something no finding reported, and return why, by file."""
    refused: dict[str, str] = {}
    for relative in sorted(candidates):
        try:
            added_lines[relative] = check_patch(
                sources[relative].text,
                candidates[relative],
                reported[relative],
                [finding.fix for finding in owners.get(relative, []) if finding.fix],
            )
        except PatchRefused as exc:
            del candidates[relative]
            refused[relative] = f"{exc}, so this file was not changed; {_BY_HAND}"
    return refused


def _problems_by_file(report: ScanReport) -> dict[str, list[Finding]]:
    """Group the ``FAIL`` and ``ERROR`` findings by file, suppressed ones included."""
    problems: dict[str, list[Finding]] = {}
    for finding in report.findings:
        if finding.location.file is not None and finding.status in _PROBLEMS:
            problems.setdefault(finding.location.file.as_posix(), []).append(finding)
    return problems


def _problem(finding: Finding, added_line: int | None = None) -> tuple[str, FindingStatus, int]:
    """Identify a finding by policy, status and line. Fingerprints can contain line numbers, which an import moves."""
    return finding.policy_id, finding.status, _original_line(finding.location.start_line or 0, added_line)


def _compare_findings(
    before: list[Finding], after: list[Finding], fixing: list[Finding], added_line: int | None
) -> tuple[str, list[Finding]]:
    """Compare one file's findings before and after a patch.

    Returns:
        Why the patch is not accepted, or an empty string, and the findings to fix in another pass.
    """
    reported = Counter(_problem(finding) for finding in fixing)
    known = Counter(_problem(finding) for finding in before)
    leftover = Counter(_problem(finding, added_line) for finding in after) - (known - reported)
    new = sorted(policy for policy, status, line in leftover if (policy, status, line) not in reported)
    if new:
        reason = f"the change would add a new {new[0]} finding, so this file was not changed; {_BY_HAND}"
        return reason, []
    # A later pass does not take up what was there and is not being fixed: a refused finding, or a
    # suppressed one, which the copy shows as open because it is scanned without the suppressions file.
    taken = {id(finding) for finding in fixing}
    others = {(_problem(finding), finding.explanation) for finding in before if id(finding) not in taken}
    follow_ups = [
        finding
        for finding in after
        if _is_autofix_target(finding)
        and _problem(finding, added_line) in leftover
        and (_problem(finding, added_line), finding.explanation) not in others
    ]
    return ("" if follow_ups or not leftover else _STILL_REPORTED), follow_ups


def _new_issue(initial: ScanReport, latest: ScanReport, relative: str | None) -> str | None:
    """Return the code of a fatal issue that only the re-scan has, on one file or, for None, on the run as a whole."""
    known = {(issue.code, issue.path) for issue in initial.issues if issue.fatal}
    for issue in latest.issues:
        where = issue.path.as_posix() if issue.path else None
        # EVALUATION_ERROR counts the ERROR findings, which are compared file by file.
        if issue.fatal and where == relative and (issue.code, issue.path) not in known | {("EVALUATION_ERROR", None)}:
            return issue.code
    return None


def _verify_patches(
    config: ProjectConfig,
    pack_path: Path,
    sources: Mapping[str, _Source],
    undecodable: Mapping[str, bytes],
    initial_report: ScanReport,
    max_iterations: int,
) -> tuple[dict[str, str], dict[str, list[Finding]], list[ResidualFailure], ScanReport | None]:
    """Iteratively patch and re-scan an isolated copy, keeping only verified files.

    A finding that gets no edit in the first pass is a residual and counts as a problem that was there
    before, so the other findings of its file are still fixed. A file is verified when the findings being
    fixed are gone and the re-scan shows no ``FAIL`` or ``ERROR`` finding and no fatal issue on it that
    the first scan did not show. A file that is not verified, also because a later pass refuses a finding,
    is left as it was, and each finding being fixed in it is a residual. Other files do not matter. A new
    fatal issue that names no file means the re-scan failed, so no further file is verified.

    Returns:
        The new text of each verified file, the findings each file's patch was held to, the residuals
        and the last re-scan.
    """
    original = {relative: source.text for relative, source in sources.items()}
    stored = {**undecodable, **{relative: source.data for relative, source in sources.items()}}
    patched: dict[str, str] = {}
    verified: dict[str, str] = {}
    residuals: list[ResidualFailure] = []
    latest: ScanReport | None = None
    fixing = _autofix_targets_by_file(initial_report)
    before = _problems_by_file(initial_report)
    owners = _owner_findings(initial_report)
    open_targets = fixing
    open_owners = owners
    reported: dict[str, list[RemediationPayload]] = {}
    added_lines: dict[str, int | None] = {}
    # The pass that gave up on a file and why, and the reason of each finding a later pass refused.
    given_up: dict[str, tuple[int, str]] = {}
    refused_later: dict[tuple[str, tuple[str, FindingStatus, int]], str] = {}

    for iteration in range(1, max_iterations + 1):
        candidates, refusals = _patch_candidates(original, patched, open_targets, open_owners)
        if iteration == 1:
            for refusal in refusals:
                residuals.extend(_residuals(refusal.relative, [refusal.finding], iteration, refusal.reason))
            dropped = {id(refusal.finding) for refusal in refusals}
            fixing = {path: [f for f in found if id(f) not in dropped] for path, found in fixing.items()}
            reported = {relative: [f.fix for f in findings if f.fix] for relative, findings in fixing.items()}
        else:
            # This pass builds on the edits of the earlier ones, so the file cannot keep those alone.
            for refusal in refusals:
                candidates.pop(refusal.relative, None)
                problem = _problem(refusal.finding, added_lines[refusal.relative])
                refused_later[(refusal.relative, problem)] = refusal.reason
                why = f"the {refusal.finding.policy_id} fix was refused, so this file was not changed; {_BY_HAND}"
                given_up.setdefault(refusal.relative, (iteration, why))
        unfaithful = _refuse_unwritable(candidates, sources)
        unfaithful |= _refuse_unreported(candidates, sources, reported, owners, added_lines)
        given_up |= {relative: (iteration, why) for relative, why in unfaithful.items()}
        if not candidates:
            break
        patched.update(candidates)
        written = {relative: text.encode(sources[relative].codec) for relative, text in patched.items()}
        latest = _scan_patched_copy(config, pack_path, {**stored, **written})
        if failed := _new_issue(initial_report, latest, None):
            why = f"the patched copy's scan is incomplete: {failed}; {_BY_HAND}"
            given_up |= dict.fromkeys(candidates, (iteration, why))
            break
        after = _problems_by_file(latest)
        follow_ups: dict[str, list[Finding]] = {}
        for relative in sorted(candidates):
            added_line = added_lines[relative]
            if issue := _new_issue(initial_report, latest, relative):
                reason, again = f"the patched file could not be scanned: {issue}; {_BY_HAND}", []
            else:
                reason, again = _compare_findings(
                    before.get(relative, []), after.get(relative, []), fixing[relative], added_line
                )
            if reason:
                del patched[relative]
                given_up[relative] = (iteration, reason)
            elif again:
                follow_ups[relative] = again
                reported[relative].extend(p for f in again if (p := _in_original_lines(f, added_line)))
            else:
                verified[relative] = patched[relative]
        open_targets = follow_ups
        # The next pass edits the patched text, so it takes the owner findings and line numbers of its scan.
        open_owners = _owner_findings(latest)
        if not open_targets:
            break

    for relative, findings in sorted(fixing.items()):
        if relative in verified:
            continue
        # A file that was not given up ran out of passes.
        iteration, why = given_up.get(relative, (max_iterations, _STILL_REPORTED))
        for finding in findings:
            reason = refused_later.get((relative, _problem(finding)), why)
            residuals.extend(_residuals(relative, [finding], iteration, reason))
    return verified, fixing, residuals, latest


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


def _residuals(relative: str, findings: list[Finding], iteration: int, reason: str) -> list[ResidualFailure]:
    return [
        ResidualFailure(
            policy_id=finding.policy_id,
            path=relative,
            fix_kind=finding.fix.fix_kind if finding.fix else "unknown",
            iterations=iteration,
            reason=reason,
            line=finding.location.start_line,
            finding=finding,
        )
        for finding in findings
    ]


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
            target = resolve_inside(temp_root, Path(relative))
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
    fixing: dict[str, list[Finding]],
) -> None:
    """Write the verified patches, withdrawing those whose file changed on disk."""
    updated = {patch.path: patch.updated for patch in outcome.patches}
    outcome.applied_files = _apply_verified(root, updated, sources)
    for patch in outcome.patches:
        if patch.path not in outcome.applied_files:
            outcome.residuals.extend(_residuals(patch.path, fixing[patch.path], 1, _CHANGED_ON_DISK))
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
        try:
            target = resolve_inside(root, Path(relative))
        except PathOutsideRootError:
            continue
        source = sources[relative]
        if _holds(target, source.data):
            target.write_bytes(content.encode(source.codec))
            written.append(relative)
    return written
