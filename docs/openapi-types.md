# Generated frontend API types

The FastAPI application is the source of truth for backend wire contracts. The
committed `frontend/src/generated/openapi.json` is a fresh, full OpenAPI export;
`frontend/src/generated/api-schema.ts` is generated from that export. Keep both
artifacts together and do not edit either by hand.

## Regenerate and check

From the repository root, install the locked frontend development dependencies,
then run the explicit generator task:

```bash
mise run setup
cd frontend && npm ci
cd ..
mise run api-types
```

To verify that both artifacts match the current application without changing
them, run:

```bash
mise run setup
cd frontend && npm ci
cd ..
mise run api-types --check
```

The check is intentionally not part of `mise run check` or the SPA build. It
exports OpenAPI from the real application in an isolated process, runs the
locally installed `openapi-typescript` 7.13.0 from the npm lockfile, and compares
both generated outputs byte for byte. Missing or stale output fails; check mode
never repairs files. Commit the two outputs together after regeneration.

## Projection and schema fidelity

The raw JSON snapshot preserves the served OpenAPI document. For TypeScript
generation only, a deep copy receives unique method-specific operation IDs for
the existing six-method `/api` and `/api/{rest}` fallback routes. The projection
retains every path and operation and changes no other OpenAPI data; it does not
alter the IDs served by FastAPI.

Generation keeps deprecated operations and uses `defaultNonNullable: false`.
Consequently, schema properties with defaults can remain optional in generated
types, and request omission/nullability follows the OpenAPI schema rather than
being strengthened globally. The generated definitions describe wire shapes;
UI drafts and transport behavior remain handwritten.
