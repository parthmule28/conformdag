# Project documentation

Using ConformDAG:

- [User guide](user-guide.md): installation, configuration, scans, fixes, the agent and exit codes.
- [Configuration reference](configuration.md): application, Compose, and maintainer settings, defaults, and requirements.
- [Policy authoring](policy-authoring.md): write, validate and gate a policy pack.
- [Platform deploy guide](platform-deploy.md): the dashboard, worker and PostgreSQL under Compose.
- [Platform logs](observability.md): log events, their fields and what stays out of them.
- [Security model](security.md): trust boundaries, secrets and known limits.
- [Threat model](threat-model.md): each boundary's controls, regression tests and remaining limits.
- [Compatibility and deprecation policy](compatibility.md): supported surfaces and retained aliases.

Changing ConformDAG:

- [Architecture](architecture.md): layers, scan flow, ownership and state.
- [Development](development.md): setup, commands, tests and extension recipes.
- [Fingerprint contracts](architecture/fingerprints.md): how findings and reports are identified.
- [Architecture decision records](adr/README.md): durable technical decisions.
- [Generated frontend API types](openapi-types.md): generation and drift checks.
- [Dependency inventory](dependency-inventory.md): what each package and tool is for.

Releases and plans:

- [Release checklist](release.md): publication gates and release evidence.
- [Roadmap](roadmap.md): completed scope and follow-up work.
- [Consolidation plan](consolidation/README.md): the current restructuring backlog and its rules.
