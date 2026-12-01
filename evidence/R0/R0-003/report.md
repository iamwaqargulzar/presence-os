# Implementation Report — R0-003 PostgreSQL Tenancy and Row Level Security

Written 2026-11-25; updated 2026-12-01 after the independent review. Spec: [R0-003](../../../specs/R0/R0-003-postgres-rls.md). Decisions: [ADR-0036](../../../docs/adrs/ADR-0036-postgres-roles-and-tenant-context.md). Design: [database tenancy and RLS](../../../docs/security/database-tenancy-rls.md).

- Starting commit: `00d2b03` (fix(docs): skip agent worktrees when building the context export), branch based on R0-002; R0-002's worktree secret-scan fix (`f208a1c`) merged in afterwards.
- Resulting commit: the head of branch `feat/R0-003-postgres-rls`. It contains this report, so it cannot name its own hash.
- Execution profile: autonomous side session started by the operator's coordinating session; the owner was away.
- Harness: Claude Code, desktop app.
- Model: Claude Opus 5.5 (`claude-opus-5-5`).
- Reasoning: default for the session.
- Task/spec hash: sha256 `5f902b7eebfc43156836b5fd55d7656a67c9f619de1ddb888ae0b3399b099c94` of `specs/R0/R0-003-postgres-rls.md` (revision 2).
- Changed files: see `git diff --stat 00d2b03..feat/R0-003-postgres-rls`. New: `infra/postgres/roles.sh`, `apps/core/presence_core/{tenancy,rls_testing,models}.py`, migration `0001_tenant_rls_fixtures.py`. Changed: `settings.py`, `tests.py`, new `apps.py`, `Makefile` (migrator password limited to three targets, new `migrate` target), `.env.example`, `.github/workflows/ci.yml` (two new generated credentials), `pyproject.toml` (RUF012 ignore for Django class attributes).
- Migrations: `presence_core` 0001 — TEMPORARY revoked from PUBLIC, two fixture tables, per-table grants to `presence_app`, forced RLS and policies, composite foreign key. Reverse tested in the integration suite (`migrate presence_core zero` and forward again).
- Rollback: revert the branch; locally `docker compose down -v` removes the roles and data.

## What was built
- Roles `presence_migrator` (owns the schema) and `presence_app` (runtime), created idempotently by `infra/postgres/roles.sh` on `make services-up`.
- Two Django aliases; `migrator` exists only for migrate and test jobs, a startup check refuses it anywhere else, and a router allows migrations only on it.
- `tenant_context()`: transaction-scoped `presence.tenant_id`, nested use restores the outer tenant; RLS write denials logged as `rls_denied` with tenant and SQLSTATE only.
- `protect_tenant_table()`: one migration operation for ENABLE + FORCE + policy, with a reverse.
- `unprotected_tenant_tables()` and a test that fails on any unprotected tenant table.
- `TenantIsolationTestCase.assert_crud_isolated()`: reusable SELECT/INSERT/UPDATE/DELETE/no-context checks for later modules.

## Dependencies
None added.

## Tests
- After the review fixes (2026-12-01), in this worktree with `PRESENCE_DB_PORT=15451`: `make check` passes; `make test-integration` passes 14 tests; `make scan-secrets` scans 10 commits and finds no leaks; `tools/gate_selftest.sh` reports that all gates reject seeded violations. Mutation check: with the request-start reset disabled, `test_session_level_tenant_is_reset_at_request_start` fails.
- New tests from the review: the startup check refuses a runtime process with the `migrator` alias and allows migrate and test jobs; the source scan finds no forbidden use in the code and finds each seeded violation; the helper SQL is pinned; the runtime role has no TEMPORARY and cannot connect to `postgres`; a session-level `SET` is reset at request start and refused by `tenant_context`; a wrong policy expression, an extra permissive policy, a view, a materialized view and a SECURITY DEFINER function are each detected.
- Before the review: `make test-integration`: 12 tests pass against PostgreSQL 18.7, queries as `presence_app`:
  - role attributes: not superuser, no BYPASSRLS, no CREATEROLE/CREATEDB, owns no relation, not a member of the owner role, no TRUNCATE;
  - parent and child: cross-tenant SELECT hidden, UPDATE and DELETE affect 0 rows, INSERT into and moving a row to another tenant rejected, other tenant's row unchanged;
  - no tenant context: zero rows, deletes nothing, insert rejected;
  - joins and reverse relations show only own rows; a child cannot reference another tenant's parent;
  - same backend connection used for tenant A then B shows no leak; nested context restores; context cleared after an exception;
  - every tenant table protected; a seeded table without a policy, and one with a policy but no FORCE, are detected;
  - migration 0001 reverses and reapplies;
  - an RLS denial is logged without row contents.
- `make check` passes (format, lint, mypy strict, unit tests, web build and tests).
- `python3 tools/ci_run.py`: static, unit, integration, security and protected-paths pass.
- After merging `f208a1c`, rerun in this worktree: `make check`, `make scan-secrets` (9 commits scanned, no leaks), `make test-integration` (12 tests) and `tools/gate_selftest.sh` (all gates reject seeded violations, including the pre-commit secret scan) all pass.
- The first commit (`4634b15`) ran the pre-commit hook (no `--no-verify`), but before `f208a1c` the hook's gitleaks scanned nothing in a worktree; its diff was checked for secrets by hand, and `make scan-secrets` now covers it.

## Security checks
- Isolation is enforced by the database for both roles (FORCE), so the owner role cannot cross tenants by accident either.
- Foreign-key checks bypass RLS; the composite `(tenant_id, parent_id)` key prevents cross-tenant references and existence probing.
- Passwords come only from `.env` (generated as the bootstrap runbook says) or per-run generated CI values; none in source, fixtures or logs. `roles.sh` reads them with `\getenv`, not on the command line.
- PostgreSQL stays bound to 127.0.0.1 (unchanged `compose.yaml`).

## Acceptance criteria
| Criterion | Result |
|---|---|
| runtime role is not table owner | yes, tested |
| runtime role has no BYPASSRLS | yes, tested |
| tenant A cannot SELECT/INSERT/UPDATE/DELETE tenant B | yes, tested on both tables |
| pooled connection cannot leak tenant context | yes, same-connection test |
| missing tenant context fails closed | yes, tested |
| FORCE RLS used where selected by design | yes, on every tenant table (ADR-0036), tested by detection |
| RLS helper/test framework reusable | yes, `tenancy.py` and `rls_testing.py`; guide in the design doc |
| table without a policy detected automatically | yes, tested with a seeded table |
| isolation holds through joins and relationships | yes, tested |

## Reviewer
An independent Claude Code session (Opus 5.5) reviewed head `219e776` on 2026-11-25 and requested changes: one major finding, no blocker ([review](independent-review.md)). The fixes below are not yet re-reviewed.

## Review findings and fixes
| Finding | Fix |
|---|---|
| F1 major: runtime holds the owner credentials | The `migrator` alias exists only when `PRESENCE_DB_MIGRATOR_PASSWORD` is set. The Makefile passes it only to `services-up`, `migrate` and `test-integration`. `presence_core.apps.check_no_runtime_migrator` refuses to start any other process that has it. `forbidden_db_access` rejects `using("migrator")` / `connections["migrator"]` outside migrations and test helpers. Documented in `.env.example`, the bootstrap runbook and the design doc. |
| F2: session-level SET leaks | `RESET presence.tenant_id` on open connections at every request start. `tenant_context` refuses a session-level value. The source scan rejects `SET presence.` and `set_config(` outside `tenancy.py`. The reviewer's leak is a test. |
| F3: any policy accepted | The check requires exactly one permissive `tenant_isolation` policy for all commands and roles with the expected expression. It flags views, materialized views and foreign tables with `tenant_id`, and SECURITY DEFINER functions, in every application schema. |
| F4: primary key existence oracle | Accepted risk, documented: IDs are generated on the server only; map unique violations to a generic error if client IDs are ever accepted. |
| F5: default privileges in an app migration | Removed. Grants are per table in the creating migration. Append-only rule in "How to add a tenant table". **R0-006 (PR #6) must grant its audit table explicitly (`SELECT, INSERT` only).** |
| F6: migration calls the live helper | `protect_tenant_table` declared frozen (v1); `test_protect_tenant_table_is_frozen` pins its SQL. |
| F7: denials partly observable | Follow-up: log denials outside `tenant_context` and add a counter when metrics infrastructure exists (R0-005 observability). |
| F8: PUBLIC TEMP and CONNECT | TEMPORARY revoked from PUBLIC in migration 0001; CONNECT on `postgres` limited to the migrator in `roles.sh`. Tested. |
| F9: CREATEDB in dev/CI | Unchanged; listed below. |

## Cost/tokens/cache
Not measured; the desktop session does not expose usage to the worker. No paid service used.

## Known limitations
- `presence_migrator` has CREATEDB for test databases; production provisioning must omit it.
- `django_migrations` and `django_content_type` are not granted to `presence_app`.
- Migration 0001 changed after first push (before merge): local volumes migrated earlier need `docker compose down -v`.
- The policy-expression check compares PostgreSQL 18's printed form; a major PostgreSQL upgrade may need the constant updated (the test then fails, it does not pass silently).
- Foreign tables (`f`) are covered by the check's query but not by a seeded test (needs an FDW extension).
- `check_no_runtime_migrator` reads `sys.argv`; a future worker entry point must not be named `manage.py test`.
- F7 observability follow-up above.
- `.github/workflows/ci.yml` and `Makefile` are protected paths; the pull request needs the owner's label.

## Docs updated
`docs/security/database-tenancy-rls.md`, ADR-0036, `.env.example`, `evidence/R0/R0-003/independent-review.md`, `docs/DECISION_REGISTER.md`, `docs/runbooks/developer-bootstrap.md`, `CHANGELOG.md`, compiled exports.
