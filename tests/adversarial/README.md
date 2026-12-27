# Adversarial whole paths

These cases exercise public command, provider, API, and worker boundaries. They supplement the focused tests in the threat model rather than duplicating their unit cases.

| Case | Threat-model controls |
| --- | --- |
| `test_repository_cli.py::test_real_cli_commands_keep_hostile_repository_input_contained` | Scanned repository: source is parsed without import; outside links and project-selected packs stay contained; project settings do not start optional phases. |
| `test_repository_cli.py::test_cli_ruff_rules_ignore_a_repository_ruff_configuration` | Scanned repository: Ruff uses isolated settings. |
| `test_repository_cli.py::test_pack_pull_rejects_a_hostile_local_git_pack_without_changing_its_source` | Policy packs and pulling them: pack validation precedes cache publication. |
| `test_repository_cli.py::test_agent_run_leaves_git_state_and_unrelated_dirty_files_unchanged` | Agent and Git: local agent fixes do not change the current branch or unrelated edits. |
| `test_provider.py` | Semantic provider and answers: malformed and valid responses, instruction text, credentials, redirects, and bounded requests. |
| `test_platform.py` | Platform: repository registration, SQLite worker execution, API status/report responses, and malformed request validation. |

`tests/test_source_fidelity.py` already exercises the ordinary scan/fix path, and `platform/test_platform_worker.py::test_worker_executes_queued_scan_end_to_end` covers an ordinary worker run. This suite adds hostile inputs at those boundaries. It does not invoke PR publication or a Docker runtime.
