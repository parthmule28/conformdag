"""Guard the targeted production migrations away from compatibility shims."""

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

EXPECTED_CANONICAL_IMPORTS: dict[str, dict[str, tuple[str, ...]]] = {
    "scripts/demo.py": {
        "conformdag.platform.persistence.migrations": ("initialize_session_factory",),
    },
    "scripts/e2e_platform.py": {
        "conformdag.platform.persistence.migrations": ("create_session_factory",),
    },
    "src/conformdag/agent/triage.py": {
        "conformdag.checks.registry": ("AUTOFIX_KINDS",),
    },
    "src/conformdag/benchmark/runner.py": {
        "conformdag.checks.evaluate": ("evaluate_deterministic",),
    },
    "src/conformdag/benchmark/semantic.py": {
        "conformdag.semantic.evaluator": ("SemanticProvider",),
    },
    "src/conformdag/cli/platform.py": {
        "conformdag.platform.persistence.baselines": ("eligible_baseline",),
        "conformdag.platform.persistence.migrations": ("initialize_session_factory",),
        "conformdag.platform.persistence.models": ("RepositoryRow", "ScanRow"),
    },
    "src/conformdag/fixing/engine.py": {
        "conformdag.checks.registry": ("AUTOFIX_KINDS", "PROPOSED_ONLY_KINDS"),
    },
    "src/conformdag/platform/aggregates.py": {
        "conformdag.platform.persistence.baselines": ("eligible_baseline",),
        "conformdag.platform.persistence.models": ("FindingRow", "RepositoryRow", "ScanRow"),
    },
    "src/conformdag/platform/demo.py": {
        "conformdag.platform.persistence.migrations": ("create_session_factory", "initialize_session_factory"),
        "conformdag.platform.persistence.models": (
            "RepositoryRow",
            "ScanRow",
            "SuppressionRow",
            "new_id",
            "new_suppression_id",
            "utcnow",
        ),
    },
    "src/conformdag/platform/routes/overview.py": {
        "conformdag.platform.persistence.models": ("utcnow",),
    },
    "src/conformdag/platform/runner.py": {
        "conformdag.platform.persistence.baselines": ("eligible_baseline",),
        "conformdag.platform.persistence.migrations": ("create_session_factory",),
        "conformdag.platform.persistence.models": (
            "FindingRow",
            "RepositoryRow",
            "ScanRow",
            "SuppressionRow",
            "utcnow",
        ),
        "conformdag.platform.persistence.scans": ("transition_running_scan",),
    },
    "src/conformdag/platform/services/baselines.py": {
        "conformdag.platform.persistence.baselines": ("eligible_baseline",),
        "conformdag.platform.persistence.models": ("ScanRow",),
    },
    "src/conformdag/platform/services/repositories.py": {
        "conformdag.platform.persistence.models": ("RepositoryRow", "new_id"),
    },
    "src/conformdag/platform/services/scans.py": {
        "conformdag.platform.persistence.baselines": ("eligible_baseline",),
        "conformdag.platform.persistence.models": ("FindingRow", "RepositoryRow", "ScanRow", "new_id"),
        "conformdag.platform.persistence.retention": ("count_scans",),
        "conformdag.platform.persistence.scans": ("transition_scan_to_cancelled",),
    },
    "src/conformdag/platform/services/suppressions.py": {
        "conformdag.platform.persistence.models": ("SuppressionRow", "new_id"),
    },
    "src/conformdag/platform/worker.py": {
        "conformdag.platform.persistence.models": ("ScanRow",),
        "conformdag.platform.persistence.retention": ("prune_scan_artifact", "retention_target_scan_ids"),
        "conformdag.platform.persistence.scans": (
            "claim_queued_scan",
            "heartbeat_running_scan",
            "stale_running_cutoff",
            "transition_running_scan",
        ),
    },
    "src/conformdag/policy/validation.py": {
        "conformdag.checks.evaluate": ("policy_configuration_issues",),
    },
    "src/conformdag/benchmark/roundtrip.py": {
        "conformdag.checks.registry": ("AUTOFIX_KINDS",),
    },
    "src/conformdag/scan.py": {
        "conformdag.checks.airflow.safety": ("ruff_rules_for_policies",),
        "conformdag.checks.common": ("EvaluationPhaseError",),
        "conformdag.checks.evaluate": ("evaluate_deterministic",),
        "conformdag.semantic.evaluator": ("run_semantic_evaluation", "select_semantic_policies"),
    },
}

FORBIDDEN_SHIM_IMPORTS: dict[str, tuple[str, ...] | None] = {
    "conformdag.evaluator": None,
    "conformdag.semantic_evaluator": None,
    "conformdag.platform.db": None,
    "conformdag.fixing.codemods": ("AUTOFIX_KINDS", "PROPOSED_ONLY_KINDS", "MANUAL_KINDS"),
}


def _imports(path: Path) -> tuple[dict[str, set[str]], set[str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imported_names: dict[str, set[str]] = {}
    imported_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module is not None:
            imported_modules.add(node.module)
            names = imported_names.setdefault(node.module, set())
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            imported_modules.update(alias.name for alias in node.names)
    return imported_names, imported_modules


def test_audited_consumers_import_from_canonical_owners() -> None:
    assert len(EXPECTED_CANONICAL_IMPORTS) == 19
    for relative_path, expected_modules in EXPECTED_CANONICAL_IMPORTS.items():
        imported_names, imported_modules = _imports(REPO_ROOT / relative_path)
        for module, names in expected_modules.items():
            assert set(names) <= imported_names.get(module, set()), (
                f"{relative_path} must import {', '.join(names)} from {module}"
            )
        for module, forbidden_names in FORBIDDEN_SHIM_IMPORTS.items():
            if forbidden_names is None:
                assert module not in imported_modules, f"{relative_path} still imports compatibility shim {module}"
            else:
                assert not set(forbidden_names) & imported_names.get(module, set()), (
                    f"{relative_path} imports compatibility names from {module}"
                )
