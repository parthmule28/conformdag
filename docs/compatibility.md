# ConformDAG compatibility and deprecation policy

ConformDAG preserves documented and tested compatibility surfaces during the beta consolidation program. The distribution version, HTTP API version, policy/schema version, report version and policy/check identifiers are distinct contracts; changing one does not implicitly change the others. Supported surfaces are maintained; soft-deprecated surfaces remain readable/callable and tested but should not be selected for new integrations when a canonical replacement exists. Soft deprecation does not schedule removal, introduce runtime warnings or change output. Explicitly retained incidental historical bindings are compatibility obligations, not recommended new APIs. Removed unsupported surfaces are not revived. Each entry in the inventory records evidence, reason, replacement/owner and removal condition; unknown first-introduced versions are labeled unknown and bounded by verified tag or commit evidence.

No compatibility surface is removed in C30. Future removal requires a separately reviewed decision and explicit approval, a published deprecation/migration notice and approved release window, migration of known internal consumers and assessment of external clients, preserved or migrated persisted artifacts, relevant source/wire/behavior compatibility verification, and separate user-authorized merge. Do not infer that a beta version or lack of observed consumers grants removal permission. Stable /api/v1 fields remain supported at their documented semantics until an approved API transition. Do not silently reinterpret policy identifiers, check kinds, configuration kinds or fix kinds. Existing policy/report schemas and CLI machine-readable shapes remain intact. Finding fingerprint semantics intentionally change after `1.0.0b1`; see [Finding fingerprints](#finding-fingerprints-after-100b1). Historical reports remain readable and are not rewritten.

## Inventory

### Legacy policy-ID routing

Policy IDs remain business identifiers. The compatibility behavior is the fallback that resolves an old policy ID to a check kind when no executable explicit check is selected; it does not make a policy ID a check kind. The current mapping is derived from `CheckSpec.legacy_policy_ids` in [`checks/registry.py`](../src/conformdag/checks/registry.py) and is pinned by the [registry contract tests](../tests/checks/test_registry.py).

| Legacy policy ID | Canonical check kind | First-introduction evidence |
| --- | --- | --- |
| `AIR-DET-001` | `effective-owner` | Unknown; present in [`v0.1.0-beta.1`](https://github.com/parthmule28/conformdag/blob/v0.1.0-beta.1/src/conformdag/evaluator.py). |
| `AIR-DET-002` | `tags` | Unknown; present in [`v0.1.0-beta.1`](https://github.com/parthmule28/conformdag/blob/v0.1.0-beta.1/src/conformdag/evaluator.py). |
| `AIR-DET-003` | `effective-timeout` | Unknown; present in [`v0.1.0-beta.1`](https://github.com/parthmule28/conformdag/blob/v0.1.0-beta.1/src/conformdag/evaluator.py). |
| `AIR-DET-004` | `retry-bounds` | Unknown; present in [`v0.1.0-beta.1`](https://github.com/parthmule28/conformdag/blob/v0.1.0-beta.1/src/conformdag/evaluator.py). |
| `AIR-DET-005` | `module-scope-io` | Unknown; present in [`v0.1.0-beta.1`](https://github.com/parthmule28/conformdag/blob/v0.1.0-beta.1/src/conformdag/evaluator.py). |
| `AIR-DET-006` | `operator-allow-list` | Unknown; present in [`v0.1.0-beta.1`](https://github.com/parthmule28/conformdag/blob/v0.1.0-beta.1/src/conformdag/evaluator.py). |
| `AIR-DET-012` | `ruff-air` | Unknown; earliest verified at commit [`e141a99`](https://github.com/parthmule28/conformdag/commit/e141a99b36bd22b80e99f5468bd383c2aa98a390), after both published beta tags. |

The reason for these aliases is that older packs may identify a deterministic route through the policy ID. For new or edited packs, keep the policy `id` unchanged and state the check kind explicitly:

```yaml
id: AIR-DET-001
enforcement:
  type: deterministic
  deterministic_checks:
    - effective-owner
configuration:
  kind: required-owner
  allowed_values:
    - platform
```

Status: the legacy fallback is retained for existing packs and soft-deprecated for new routing; the policy IDs themselves remain supported. The tests pin the generated legacy views, canonical routing, and the Ruff/tag interaction: [`tests/checks/test_registry.py`](../tests/checks/test_registry.py) and [`tests/test_scan.py`](../tests/test_scan.py). No policy-ID rename or fallback removal is scheduled by C30.

The registry retains generated compatibility views: `LEGACY_POLICY_CHECKS`, `LEGACY_POLICY_EVALUATORS`, and `LEGACY_POLICY_CONFIGURATION_KINDS`. Their source is the same catalogue; use canonical check kinds and the `CHECK_SPECS`, `CHECK_EVALUATORS`, and `CHECK_CONFIGURATION_KINDS` views for new routing. Evaluator dispatch and Ruff preflight use the same executable check-kind resolver, so a legacy Ruff ID does not select Ruff when an explicit non-Ruff check wins. First-introduced versions of the generated views are unknown; their catalogue derivation is verified at [C03 `8a20b4e`](https://github.com/parthmule28/conformdag/commit/8a20b4e3623d807f13e29094a7b1020563a38f14). The ordered check-package exports and view identities are recorded in [`checks/__init__.py`](../src/conformdag/checks/__init__.py) and [`tests/checks/test_registry.py`](../tests/checks/test_registry.py). The legacy-ID projections are compatibility-only; the executable check-kind registry remains supported. No removal is scheduled in C30.

`AUTOFIX_KINDS`, `PROPOSED_ONLY_KINDS`, and `MANUAL_KINDS` remain available from [`fixing/codemods.py`](../src/conformdag/fixing/codemods.py) for historical callers. First-introduced versions are unknown; these three names are verified in [`v1.0.0-beta.1`](https://github.com/parthmule28/conformdag/blob/v1.0.0-beta.1/src/conformdag/fixing/codemods.py). The canonical [`checks.registry`](../src/conformdag/checks/registry.py) sets derive from fixability metadata, and the codemod aliases reference those same objects. Use the registry for new fixability imports. The identity and fixability contract is covered by [`tests/checks/test_registry.py`](../tests/checks/test_registry.py); no alias removal is scheduled in C30.

### CLI entry point and explain alias

The installed entry point remains `conformdag = "conformdag.cli:app"` ([`pyproject.toml`](../pyproject.toml)); the CLI package and its frozen command/help contract are covered by [`tests/cli/test_cli_contract.py`](../tests/cli/test_cli_contract.py). The entry point is supported and no removal is scheduled in C30. Its first-introduced version is unknown; the unchanged entry is verified in [`v0.1.0-beta.1`](https://github.com/parthmule28/conformdag/blob/v0.1.0-beta.1/pyproject.toml), before the package split at [C28 `3d39d4a`](https://github.com/parthmule28/conformdag/commit/3d39d4a29c041bc141afffd1d1f5c9af8a7854d9).

The hidden root command `conformdag explain POLICY_ID` is a retained compatibility alias, present in [`v0.1.0-beta.1`](https://github.com/parthmule28/conformdag/blob/v0.1.0-beta.1/src/conformdag/cli.py); its first-introduced version is unknown. The canonical command is `conformdag policy explain POLICY_ID`. Both delegate to the same machine-readable policy explanation; the callback identity, metadata, hidden registration, output, and exit behavior are frozen by [`tests/cli/test_cli_contract.py`](../tests/cli/test_cli_contract.py). Prefer the canonical command in new integrations. No removal is scheduled in C30.

The `conformdag.cli.policy.explain` import, verified at the C28 package split, remains the identical callback as `conformdag.compat.cli.explain`; prefer `conformdag.cli.policy.policy_explain` for new Python integrations. Its first tagged version is unknown. Its identity and signature are covered by the same CLI contract test.

### Python import facades

These package facades remain supported public imports. Their exact exported names or membership are frozen by the linked source `__all__` lists and tests; the owner submodules are the implementation locations, not a requirement for callers to change imports.

After `1.0.0b1`, `conformdag.platform.demo` is no longer in the package. It built the sample data for `mise run demo` and was never a supported import.

| Public import | Reason and current owner | Version evidence and exact membership |
| --- | --- | --- |
| `conformdag.analysis` | Public source-analysis facade over `analysis.airflow`, `analysis.cache`, `analysis.discovery`, and `analysis.models`. | First version unknown; the flat module is present in `v0.1.0-beta.1`. Package split: [`5a69fa1`](https://github.com/parthmule28/conformdag/commit/5a69fa1d09241e6083a41dfb89a754fa5133db9c). Exact facade members and identities: [`analysis/__init__.py`](../src/conformdag/analysis/__init__.py), [`tests/analysis/test_models.py`](../tests/analysis/test_models.py). |
| `conformdag.models` | Stable model and pickle-global facade over `models.*`. | First version unknown; the flat module is present in `v0.1.0-beta.1`. Package split: [`bc2ef22`](https://github.com/parthmule28/conformdag/commit/bc2ef228351f255383c117972d6d8fbd96977b5b). The exact ordered historical export set and trusted pickle fixtures are in [`tests/models/test_legacy_contract.py`](../tests/models/test_legacy_contract.py). |
| `conformdag.policy` | Stable policy-pack API facade over `policy.loading`, `policy.provenance`, `policy.validation`, and `policy.hashes`. | First version unknown; the flat module is present in `v0.1.0-beta.1`. Package split: [`a9567eb`](https://github.com/parthmule28/conformdag/commit/a9567ebdb1c54d2524a629f2a971df0f0db272cf). Exact exports and identities: [`policy/__init__.py`](../src/conformdag/policy/__init__.py), [`tests/test_policy.py`](../tests/test_policy.py). |
| `conformdag.reporting` | Stable report normalization, suppression, SARIF, and HTML facade. | First version unknown; the flat module is present in `v0.1.0-beta.1`. Package split: [`022fcf4`](https://github.com/parthmule28/conformdag/commit/022fcf45ac2fbd33d88f0e57e14434c61b219712). Exact exports and identities: [`reporting/__init__.py`](../src/conformdag/reporting/__init__.py), [`tests/reporting/test_import_contract.py`](../tests/reporting/test_import_contract.py). |
| `conformdag.runtime` | Stable runtime profile, manifest, and Docker execution facade, including frozen incidental wildcard bindings. | First version unknown; the flat module is present in `v0.1.0-beta.1`. Package split: [`9c77d34`](https://github.com/parthmule28/conformdag/commit/9c77d348d46c25068ad6a8e3a53919705a296fba). Exact wildcard set and owner identities: [`runtime/__init__.py`](../src/conformdag/runtime/__init__.py), [`tests/runtime/test_runtime_package_structure.py`](../tests/runtime/test_runtime_package_structure.py). |
| `conformdag.semantic` | Stable semantic evaluation facade, including frozen incidental wildcard bindings. | First version unknown; the flat module is present in `v0.1.0-beta.1`. Package split: [`f936b10`](https://github.com/parthmule28/conformdag/commit/f936b10635bbdc8c796201732832fea533914c1e). Exact wildcard set and package/shim identities: [`semantic/__init__.py`](../src/conformdag/semantic/__init__.py), [`tests/semantic/test_semantic_facade.py`](../tests/semantic/test_semantic_facade.py). |

All facades in this table remain supported, with no C30 removal or caller-migration requirement.

The following additional package and owner entry points were inspected. They remain supported/current APIs or implementation owners; this inventory does not deprecate them. Their exact package exports or alias membership are defined in the linked source. First-introduced versions are unknown unless a tag or commit boundary is stated.

| Package or owner | Reason and owner/status | Earliest verified evidence and exact membership/consumer tests |
| --- | --- | --- |
| `conformdag.agent` | Supported agent API over its config, pipeline, policy-review, PR, triage, and verifier owners. | Present in `v1.0.0-beta.1`; exact exports: [`agent/__init__.py`](../src/conformdag/agent/__init__.py); consumers: [`tests/test_agent.py`](../tests/test_agent.py). |
| `conformdag.fixing` | Supported fix-engine API; implementations remain in the package owners. | Present in `v1.0.0-beta.1`; exact exports: [`fixing/__init__.py`](../src/conformdag/fixing/__init__.py); consumers: [`tests/test_fixing.py`](../tests/test_fixing.py). |
| `conformdag.checks` | Current check catalogue and generated views; canonical routing owner. | First version unknown; catalogue commit [`8a20b4e`](https://github.com/parthmule28/conformdag/commit/8a20b4e3623d807f13e29094a7b1020563a38f14). Exact exports and generated-view tests: [`checks/__init__.py`](../src/conformdag/checks/__init__.py), [`tests/checks/test_registry.py`](../tests/checks/test_registry.py). |
| `conformdag.application` | Supported transport-neutral scan workflow and contracts. | First version unknown; earliest verified package-owner commit [`88a817e`](https://github.com/parthmule28/conformdag/commit/88a817eaf4f8fbe19e7fbcec36a4c06dc306f57b). Exact exports and consumers: [`application/__init__.py`](../src/conformdag/application/__init__.py), [`tests/application/test_scan.py`](../tests/application/test_scan.py), [`tests/application/test_outcomes.py`](../tests/application/test_outcomes.py). |
| `conformdag.bundled` | Owner for documented built-in community pack references. | First version unknown; alias implementation commit [`fc8c04e`](https://github.com/parthmule28/conformdag/commit/fc8c04e704784ed9739c628bad818dd0514f5c07). Exact alias set and behavior: [`bundled/__init__.py`](../src/conformdag/bundled/__init__.py), [`tests/test_policy.py`](../tests/test_policy.py). |
| `conformdag.security` | Current credential-redaction utility package. | First version unknown; earliest verified owner commit [`7f6f179`](https://github.com/parthmule28/conformdag/commit/7f6f179901030822ac3b95ac91b33af24b6d68bc). Exact exports: [`security/__init__.py`](../src/conformdag/security/__init__.py); redaction consumers: [`tests/checks/test_evaluator_redaction.py`](../tests/checks/test_evaluator_redaction.py), [`tests/test_semantic.py`](../tests/test_semantic.py). |
| `conformdag.platform.app` core names | `API_PREFIX`, `require_admin`, `create_app`, and `load_settings` remain canonical in the application module; DTO re-exports are listed separately below. | First version unknown; the platform application is present in `v1.0.0-beta.1`. Source and HTTP consumers: [`platform/app.py`](../src/conformdag/platform/app.py), [`tests/platform/test_platform_app.py`](../tests/platform/test_platform_app.py). |
| `conformdag.platform.persistence.{models,migrations,scans,baselines,retention}` | Canonical persistence implementation owners; `platform.persistence.__init__` has no package-level re-exports. | First version unknown; ownership split at [`3e88061`](https://github.com/parthmule28/conformdag/commit/3e88061cb0ccc56e9f1ceaf63cb3a52f952ccbd0). Exact owner membership and contracts: [`tests/platform/test_persistence_contract.py`](../tests/platform/test_persistence_contract.py). |

No deprecation or removal of the additional APIs and owners in this table is scheduled in C30.

The following are compatibility-only import aliases, retained for callers of older module paths. They are soft-deprecated in documentation only; the canonical replacement is the indicated owner. The exact member sets are linked rather than restated as a second runtime registry.

| Compatibility import | Reason and canonical owner | Version evidence, tests, and migration |
| --- | --- | --- |
| `conformdag.evaluator` | Retains historical evaluator names and generated views; canonical implementations are in the `conformdag.checks` owner modules. | First version unknown; the module is present in `v0.1.0-beta.1`; facade commit [`b5eb56e`](https://github.com/parthmule28/conformdag/commit/b5eb56e98a104d28e179e997e5bb5fdd184b8cde). Exact `__all__` and class/view identity: [`evaluator.py`](../src/conformdag/evaluator.py), [`tests/checks/test_imports.py`](../tests/checks/test_imports.py). For example, import `evaluate_deterministic` from `conformdag.checks.evaluate` and registry views from `conformdag.checks.registry`. |
| `conformdag.semantic_evaluator` | Keeps the old semantic evaluator module path; canonical owner is `conformdag.semantic.evaluator`. | First version unknown; the module is present in `v0.1.0-beta.1`; the package move is [`f936b10`](https://github.com/parthmule28/conformdag/commit/f936b10635bbdc8c796201732832fea533914c1e), and the shim is verified at [`b150eed`](https://github.com/parthmule28/conformdag/commit/b150eed512e0a6969ae0efde8c6abbb30cbf0fa3). Exact wildcard membership and identity: [`tests/semantic/test_semantic_facade.py`](../tests/semantic/test_semantic_facade.py). Prefer `conformdag.semantic.evaluator`. |
| `conformdag.platform.db` | Preserves historical persistence imports, pickle globals, and signatures; the five canonical owners are `platform.persistence.models`, `.migrations`, `.scans`, `.baselines`, and `.retention`. | First version unknown; the old module is present in `v1.0.0-beta.1`; ownership split: [`3e88061`](https://github.com/parthmule28/conformdag/commit/3e88061cb0ccc56e9f1ceaf63cb3a52f952ccbd0). Exact `__all__`, owner identities, and pickle/signature contracts: [`db.py`](../src/conformdag/platform/db.py), [`tests/platform/test_persistence_contract.py`](../tests/platform/test_persistence_contract.py). Prefer the specific `platform.persistence.*` owner. |
| `conformdag.platform.app` request DTO imports | Preserves request-model imports from the former application module; canonical owner is `conformdag.platform.contracts`. | All seven current re-exports are `BaselineSetRequest`, `PolicyUpsertRequest`, `PolicyVocabularyRequest`, `RepositoryCreate`, `SuppressionCreate`, `SuppressionUpdate`, and `WorkspaceLoadRequest`; their exact bindings are in [`app.py`](../src/conformdag/platform/app.py) and [`tests/platform/test_platform_contracts.py`](../tests/platform/test_platform_contracts.py). The four `RepositoryCreate`, `WorkspaceLoadRequest`, `SuppressionCreate`, and `SuppressionUpdate` classes are present in `v1.0.0-beta.1`; first versions of the others are unknown, with earliest verified commits [`8b7bef4`](https://github.com/parthmule28/conformdag/commit/8b7bef46526646956cdafb4091ff4a7361446dfc) (`BaselineSetRequest`), [`7144909`](https://github.com/parthmule28/conformdag/commit/7144909de525fab44bdc2d27d876978ad024d945) (`PolicyUpsertRequest`), and [`3a7e213`](https://github.com/parthmule28/conformdag/commit/3a7e2132868a3e54a00b70bbbe58d732c000ed1c) (`PolicyVocabularyRequest`). The seven application re-exports are verified at [`c1c8fb0`](https://github.com/parthmule28/conformdag/commit/c1c8fb0d11b5c26a5d359fed9a6537c79538e43c). Prefer imports from `conformdag.platform.contracts`. |

For each compatibility-only import alias above, no removal is scheduled in C30; the future-removal condition is the separately reviewed and approved process stated above. The `conformdag.compat` implementation package is an internal boundary, not a new recommended caller API.

### Policy HTTP vocabulary

`/api/v1/packs/{pack_name}/policies/{policy_id}` retains its existing request and response projection. New clients send `deterministic_checks` and `configuration` in the request. The check list maps to `enforcement.deterministic_checks` in the policy pack. For example, this is the vocabulary portion of an update:

```json
{
  "deterministic_checks": ["effective-owner"],
  "configuration": {
    "kind": "required-owner",
    "allowed_values": ["platform"]
  }
}
```

The compatibility pair `check_kind` and `check_config` remains accepted and marked deprecated in the request schema. Responses still project both legacy fields alongside the canonical fields. `check_kind` means `configuration.kind` (`required-owner` in this example), not the evaluator check kind (`effective-owner`). When sending the legacy vocabulary, provide the pair together:

```json
{
  "check_kind": "required-owner",
  "check_config": {
    "kind": "required-owner",
    "allowed_values": ["platform"]
  }
}
```

The aliases exist for existing clients; the typed normalization owner is [`policy.editing`](../src/conformdag/policy/editing.py), and the existing HTTP request/response projection is in [`platform/routes/packs.py`](../src/conformdag/platform/routes/packs.py). First-introduced versions are unknown: `PolicyUpsertRequest` and the legacy pair are verified from commit [`7144909`](https://github.com/parthmule28/conformdag/commit/7144909de525fab44bdc2d27d876978ad024d945); canonical vocabulary was added at [`3a7e213`](https://github.com/parthmule28/conformdag/commit/3a7e2132868a3e54a00b70bbbe58d732c000ed1c). Tests pin legacy-only, canonical-only, equal-both, conflict, missing-pair, embedded-kind, null/omitted, invalid-configuration, invalid-status, exact 422 diagnostics, rejected-write byte preservation, response projection equality, and deprecated request fields in [`tests/platform/test_platform_packs_gates.py`](../tests/platform/test_platform_packs_gates.py) and [`tests/policy/test_editing.py`](../tests/policy/test_editing.py). The canonical YAML form does not contain either transport alias. Neither request aliases nor `/api/v1` policy routes are removed in C30.

### Reports, schemas, and persisted artifacts

`ScanReport` accepts report versions `"1"` and `"2"` and defaults new reports to `"2"` ([`models/report.py`](../src/conformdag/models/report.py)). The v1-only reader/default is present in [`v0.1.0-beta.1`](https://github.com/parthmule28/conformdag/blob/v0.1.0-beta.1/src/conformdag/models.py); accepting both versions with v2 as the default is present in [`v1.0.0-beta.1`](https://github.com/parthmule28/conformdag/blob/v1.0.0-beta.1/src/conformdag/models.py). First-introduction versions beyond those verified tags are unknown. Readers preserve the supplied version; they do not upgrade historic report payloads. Round-trip/default contracts are in [`tests/models/test_report_values.py`](../tests/models/test_report_values.py).

Actual consumers are covered for both report versions: agent report loading and aggregation in [`tests/test_agent.py`](../tests/test_agent.py), CLI scan-baseline loading in [`tests/cli/test_cli_scan.py`](../tests/cli/test_cli_scan.py), application baseline conversion in [`tests/application/test_scan.py`](../tests/application/test_scan.py), and byte-compatible stored HTTP JSON export in [`tests/platform/test_platform_scans.py`](../tests/platform/test_platform_scans.py). These tests complement the report model round-trip checks; they do not claim migration or rewriting of historical artifacts.

The seven checked-in JSON schema names are `policy-pack`, `project-config`, `runtime-manifest`, `scan-report`, `semantic-request`, `semantic-response`, and `suppression`. Their exact model mapping and byte/live-schema contract are listed in [`tests/models/test_legacy_contract.py`](../tests/models/test_legacy_contract.py). These versioned schemas remain supported; first-introduction versions are unknown, with the files verified in `v0.1.0-beta.1`. No schema change or removal is part of C30.

Historical finding rows may lack `end_line`; the platform migration adding the nullable field is verified at commit [`e8e83f7`](https://github.com/parthmule28/conformdag/commit/e8e83f732982e61f1e3c91d4e75e98b8bfd3997c). The field remains nullable for old rows, as pinned by [`test_finding_payload_keeps_legacy_rows_readable_without_end_line`](../tests/platform/test_platform_scans.py). This is a reader-compatibility fact, not a claim that old rows are rewritten.

### Finding fingerprints after `1.0.0b1`

Finding fingerprint strings remain SHA-256 values with the same report fields, but deterministic
source anchors no longer use source positions. An identity that formerly held a line now follows
its source subject; a duplicate DAG or task name uses its DAG identity and task-group path. A unique
named DAG or task whose old anchor held no line keeps its old fingerprint. See the full
[fingerprint contract](architecture/fingerprints.md#deterministic-source-anchors).

There is no migration of saved reports, local suppressions, platform suppressions, or baselines.
Old reports are still readable. Historical platform finding rows keep their stored fingerprints;
platform artifact retention can remove old report JSON while leaving the scan and finding rows.
New scans store new fingerprints, and report consumers should treat them as opaque identity values.

When a local suppression no longer matches, the scan report lists `SUPPRESSION_UNMATCHED` and the
suppression has no effect. Review the new finding, then update `.conformdag/suppressions.yaml` with
the fingerprint from the current report only if the exception is still intended. For a
`no-new-findings` gate, an old baseline can make the changed finding appear new. Review the current
report, resolve or accept its findings, and use a new complete JSON report with `--baseline` on
subsequent scans.

Platform scans use the new fingerprint in the same way. The old suppression row stays historical
and is reported as unmatched; create a new platform suppression from the current finding when the
exception still applies. The platform baseline is not rewritten: after review, select a successful,
complete scan with `conformdag baseline set <scan-id>` to make its current identities the baseline.

### Built-in packs, runtime, and external clients

Both built-in community references, `community` and `builtin:community`, are supported, with no C30 removal scheduled. Their first-introduced version is unknown; both are present in [`v1.0.0-beta.1`](https://github.com/parthmule28/conformdag/blob/v1.0.0-beta.1/src/conformdag/bundled/__init__.py). The aliases resolve to the bundled community pack; current user guidance is in [`docs/user-guide.md`](user-guide.md), with tests in [`tests/test_policy.py`](../tests/test_policy.py) and [`tests/cli/test_cli_installations.py`](../tests/cli/test_cli_installations.py).

Airflow profile `3.3.0` is the maintained supported runtime profile, with no C30 removal scheduled; the release evidence is recorded in [`docs/release.md`](release.md) and the profile owner is [`runtime/profiles.py`](../src/conformdag/runtime/profiles.py). Its first-introduced version is unknown; it is verified in `v0.1.0-beta.1`. Airflow `2.11.2` was removed before publication and is unsupported; the release record explicitly says it was removed before publication. Do not treat historical build or benchmark references as support evidence.

The stable `/api/v1` contract and its documented field semantics remain supported; no route or field removal is scheduled in C30. The frontend client is an internal consumer ([`frontend/src/api.ts`](../frontend/src/api.ts)); it does not establish the full set of external clients. External repositories, user packs, stored reports, and downstream Python imports are not exhaustively observable, so no external usage count or claim of complete consumer discovery is made. Earliest verified `/api/v1` evidence is `v1.0.0-beta.1`; first-introduced version is unknown.

### Settings read from the scanned repository

In releases after `1.0.0b1`, these settings come from the command line. Files that set the keys
still load. See [ADR 0005](adr/0005-repository-settings-boundary.md).

| Key | Use instead |
| --- | --- |
| `semantic.enabled` | `--semantic` |
| `semantic.base_url` | `--semantic-base-url` |
| `semantic.api_key_env` | put the key in `CONFORMDAG_MODEL_API_KEY` |
| `runtime.enabled` | `--runtime` or `--runtime-image` |
| `runtime.image` | `--runtime-image` |

Paths that `conformdag.yaml` names, and a policy pack that lies in the repository with its source
documents, must also resolve inside the repository. To use a pack kept elsewhere, pass
`--policy-pack` or register its own path, not a link to it from inside the repository. Move a
shared suppression file or cache into the repository.

### Packs pulled by `1.0.0b1`

`1.0.0b1` stored the source of `pack pull` as typed, in `.conformdag-pull.yaml` and in the Git
settings of the copy. After `1.0.0b1`, what is stored has no user name, password or query from the
URL; an SSH address keeps its user name. If a URL you pulled from had any of them, pull that pack
again: a successful pull replaces the copy.

### Cached semantic answers

After `1.0.0b1`, a cached semantic answer belongs to the server that gave it: the scheme, host, port
and path of its base URL. Answers cached before are asked for once more, so the first semantic scan
after an upgrade calls the provider again. The older entries stay in the cache file and are not
read; delete the file to remove them.

### The agent's verdict cache

Releases up to `1.0.0b1` keep the verifier's verdicts in `.conformdag/agent-verdict-cache.json` in
the scanned repository. After `1.0.0b1`, they are kept in
`$XDG_CACHE_HOME/conformdag/agent-verdicts.json`, by default
`~/.cache/conformdag/agent-verdicts.json`. The old file is not read, written or deleted, so you can
remove it. The first run after an upgrade asks the model again. A CI job that keeps verdicts between
runs has to save the new directory.

### The `owner` argument of `DAG()`

Airflow reads a DAG's owner from `default_args["owner"]`. Airflow `3.3.0` does not accept `owner` as
a `DAG()` argument, so such a file does not load. Releases up to `1.0.0b1` accepted `DAG(owner=...)`
as an approved owner, and `fix --apply` in `1.0.0b1` wrote it.

After `1.0.0b1`, `effective-owner` reports `DAG(owner=...)` as a `FAIL`, whatever else the call says.
Run `conformdag fix --apply` to move the value into `default_args`; an argument that `1.0.0b1` wrote
is moved the same way. The fix keeps the value when the policy allows it. If it cannot edit safely,
it leaves the owner as it is and reports a residual, and you move the value by hand.

- Such a finding has its own fingerprint, so a suppression or baseline entry written for the earlier
  finding no longer matches it.
- In the remediation payload of `required-owner`, `kwarg` is now `default_args`.
- Parse cache entries written by an earlier release are not read. The first scan after an upgrade
  parses every file again.

### DAGs and tasks made by decorators and sensors

Releases up to `1.0.0b1` read DAGs from `DAG(...)` calls, and tasks from `*Operator(...)` calls and
`@task` functions. After `1.0.0b1`, these are checked as well: `@dag` functions, `DAG` and operator
classes under an import alias, sensors, `.partial()`, `@task.<kind>`, `@setup`, `@teardown` and
`.override()`.

- A repository can get new findings in files that did not change: owner, tags, start date and
  catchup on the added DAGs, timeout and retries on the added tasks, forbidden operators in
  `.partial()` calls, loops that make DAGs with `@dag`, and the module-scope checks in the body of
  a `@dag` function. They are not in your baseline, so a `no-new-findings` gate fails on each new
  `FAIL` or `ERROR` among them. Fix them, with `conformdag fix --apply` first, or take a new scan
  report as the baseline.
- A task inside a `@dag` function, or of a DAG written under an alias of `DAG`, now gets that
  DAG's `default_args`, so its effective settings and findings can change.
- Airflow ignores the settings of a `@task(...)` written above `@setup` or `@teardown`. They are no
  longer read, so the findings of such a task can change.
- A function used only through `.override()` is no longer reported for a setting that every copy
  sets itself, and a call of what `.override()` returns is no longer a dynamic call that needs
  review.
- Other findings on what was checked before keep their status and fingerprint.
- `fix` leaves more to you where a task group around a call, or a second DAG, may set the value that
  it would write, and where the value would also reach an `.override()` copy that takes it from
  `default_args`.

### Policy packs written for `1.0.0b1`

Releases up to `1.0.0b1` loaded a pack that named a check they did not know, and did not compare a
check with the policy's `configuration.kind`. After `1.0.0b1`, such a pack does not load, and the
message says what to write. The pack that shipped with `1.0.0b1` is one of them.

| In the pack | What to write |
| --- | --- |
| `deterministic_checks: [logging-calls]`, as in AIR-SEM-003 of the shipped pack | `sensitive-logging`. `1.0.0b1` ran nothing for the old name. This check reports module-level constants with credential-like names, and its findings block. To keep the old result, remove `deterministic_checks` from that policy. |
| A configuration kind used as a check name, such as `required-owner` | The check that reads it, such as `effective-owner` |
| `idempotence`, `orchestration-boundary` or `approved-abstractions` as a check | Remove it. Only semantic review reads these configurations |
| Any other unknown name | A [check](policy-authoring.md#checks), or remove it |
| A check that does not read the policy's `configuration.kind`, also as a second check | One check per policy, the one that reads its `configuration.kind` |
| An `ACTIVE` policy with no `deterministic_checks` whose ID is a [legacy alias](#legacy-policy-id-routing) of a check with another configuration kind. `AIR-DET-012` is an alias after `1.0.0b1` | Name the check in `deterministic_checks`. For a semantic configuration, give the policy another ID |

Only `ACTIVE` policies are compared with their configuration kind. Every `configuration.kind` and
field that `1.0.0b1` accepted is still accepted.

### SARIF files of incomplete scans

Releases up to `1.0.0b1` wrote a SARIF file that did not say that the scan was incomplete. After
`1.0.0b1`, such a file has `executionSuccessful: false`, and GitHub code scanning refuses it with
the processing error "unsuccessful execution", so its findings do not appear there.

If you upload the file yourself, for example with `github/codeql-action/upload-sarif`, fix the file
that cannot be checked, or exclude it with `scan.exclude` in `conformdag.yaml`. The ConformDAG
GitHub Action stops after exit 3 and does not upload, as before. See
[what a scan could not check](user-guide.md#what-a-scan-could-not-check).

### Scans that check nothing

After `1.0.0b2`, a scan that finds no Python file is incomplete: `scan`, `fix` and `agent run` exit
with `3`, and a scan in the platform fails. Up to `1.0.0b2` it counted as a pass. If a repository has
its DAGs elsewhere, set `scan.include` in `conformdag.yaml`. A CI job for a repository without DAGs
has to skip the scan or accept exit code `3`.

A scan that checks no policy still exits with `0`, and now reports `NO_POLICIES_CHECKED`.

### Incomplete fix and agent runs

After `1.0.0b1`, `fix` and `agent run` exit with `3` when the scan is incomplete. Verified patches
are still printed by `fix` and may still be applied by `fix --apply` or `agent run`. A CI job that
has to continue must accept exit code `3` explicitly; it must not treat the incomplete scan as
complete.
