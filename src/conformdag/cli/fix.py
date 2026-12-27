"""Fix command adapter."""

from pathlib import Path

import typer

from conformdag.application import ExecutionOutcome, classify_report
from conformdag.fixing import run_fix
from conformdag.policy import PolicyValidationError, resolve_policy_pack_path

from .common import ExitCode
from .common import fail as _fail


def fix(
    path: Path = Path("."),
    policy_pack: Path | None = None,
    apply: bool = typer.Option(
        False,
        "--apply",
        help="Write verified patches to sources; without it nothing is written.",
    ),
    max_iterations: int = typer.Option(
        3,
        "--max-iterations",
        min=1,
        help="Bound on the patch-and-rescan verification loop.",
    ),
) -> None:
    """Propose deterministic fixes; print unified diffs and verify by re-scan."""
    root = path.resolve()
    selected_pack = resolve_policy_pack_path(policy_pack) if policy_pack is not None else None
    try:
        outcome = run_fix(root, selected_pack, apply=apply, max_iterations=max_iterations)
    except (PolicyValidationError, ValueError, OSError) as exc:
        _fail(exc)
    for patch in outcome.patches:
        # The file's own bytes, so that `git apply` of this output writes what `--apply` writes.
        typer.echo(patch.diff_bytes, nl=False)
    for move in outcome.proposed_moves:
        typer.echo(f"PROPOSED ONLY (never applied) {move.policy_id} {move.path}")
        typer.echo(move.diff, nl=False)
    for issue in outcome.initial_report.issues:
        if issue.fatal:
            # The code alone: the issue's message can quote the source.
            where = f"{issue.path.as_posix()} " if issue.path else ""
            typer.echo(f"not checked: {where}[{issue.code}] run conformdag scan for details", err=True)
    for item in outcome.not_fixable:
        typer.echo(
            f"not fixable: {item.policy_id} {item.path} [{item.fix_kind}] {item.reason}",
            err=True,
        )
    for item in outcome.residuals:
        reason = " ".join(item.reason.split())
        where = f"{item.path}:{item.line}" if item.line else item.path
        typer.echo(
            f"residual: {item.policy_id} {where} [{item.fix_kind}] unresolved after {item.iterations} iteration(s)"
            + (f": {reason}" if reason else ""),
            err=True,
        )
    if apply and outcome.applied_files:
        typer.echo("applied: " + ", ".join(outcome.applied_files), err=True)
    typer.echo(
        f"fix {'applied' if apply else 'dry-run'}: {len(outcome.patches)} verified patch(es), "
        f"{len(outcome.proposed_moves)} proposed-only, "
        f"{len(outcome.not_fixable)} not fixable, "
        f"{len(outcome.residuals)} residual",
        err=True,
    )
    if classify_report(outcome.initial_report) is ExecutionOutcome.INCOMPLETE:
        raise typer.Exit(code=ExitCode.INCOMPLETE)
    if apply and outcome.residuals:
        raise typer.Exit(code=ExitCode.COMMAND_FAILURE)
