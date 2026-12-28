# Earlier audit findings

Every finding of the two audits of September 2026 is fixed. The tables name the code that holds each
fix and the test that covers it.

## Audit of 2026-09-19

[Plan](../superpowers/plans/2026-09-19-complete-audit-remediation.md)

| ID | Topic | Code | Test |
| --- | --- | --- | --- |
| CR-1 | Ruff governance isolation | `src/conformdag/ruff_adapter.py` | `tests/test_scan.py::test_scan_ignores_repository_ruff_configuration` |
| IMP-1 | Recursive excludes | `src/conformdag/analysis/discovery.py` | `tests/analysis/test_discovery_patterns.py::test_an_exclude_pattern_matches_within_or_across_directories` |
| IMP-4 | Symlink containment | `src/conformdag/analysis/discovery.py` | `tests/test_analysis.py::test_follow_internal_symlinks_never_reads_external_or_broken_targets` |
| MIN-1 | Atomic parse-cache writes | `src/conformdag/analysis/cache.py` | `tests/test_analysis.py::test_parse_cache_replaces_atomically_and_preserves_last_good_entry_on_failure` |
| MIN-3 | Typed discovery issue categories | `src/conformdag/analysis/discovery.py` | `tests/analysis/test_discovery.py::test_direct_discovery_preserves_symlink_containment_issue_codes` |
| MIN-10 | Canonical Ruff selector semantics | `src/conformdag/ruff_adapter.py`; `src/conformdag/checks/registry.py` | `tests/checks/test_evaluator_ruff.py::test_ruff_selector_supports_exact_family_and_bounded_prefix_matching`; `tests/checks/test_evaluator_ruff.py::test_ruff_selector_rejects_invalid_values` |
| IMP-2 | Unresolved timeout cannot PASS | `src/conformdag/checks/airflow/scheduling.py` | `tests/checks/test_evaluator_deterministic.py::test_timeout_distinguishes_absent_resolved_none_and_unresolved_values` |
| IMP-3 | Check/configuration compatibility validation | `src/conformdag/policy/validation.py` | `tests/test_policy.py::test_load_policy_pack_rejects_check_configuration_mismatch` |
| MIN-4 | One semantic evaluation path | `src/conformdag/application/scan.py` | `tests/application/test_scan.py::test_execute_scan_runs_semantic_success_inside_one_core_call` |
| MIN-6 | Structured provenance read errors | `src/conformdag/policy/provenance.py` | `tests/test_policy.py::test_provenance_decode_errors_are_structured_policy_failures` |
| MIN-7 | Provider-compatible structured output schemas | `src/conformdag/semantic/provider.py` | `tests/semantic/test_semantic_provider.py::test_native_structured_output_is_opt_in_and_uses_the_strict_schema` |
| MIN-8 | Atomic/nonfatal semantic cache persistence | `src/conformdag/semantic/cache.py` | `tests/semantic/test_semantic_cache.py::test_cache_concurrent_writes_merge_without_losing_entries`; `tests/semantic/test_semantic_cache.py::test_cache_write_failure_is_nonfatal` |
| MIN-9 | Prose-independent semantic fingerprints | `src/conformdag/semantic/evaluator.py` | `tests/fingerprints/test_semantic_contract.py::test_provider_prose_confidence_remediation_and_citation_excerpt_are_excluded` |
| IMP-9 | Content-exact verified-patch publication with dirty-target rejection | `src/conformdag/agent/pr.py` | `tests/test_agent.py::test_pipeline_rejects_pre_existing_edit_in_verified_file` |
| MIN-2 | Preserved intentional CLI failures | `src/conformdag/cli/common.py` | `tests/cli/test_cli_scan.py::test_intentional_typer_exit_identity_and_code_are_preserved_without_diagnostics` |
| MIN-5 | Pack name/timeout/last-known-good hardening | `src/conformdag/packpull.py` | `tests/policy/test_pack_pull_safety.py::test_a_failed_repull_leaves_the_cached_pack_alone`; `tests/policy/test_pack_pull_safety.py::test_a_source_that_cannot_name_a_cache_entry_is_rejected_before_anything_is_created` |
| MIN-11 | Runtime manifests outside scanned repositories | `src/conformdag/runtime/manifest.py` | `tests/runtime/test_runtime_contract.py::test_run_manifest_rejects_staging_inside_the_scanned_repository` |
| IMP-5 | Atomic cancellation | `src/conformdag/platform/persistence/scans.py` | `tests/platform/test_transition_transactions.py::test_cancellation_wins_once_and_late_runner_ingestion_is_rolled_back` |
| IMP-6 | Worker heartbeat ownership | `src/conformdag/platform/worker.py` | `tests/platform/test_worker_supervision.py::test_lost_heartbeat_kills_stubborn_child_and_preserves_reclaimed_attempt` |
| IMP-7 | Application-owned logging with one-record migration/startup emission | `src/conformdag/platform/logging.py` | `tests/platform/test_platform_app.py::test_migrations_and_startup_emit_application_event_once` |
| MIN-12 | Serialized first-boot migrations | `src/conformdag/platform/persistence/migrations.py` | `tests/platform/test_platform_persistence.py::test_first_boot_migrations_are_serialized` |
| MIN-13 | Locked PackService snapshots | `src/conformdag/platform/packs.py` | `tests/platform/test_platform_packs_gates.py::test_pack_service_serializes_snapshot_reads_with_writes` |
| MIN-14 | Constant-time auth and safe CORS | `src/conformdag/platform/app.py`; `src/conformdag/platform/hosts.py` | `tests/platform/test_platform_app.py::test_admin_auth_uses_constant_time_comparison`; `tests/platform/test_platform_app.py::test_platform_rejects_wildcard_cors_origins` |
| MIN-15 | DSN absent from subprocess argv | `src/conformdag/platform/worker.py` | `tests/platform/test_platform_worker.py::test_worker_does_not_put_dsn_in_runner_argv` |
| MIN-16 | Consistent unknown-scan 404 contract | `src/conformdag/platform/routes/scans.py`; `src/conformdag/platform/services/scans.py` | `tests/platform/test_platform_scans.py::test_unknown_scan_findings_returns_404` |
| MIN-17 | Airflow profile length validation | `src/conformdag/platform/services/repositories.py` | `tests/platform/test_platform_repositories.py::test_register_repository_rejects_overlong_airflow_profile` |
| MIN-18 | Worker timing validation | `src/conformdag/platform/worker.py` | `tests/platform/test_platform_worker.py::test_worker_settings_reject_nonpositive_timing` |
| MIN-19 | Retention ordering and claim indexes | `src/conformdag/platform/persistence/retention.py`; `src/conformdag/platform/persistence/models.py` | `tests/platform/test_platform_persistence.py::test_retention_order_is_deterministic_for_equal_timestamps`; `tests/platform/test_platform_persistence.py::test_scan_claim_indexes_exist` |
| MIN-20 | Unique suppression identity | `src/conformdag/platform/persistence/migrations.py`; `src/conformdag/platform/services/suppressions.py` | `tests/platform/test_platform_suppression_baseline.py::test_suppression_identity_is_unique` |
| CR-2 | Enforceable release-specific reviewed immutable runtime identity policy | `src/conformdag/runtime/profiles.py` | `tests/test_runtime.py::test_release_validation_rejects_an_unreviewed_release_ref`; `tests/test_runtime.py::test_release_validation_requires_an_immutable_digest` |
| IMP-8 | Frontend build is a package-build prerequisite | `mise.toml` | `tests/test_distribution.py::test_package_build_requires_the_frontend_build` |
| MIN-32 | Occurrence-level artifact privacy checks | `scripts/verify_artifact_privacy.py` | `tests/test_distribution.py::test_privacy_check_reports_each_unredacted_occurrence` |
| MIN-33 | Reviewed SHA-pinned release Actions | `.github/workflows/release.yml` | `tests/test_distribution.py::test_release_workflow_uses_reviewed_sha_pins` |
| MIN-34 | Production Compose credentials are required | `deploy/docker-compose.yml` | `tests/test_distribution.py::test_production_compose_requires_database_credentials` |
| MIN-35 | Correct `.superpowers/` ignore decision | `.gitignore` | `tests/test_distribution.py::test_generated_superpowers_workspace_is_ignored_without_hiding_durable_plans` |
| IMP-10 | Production SPA fallback preserving APIs/assets | `src/conformdag/platform/app.py` | `tests/platform/test_platform_hosts.py::test_dashboard_deep_links_fall_back_without_masking_missing_assets_or_api` |
| MIN-21 | Artifact-aware report/export actions | `frontend/src/pages/ScanPage.tsx`; `frontend/src/pages/RepositoryPage.tsx` | `frontend/src/pages/ScanPage.test.tsx::keeps normalized findings and shows calm unavailable states when the artifact is pruned`; `frontend/src/pages/RepositoryPage.test.tsx::does not offer exports when the retained report artifact was pruned` |
| MIN-22 | Demo-tour restart route handling | `frontend/src/demo/DemoTour.tsx` | `frontend/src/demo/DemoTour.test.tsx::restart navigates to the first step's route when the tour paused away from it` |
| MIN-23 | Modal initial focus | `frontend/src/components/ui/Modal.tsx` | `frontend/src/components/ui/Modal.test.tsx::lands initial focus on the dialog panel instead of the dismiss control` |
| MIN-24 | Real React act environment/test fixes | `frontend/src/test/setup.ts` | `frontend/src/test/setup.test.ts::enables the real act environment contract` |
| MIN-25 | FieldShell ID contract | `frontend/src/components/ui/FormControls.tsx` | `frontend/src/components/ui/FormControls.test.tsx::keeps explicit ids and composes generated descriptions with caller descriptions` |
| MIN-26 | Pre-paint theme bootstrap | `frontend/index.html` | `frontend/src/theme-bootstrap.test.ts::applies a stored theme before the application module can paint` |
| MIN-27 | Frontend consistency cleanup | `frontend/src/components/overview/TrendChart.tsx` | `frontend/src/components/overview/TrendChart.test.tsx::labels the y-axis with a readable integer midpoint and endpoints` |
| MIN-28 | Stale release references | `docs/release.md`; `docs/roadmap.md` | `tests/test_documentation.py::test_current_release_references_are_distinguished_from_history` |
| MIN-29 | Benchmark count | `docs/user-guide.md`; `docs/release.md` | `tests/test_benchmark.py::test_deterministic_benchmark_executes_all_cases_offline`; `tests/test_documentation.py::test_release_gate_documentation_separates_corpus_from_autofix_population` |
| MIN-30 | Evaluator registration documentation | `docs/architecture.md` | `tests/test_documentation.py::test_architecture_documents_check_kind_and_legacy_registries` |
| MIN-31 | Dependency inventory and automated consistency check | `scripts/verify_dependency_inventory.py`; `docs/dependency-inventory.md` | `tests/test_documentation.py::test_dependency_inventory_check_passes` |

## Readiness audit of 2026-09-16

[Plan](../superpowers/plans/2026-09-16-p1-remediation.md). The topic says what was wrong.

| ID | Topic | Code | Test |
| --- | --- | --- | --- |
| C1 | Worker retry exhaustion rolled back; scans permanently running | `src/conformdag/platform/worker.py`; `src/conformdag/platform/persistence/scans.py` | `tests/platform/test_worker_transactions.py::test_worker_commits_failed_when_stale_attempt_budget_is_exhausted` |
| C2 | Compose workspace worker-only; startup silently ignores bad workspace | `deploy/docker-compose.yml`; `src/conformdag/platform/workspace.py` | `tests/platform/test_platform_demo_workspace.py::test_compose_workspace_mounted_for_api_and_worker`; `tests/platform/test_platform_demo_workspace.py::test_invalid_configured_workspace_fails_app_startup` |
| C3 | Unknown deterministic evaluator kinds skipped, not rejected | `src/conformdag/policy/validation.py` | `tests/test_policy.py::test_load_policy_pack_rejects_unknown_deterministic_check` |
| C4 | Invalid gate references scan and pass | `src/conformdag/policy/validation.py` | `tests/test_policy.py::test_load_policy_pack_rejects_unknown_gate_policy` |
| C5 | Incomplete scans recorded as succeeded and usable as baselines | `src/conformdag/application/outcomes.py`; `src/conformdag/platform/services/baselines.py`; `src/conformdag/platform/runner.py` | `tests/platform/test_platform_runner.py::test_runner_marks_incomplete_report_failed`; `tests/platform/test_platform_suppression_baseline.py::test_baseline_eligibility_rejects_ineligible_scans` |
| C6 | Dashboard policy edits corrupt invariant/source metadata | `src/conformdag/platform/packs.py`; `frontend/src/pages/PoliciesPage.tsx` | `tests/platform/test_platform_packs_gates.py::test_dashboard_policy_update_preserves_contract_metadata`; `frontend/src/pages/PoliciesPage.test.tsx::edits a policy, preserving contract metadata and tag order` |
| C7 | Auto-apply writes invalid Python; rescan completeness ignored; conflicting zero-width spans accepted | `src/conformdag/fixing/engine.py`; `src/conformdag/fixing/codemods.py` | `tests/test_fixing.py::test_apply_spans_rejects_distinct_zero_width_insertions_at_same_offset`; `tests/test_fixing.py::test_incomplete_verification_never_applies` |
| I1 | `always-block` ignores nonblocking semantic failures | `src/conformdag/gates.py` | `tests/test_gates.py::test_always_block_includes_nonblocking_semantic_failures` |
| I2 | Platform suppressions stored but never applied to worker scans | `src/conformdag/application/scan.py`; `src/conformdag/platform/runner.py` | `tests/platform/test_platform_runner.py::test_runner_applies_platform_suppression_before_gate_evaluation` |
| I3 | Timeout/cancellation do not safely stop/retry; completion overwrites cancellation | `src/conformdag/platform/worker.py`; `src/conformdag/platform/persistence/scans.py` | `tests/platform/test_platform_worker.py::test_execute_claimed_scan_kills_child_that_ignores_termination`; `tests/platform/test_transition_transactions.py::test_cancellation_wins_once_and_late_runner_ingestion_is_rolled_back` |
| I4 | API/CLI baseline selection not same-repo/successful/complete | `src/conformdag/platform/services/baselines.py` | `tests/platform/test_platform_suppression_baseline.py::test_baseline_eligibility_rejects_ineligible_scans` |
| I5 | Retention permits `keep=0`, pruning newest artifact | `src/conformdag/platform/persistence/retention.py`; `src/conformdag/platform/worker.py` | `tests/platform/test_platform_persistence.py::test_retention_zero_is_rejected`; `tests/platform/test_platform_persistence.py::test_retention_target_scan_ids_protect_newest_with_zero_keep` |
| I6 | TaskFlow DAG identity alias-only; alias reuse crosses defaults | `src/conformdag/analysis/airflow.py`; `src/conformdag/checks/airflow/scheduling.py` | `tests/test_analysis.py::test_reused_dag_alias_uses_nearest_concrete_dag_defaults`; `tests/analysis/test_taskflow_sources.py::test_operator_tasks_resolve_defaults_by_enclosing_context_line` |
| I7 | Advertised mechanical fixes unsafe (TaskFlow retry, start dates, dynamic `datetime()`) | `src/conformdag/checks/airflow/scheduling.py`; `src/conformdag/fixing/codemods.py` | `tests/test_fixing.py::test_taskflow_retry_autofix_round_trip`; `tests/checks/test_check_pack_integration.py::test_unresolved_taskflow_retries_do_not_mask_dag_defaults` |
| I8 | Startup migration execution races API/worker/runner | `src/conformdag/platform/persistence/migrations.py` | `tests/platform/test_platform_runner.py::test_runner_does_not_run_migrations` |
| I9 | Pack edits share a temp filename and unlocked read-modify-write | `src/conformdag/platform/packs.py`; `src/conformdag/policy/editing.py` | `tests/platform/test_platform_packs_gates.py::test_pack_service_serializes_snapshot_reads_with_writes`; `tests/platform/test_platform_packs_gates.py::test_write_pack_uses_unique_same_directory_temp_files` |
| I-1 | Policy update validated only the changed policy, not the whole pack | `src/conformdag/policy/editing.py`; `src/conformdag/platform/packs.py` | `tests/policy/test_editing.py::test_upsert_policy_rejects_invalid_whole_pack_without_write` |
| M-1 | Incomplete CLI report could hold a passing gate result | `src/conformdag/application/scan.py`; `src/conformdag/cli/scan.py` | `tests/application/test_scan.py::test_execute_scan_normalizes_incomplete_report_without_evaluating_or_retaining_gate` |
