"""Agent pipeline: deterministic fix, LLM verification, and human-merged PRs."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from conformdag.agent.pr import PrClient
from conformdag.agent.triage import Triage, one_line, summary_lines, triage_report
from conformdag.agent.verifier import Verdict, Verifier
from conformdag.fixing import FixOutcome, run_fix
from conformdag.models import Finding, FindingStatus, ScanReport
from conformdag.scan import scan_repository

BRANCH_PREFIX = "conformdag/fix"
BRANCH_MAX_LENGTH = 240


def _branch_name(branch_prefix: str, applied_file: str) -> str:
    """Build a git-legal branch name, truncating long paths with a hash suffix."""
    raw = f"{branch_prefix}{applied_file.replace('/', '-')}"
    if len(raw) <= BRANCH_MAX_LENGTH:
        return raw
    suffix = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    return f"{raw[: BRANCH_MAX_LENGTH - 9]}-{suffix}"


def _empty_files() -> list[str]:
    return []


def _empty_lines() -> list[str]:
    return []


@dataclass
class AgentOutcome:
    """The full pipeline result with its interpretability evidence."""

    changed: bool
    diff: str
    applied_files: list[str] = field(default_factory=_empty_files)
    verdict: Verdict | None = None
    blocked: bool = False
    pull_request_url: str | None = None
    fixed_findings: list[str] = field(default_factory=_empty_lines)
    manual_findings: list[str] = field(default_factory=_empty_lines)
    # How many of the manual lines are findings that a codemod can fix but that are in no patch.
    held_back: int = 0
    # What the first scan could not check, as ``path [CODE]``. Empty when that scan was complete.
    not_checked: list[str] = field(default_factory=_empty_lines)

    def pr_body(self, repo_label: str) -> str:
        """Render the evidence-rich PR body from this outcome."""
        lines = ["Automated policy conformance fixes by ConformDAG.", "", "## Findings fixed"]
        lines.extend(f"- {_code(line)}" for line in self.fixed_findings)
        lines.extend(["", "## Verification", "- Deterministic re-scan: clean for all fixed findings"])
        if self.verdict is not None:
            lines.append(
                f"- LLM-verifier verdict: **{self.verdict.verdict}** "
                f"({self.verdict.reason_code}, confidence {self.verdict.confidence})"
            )
            if self.verdict.concerns:
                lines.append(f"- Verifier concerns: {'; '.join(map(_code, self.verdict.concerns))}")
        lines.extend(["", "## Files changed"])
        lines.extend(f"- {_code(path)}" for path in self.applied_files)
        lines.extend(
            [
                "",
                f"Source repository: {repo_label}. Merging is a human action; the agent holds no merge capability.",
            ]
        )
        return "\n".join(lines)


def run_agent_pipeline(
    root: Path,
    policy_pack: Path | None,
    *,
    verifier: Verifier | None = None,
    pull_requests: PrClient | None = None,
    branch_prefix: str = BRANCH_PREFIX,
) -> AgentOutcome:
    """Run the deterministic fix loop and, when confident, open a PR.

    Args:
        root: DAG repository root.
        policy_pack: Explicit pack path or bundled alias.
        verifier: Optional LLM semantic verifier; approve is required for a PR.
        pull_requests: Optional PR client; without it the outcome stays local.
        branch_prefix: Prefix for the created fix branch.

    Returns:
        The complete agent outcome including the verdict and PR URL.
    """
    outcome = run_fix(root, policy_pack, apply=True)
    fixed_findings, manual_findings, held_back = _finding_lines(outcome)
    pipeline = AgentOutcome(
        changed=bool(outcome.patches),
        diff="".join(patch.diff for patch in outcome.patches),
        applied_files=list(outcome.applied_files),
        fixed_findings=fixed_findings,
        manual_findings=manual_findings,
        held_back=held_back,
        not_checked=_not_checked(outcome.initial_report),
    )
    if not outcome.patches:
        return pipeline
    if verifier is not None:
        # Not outcome.verification_report: its copy can still hold edits of a file that was then given up.
        after = scan_repository(root, policy_pack)
        pipeline.verdict = verifier.verify(pipeline.diff, outcome.initial_report, after, fixed=pipeline.fixed_findings)
        if pipeline.verdict.verdict in {"reject", "escalate"}:
            pipeline.blocked = True
            return pipeline
    if pull_requests is not None:
        branch = _branch_name(branch_prefix, pipeline.applied_files[0])
        pipeline.pull_request_url = pull_requests.open_pull_request(
            root,
            branch,
            _title(outcome.fixed),
            pipeline.pr_body(pull_requests.repo),
            verified_patches=outcome.patches,
        )
    return pipeline


def _finding_lines(outcome: FixOutcome) -> tuple[list[str], list[str], int]:
    """Return the ``fixed`` lines and the ``manual`` lines of a run, and how many findings were held back.

    A finding that a codemod can fix but that is in no patch is listed with the manual ones, with the reason.
    """
    report = outcome.initial_report
    fixed = {id(finding) for finding in outcome.fixed}
    reasons = {id(item.finding): one_line(" ".join(item.reason.split())) for item in outcome.residuals}
    manual = summary_lines(triage_report(report).manual)
    held: list[str] = []
    for finding in report.findings:
        if id(finding) in fixed:
            continue
        reason = reasons.get(id(finding))
        for line in summary_lines(_triage(report, [finding]).fixable):
            held.append(f"{line} — not fixed: {reason}" if reason else line)
    return summary_lines(_triage(report, outcome.fixed).fixable), manual + held, len(held)


def _not_checked(report: ScanReport) -> list[str]:
    """Return what a scan could not check, as ``path [CODE]``, or ``[CODE]`` where there is no file."""
    unevaluated = [
        finding.location.file
        for finding in report.findings
        if finding.status is FindingStatus.ERROR and not finding.suppressed
    ]
    entries: list[str] = []
    for issue in report.issues:
        if not issue.fatal:
            continue
        # The evaluation issue only counts its findings, so their files are named here.
        paths = (unevaluated if issue.code == "EVALUATION_ERROR" else [issue.path]) or [None]
        entries.extend(f"{one_line(path.as_posix())} [{issue.code}]" if path else f"[{issue.code}]" for path in paths)
    return list(dict.fromkeys(entries))


def _code(text: str) -> str:
    """Quote text as Markdown code, so that no link, mention or heading in it takes effect."""
    line = one_line(text)
    fence = "`" * (max((len(run) for run in re.findall("`+", line)), default=0) + 1)
    pad = " " if line.startswith("`") or line.endswith("`") else ""
    return f"{fence}{pad}{line}{pad}{fence}"


def _triage(report: ScanReport, findings: Sequence[Finding]) -> Triage:
    """Triage some of a report's findings."""
    return triage_report(report.model_copy(update={"findings": list(findings)}))


def _title(fixed: Sequence[Finding]) -> str:
    policies = sorted({finding.policy_id for finding in fixed})
    label = policies[0] if len(policies) == 1 else f"{len(policies)} policies"
    return f"conformdag: fix policy findings ({label})"
