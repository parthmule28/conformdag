# ADR 0005: What a scanned repository can decide

## Status

Accepted (2026-12-25)

## Context

A scan reads `conformdag.yaml` from the repository it checks. Whoever changes the repository is not
always whoever runs the scan, so each setting needs an owner.

## Decision

The scanned repository describes what to scan. Only whoever starts the scan, through the command
line, the environment or a platform registration, can make it use the network, a container, a
secret or a file outside the repository.

- `semantic.enabled`, `semantic.base_url`, `semantic.api_key_env`, `runtime.enabled` and
  `runtime.image` are accepted in the file and ignored.
- Files the repository names, and a policy pack that lies in a scanned or registered repository
  with its source documents, resolve inside that repository.

## Consequences

- Callers pass `--semantic` with `--semantic-base-url`, set `CONFORMDAG_MODEL_API_KEY`, and pass
  `--runtime` or `--runtime-image`.
- A repository that links to a shared pack, suppression file or cache elsewhere is refused.
- The five keys stay in the configuration schema, so existing files load.

## Alternatives set aside

- A list of trusted repositories kept by the caller. It adds state to manage, and a trusted
  repository's next change is trusted too.
- Documentation only. A written warning does not give a setting an owner.
