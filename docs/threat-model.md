# Threat model

This matrix maps each threat to its control and regression tests. Code references are relative to
`src/conformdag/` unless they start at the repository root; test references are relative to `tests/`.
For deployment guidance and known limits, see the [security model](security.md).

## Scanned repository

| What someone could try | Control | Test |
| --- | --- | --- |
| Execute Python while a scan reads a repository. | `analysis/airflow.py::analyze_source` parses source as an AST without importing it. | `analysis/test_airflow.py::test_direct_airflow_analysis_never_executes_source` |
| Make repository Ruff settings change the check or let Ruff rewrite source. | `ruff_adapter.py::collect_ruff_violations` invokes Ruff as isolated and without fixes. | `checks/test_evaluator_ruff.py::test_run_ruff_disables_source_fixes` |
| Use `..` or a symlink to resolve a scanned path outside the repository. | `security/filesystem.py::resolve_inside` follows links and rejects paths outside the root. | `security/test_filesystem.py::test_every_way_out_is_refused_whether_or_not_the_target_exists` |
| Include an external symlink as a discovered source file. | `analysis/discovery.py::discover_python_files` records and excludes external links. | `analysis/test_discovery.py::test_direct_discovery_preserves_symlink_containment_issue_codes` |
| Point the project configuration file itself outside the repository. | `config.py::load_project_config` confines a linked project file. | `cli/test_cli_repository_boundary.py::test_a_linked_project_file_must_stay_inside` |
| Set `scan.policy_pack` to a pack outside the repository. | `policy/loading.py::resolve_project_policy_pack` confines project-selected packs. | `cli/test_cli_repository_boundary.py::test_the_pack_the_project_file_names_must_stay_inside` |
| Set suppression or semantic-cache paths outside the repository. | `scan.py::_suppressions_path` and `cli/scan.py::_repository_cache_path` confine both settings. | `cli/test_cli_repository_boundary.py::test_suppressions_must_stay_inside`; `cli/test_cli_repository_boundary.py::test_the_semantic_cache_must_stay_inside` |
| Start semantic or runtime analysis using only repository settings. | `application/configuration.py::resolve_effective_configuration` requires invocation or platform overrides. | `cli/test_cli_scan_phases.py::test_the_project_file_alone_starts_no_semantic_review`; `cli/test_cli_scan_phases.py::test_the_project_file_alone_starts_no_container` |
| Suppress a finding with a different policy ID or fingerprint. | `reporting/suppressions.py::apply_suppressions` requires both identifiers to match. | `test_reporting.py::test_suppression_requires_both_policy_id_and_fingerprint_to_match` |

Static analysis can miss behavior absent from source facts; repository owners still choose their rules and
suppressions ([security model](security.md#what-the-scanned-repository-can-decide)).

## Policy packs and pulling them

| What someone could try | Control | Test |
| --- | --- | --- |
| Supply malformed policies or stale source provenance. | `policy/loading.py::load_policy_pack` validates the pack; `policy/provenance.py::validate_policy_provenance` checks section and content hash. | `test_policy.py::test_provenance_reports_missing_section_then_content_hash_mismatch` |
| Make a failed pull replace a usable cached pack. | `packpull.py::pull_pack` validates a staged copy before replacing the cache. | `policy/test_pack_pull_safety.py::test_a_failed_repull_leaves_the_cached_pack_alone` |
| Keep a Git pack pull running indefinitely. | `packpull.py::_git` uses fixed arguments and a 120-second timeout. | `test_distribution.py::test_pack_git_commands_have_a_timeout` |
| Store a URL login, password or query in the pulled copy or its manifest. | `packpull.py::_stored_source` and `packpull.py::_clone` store the sanitized address; SSH keeps its user name. | `policy/test_pack_pull_source.py::test_what_is_stored_for_each_form_of_address` |

Packs selected outside a scanned repository remain caller-selected input. Git uses ambient credentials and may
pass a URL password to a credential helper ([security model](security.md#secrets-and-redaction)).

## Semantic provider and answers

| What someone could try | Control | Test |
| --- | --- | --- |
| Put instructions in source to steer the provider or request tool use. | `semantic/provider.py::OpenAICompatibleProvider.evaluate` delimits evidence as untrusted and sends no tools. | `semantic/test_semantic_provider.py::test_provider_payload_is_untrusted_delimited_and_tool_free` |
| Return an answer with the wrong model or invalid content. | `semantic/provider.py::OpenAICompatibleProvider.evaluate` validates the response and served model. | `semantic/test_semantic_provider.py::test_provider_rejects_served_model_mismatch_and_invalid_content` |
| Send a very large answer. | `semantic/transport.py::post_json` stops reading at 4 MB, for the verifier too. | `semantic/test_semantic_transport.py::test_reading_stops_at_the_limit`; `test_agent_verifier_inputs.py::test_a_verifier_answer_over_the_limit_is_refused` |
| Send provider requests to a non-loopback clear-text endpoint. | `cli/scan.py::_validate_semantic_base_url` requires HTTPS except for loopback. | `cli/test_cli_scan.py::test_semantic_scan_rejects_non_loopback_plain_http` |
| Send unbounded source text or credential patterns to the provider. | `semantic/context.py::build_context` applies a budget and redacts credentials. | `semantic/test_semantic_context.py::test_context_selection_is_sorted_budgeted_and_hashed`; `semantic/test_semantic_context.py::test_no_raw_secret_reaches_context` |
| Reuse an answer from a different semantic server. | `semantic/cache.py::CachedSemanticProvider.evaluate_many` includes server identity in the cache key. | `semantic/test_semantic_cache.py::test_an_answer_is_not_reused_for_another_server` |

Semantic review is opt-in. Providers receive included source that fits the budget; redaction removes credential
patterns, not other code. Accuracy is not measured in the public corpus, and findings are advisory unless a
policy or gate blocks them ([security model](security.md#semantic-review), [user guide](user-guide.md#semantic-review)).

## Agent verifier, Git and GitHub

| What someone could try | Control | Test |
| --- | --- | --- |
| Put verifier delimiters or headers in a file name or diff. | `agent/verifier.py::build_verifier_evidence` bounds evidence and rewrites delimiters. | `test_agent_evidence.py::test_a_file_name_cannot_add_a_delimiter_or_a_header_line`; `test_agent_evidence.py::test_a_patch_line_cannot_hold_a_delimiter` |
| Get the agent to accept a malformed verifier verdict. | `agent/verifier.py::Verifier.verify` accepts only a validated `Verdict`. | `test_agent.py::test_verifier_invalid_schema_raises_after_attempts` |
| Publish unverified content or overwrite a pre-existing edit. | `agent/pr.py::PrClient.open_pull_request` builds the commit from verified patches and checks the committed baseline. | `test_agent.py::test_pipeline_rejects_pre_existing_edit_in_verified_file`; `test_agent.py::test_open_pull_request_commits_exactly_verified_patches` |
| Publish a patch outside the repository. | `agent/pr.py::PrClient.open_pull_request` requires repository-relative paths and resolves them inside the root. | `test_agent.py::test_open_pull_request_rejects_paths_that_are_not_repository_relative`; `test_agent.py::test_open_pull_request_rejects_a_verified_path_that_links_outside` |
| Use the agent to approve or merge a change. | `agent/pr.py::PrClient.open_pull_request` opens a PR; the client has no merge or approve operation. | `test_agent.py::test_pipeline_opens_pr_after_approval` |

`agent run` leaves local fixes in the working tree if verification rejects them. The verifier URL is not
required to use HTTPS ([security model](security.md#agent)).

## Runtime analysis in Docker

| What someone could try | Control | Test |
| --- | --- | --- |
| Run a custom mutable image or an unsupported digest for a reviewed profile. | `runtime/manifest.py::build_runtime_manifest` requires a custom-image digest; `runtime/docker.py::execute_runtime` checks supported profile identity. | `runtime/test_runtime_manifest.py::test_manifest_owner_preserves_validation_precedence`; `runtime/test_runtime_contract.py::test_execute_runtime_supported_profile_pulls_and_requires_digest_equality` |
| Give repository code network access, write access or excess resources. | `runtime/docker.py::DockerRunner.run_manifest` uses no network, read-only mounts, non-root execution, dropped capabilities and resource limits. | `runtime/test_runtime_contract.py::test_docker_runner_uses_the_exact_sandbox_argument_array` |
| Leave a timed-out container running. | `runtime/docker.py::DockerRunner.run_manifest` removes the container on timeout. | `runtime/test_runtime_cleanup.py::test_timeout_removes_the_container_this_run_started` |

Container limits reduce risk but are not a guarantee. Ending ConformDAG outside its timeout or interrupt path
can leave a container running ([security model](security.md#runtime-analysis)).

## Platform: login, workspace and database races

| What someone could try | Control | Test |
| --- | --- | --- |
| Mutate platform state without a token or with the wrong token. | `platform/app.py::require_admin` disables unauthenticated mutations and compares bearer tokens in constant time. | `platform/test_platform_app.py::test_mutations_require_admin_token`; `platform/test_platform_app.py::test_admin_auth_uses_constant_time_comparison` |
| Send requests with a disallowed `Host` header. | `platform/hosts.py::HostCheckMiddleware` checks request hosts before routing. | `platform/test_platform_hosts.py::test_an_unknown_host_is_refused_before_any_part_of_the_server` |
| Register a workspace pack that resolves outside the workspace. | `platform/workspace.py::load_workspace` and `platform/packs.py::PackService._require_pack` confine workspace inputs. | `platform/test_platform_repository_boundary.py::test_a_workspace_with_a_pack_that_leads_outside_is_refused` |
| Let a stale worker overwrite cancellation or a newer scan attempt. | `platform/persistence/scans.py::transition_running_scan` and `heartbeat_running_scan` condition updates on status and attempt. | `platform/test_transition_transactions.py::test_cancellation_wins_once_and_late_runner_ingestion_is_rolled_back`; `platform/test_platform_scans.py::test_stale_worker_claim_cannot_refresh_or_finish_reclaimed_scan` |

Platform reads are unauthenticated; the shared token has full control, and a database writer controls what is
scanned and reported. The server uses plain HTTP without rate limiting, and `Host` checking does not restrict
who can connect ([security model](security.md#platform)).

## Caches, logs and reports

| What someone could try | Control | Test |
| --- | --- | --- |
| Reuse a malformed or corrupted semantic-cache entry. | `semantic/cache.py::SemanticCache.get` validates cached responses and treats invalid files as misses. | `semantic/test_semantic_cache.py::test_cache_handles_corrupt_and_non_mapping_files_gracefully` |
| Persist credentials in a semantic-cache response. | `semantic/cache.py::SemanticCache.put` stores normalized, redacted responses. | `semantic/test_semantic_cache.py::test_cache_stores_only_normalized_redacted_responses` |
| Read another user's cached agent verdicts. | `agent/verifier.py::Verifier._cache_write` creates the verdict cache with owner-only permissions. | `test_agent_verdict_cache.py::test_the_cache_is_readable_by_its_owner_alone` |
| Put secrets into platform logs or report exports. | `security/redaction.py::redact_credentials` is applied by `platform/logging.py::JsonFormatter.format`, `reporting/sarif.py::render_sarif` and `reporting/html.py::render_html`. | `platform/test_observability.py::test_http_records_hide_the_token_dsn_and_error_secrets`; `test_reporting.py::test_report_projections_redact_free_text_without_changing_projection_shape` |

A repository can supply a valid semantic-cache answer in place of a provider call. The optional worker parse
cache unpickles files and must be trusted; redaction is pattern-based ([security model](security.md#secrets-and-redaction)).

## Package, image and release supply chain

| What someone could try | Control | Test |
| --- | --- | --- |
| Omit expected package contents or skip the frontend build before packaging. | The package task runs `ui-build`; the distribution test builds and checks wheel and sdist contents. | `test_distribution.py::test_package_build_requires_the_frontend_build`; `test_distribution.py::test_built_distributions_include_importable_packages` |
| Publish a workflow action that is not pinned to a reviewed commit. | Release actions use full commit-SHA pins. | `test_distribution.py::test_release_workflow_uses_reviewed_sha_pins` |
| Publish a release whose pinned runtime image nobody reviewed for it. | `scripts/verify_runtime_release.py::main` validates the release ref in the first job, and every other job needs that one. | `test_distribution.py::test_the_release_first_checks_that_the_runtime_image_was_reviewed` |
| Publish a container image that was not scanned, or a runtime image from another branch. | Each image is built once and published from the archive that passed the scan; the runtime image workflow publishes only on `main`. | `test_distribution.py::test_the_image_that_was_scanned_is_published`; `test_distribution.py::test_the_runtime_image_is_published_by_hand_and_only_from_main` |
| Accept an unreviewed release or a runtime profile without an immutable digest. | `runtime/profiles.py::validate_runtime_release` requires the reviewed ref and digest. | `runtime/test_runtime_contract.py::test_release_validation_accepts_only_the_reviewed_ref`; `runtime/test_runtime_contract.py::test_release_validation_requires_a_trailing_immutable_digest` |

The npm audit gate covers the locked npm dependency graph, not Node.js bundled libraries or Python and
container dependencies ([release checklist](release.md#frontend-dependency-audit-gate)).

## Future MCP boundary

No MCP server ships today. Any future transport must use `conformdag.application.execute_scan`, preserve
path and authorization boundaries, and add no write capability without separate authorization.
