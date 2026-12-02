# R0-003 Independent Review

Posted on pull request #4 by an independent Claude Code session on 2026-11-25. It is copied below the line unchanged, except that every heading is one level lower. The fixes are listed in [the report](report.md#review-findings-and-fixes) and [ADR-0036](../../../docs/adrs/ADR-0036-postgres-roles-and-tenant-context.md).

---

## R0-003 independent security review

- Pull request: #4 (`feat/R0-003-postgres-rls`), head `219e776`
- Reviewed against: `specs/R0/R0-003-postgres-rls.md`, ADR-0036, `docs/security/database-tenancy-rls.md`, `evidence/R0/R0-003/report.md`
- Diff: `git diff origin/feat/R0-002-ci-environments...HEAD`, plus the connected code (settings, router, `infra/postgres/roles.sh`, Makefile, compose)
- Reviewer: an independent Claude Code session (Opus 5.5) that did not write the code. No code was changed. Every mutation below was made in place, tested, then reverted with `git checkout`; the tree is clean.
- Date: 2026-11-25

### Verdict

**Changes requested. No blocker. One major finding.**

The RLS core is sound. Every tenant table has ENABLE and FORCE. The policy covers all commands with matching USING and WITH CHECK. The tenant context is transaction-scoped, and the code fails closed. The runtime role is not the owner and has no BYPASSRLS. The tests run as the runtime role, and they catch every weakened policy I tried.

The major finding is that the runtime process holds the owner (migrator) credentials. This breaks the spec's rule that the migration role is "never used at runtime". I showed live that one `connections["migrator"]` call in the web process can turn off FORCE and read every tenant's rows. Fix it before merge, or record it as an owner-accepted exception with a deadline, before R0-004 adds request handling. The minor findings can go into follow-up tasks.

### Gate results

| Gate | Result |
|---|---|
| `make check` | pass (rc=0) |
| `make test-integration` | pass (rc=0): 12 tests OK; `makemigrations --check` reports "No changes detected" |
| `tools/gate_selftest.sh` | pass (rc=0): every gate rejected its seeded violation |

Environment: `.env` built from `.env.example` with `PRESENCE_DB_PORT=15441` and random passwords (`openssl rand -hex 24`); PostgreSQL 18.7 in compose. `.env` is git-ignored and was not committed.

### Mutation testing (do the tests fail when isolation is weakened?)

Each mutation was applied to `apps/core/presence_core/tenancy.py` or `settings.py`, followed by `make test-integration`, then reverted.

| # | Mutation | Result |
|---|---|---|
| M1 | Policy `USING (true) WITH CHECK (true)` | killed: 11 failures, 3 errors |
| M2 | `WITH CHECK (true)` only | killed: 5 failures (insert into another tenant, insert with no context, denial logging) |
| M3 | Fail-open `coalesce(current_tenant, tenant_id)` | killed: 3 failures |
| M4 | FORCE removed | killed, but only by the detection test and the migration test. The isolation tests still pass because the runtime role is not the owner, as intended. |
| M5 | RLS not enabled | killed: 14 failures, 3 errors |
| M6 | `set_config(..., false)` (session scope) | killed: 4 failures (pooled leak, cleared after an error, no context) |
| M7 | Runtime alias connects as `presence_migrator` | killed by 1 test only (the role-attribute test). FORCE keeps the isolation tests passing even as the owner, so that single test is the only guard. Keep it. |

The suite is effective.

### Live probes (dev database migrated with `--database migrator`)

Good:
- `presence_app` is NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOINHERIT. It owns nothing, has no role memberships and has no CREATE on `public`.
- Both fixture tables have `relrowsecurity = t` and `relforcerowsecurity = t`. `presence_app` has `arwd` only, with no TRUNCATE, REFERENCES or TRIGGER.
- There are no SECURITY DEFINER functions or views in `public`.
- `pg_stats` shows `presence_app` 0 rows for the RLS tables, so column statistics do not leak.
- A malformed tenant value raises a uuid cast error, so it fails closed.
- `manage.py migrate` without `--database migrator` fails loudly with "permission denied for schema public", so it fails closed.
- The composite FK `(tenant_id, parent_id)` stops a child row from pointing at another tenant's parent.

Problems (detailed in the findings below):
- From the runtime Django process, `connections["migrator"]` ran `ALTER TABLE ... NO FORCE ROW LEVEL SECURITY` and then `.using("migrator")` read all 51 of tenant B's rows. I rolled this back and confirmed `relforcerowsecurity` is still `t`.
- A session-level `SET presence.tenant_id = '<B>'` run as `presence_app` outside any transaction persists on the connection: 51 of tenant B's rows were visible with no `tenant_context`.
- Primary-key existence oracle: tenant A inserting a row with tenant B's UUID gets `duplicate key value violates unique constraint presence_core_rlsfixtureparent_pkey`; a fresh UUID inserts fine.
- `presence_app` has TEMP on the database and CONNECT to the `postgres` database, both through PUBLIC.

### Findings

#### F1 — MAJOR: the runtime process holds the owner credentials

- **Where:** `apps/core/presence_core/settings.py:35-39`. The `migrator` alias (USER `presence_migrator`, password from `PRESENCE_DB_MIGRATOR_PASSWORD`) is defined in the same settings module the web and worker processes load. Only the router's `allow_migrate` restricts it, and that restricts migrations, not queries.
- **Spec:** `specs/R0/R0-003-postgres-rls.md` says the migration/owner role is "never used at runtime". ADR-0036 assumes the same split.
- **Failure scenario:** a stray `.using("migrator")`, a `connections["migrator"]` in a later module, a SQL injection that reaches that alias, or any code-execution bug in the web process gets the schema owner. The owner can run `ALTER TABLE ... NO FORCE ROW LEVEL SECURITY`, `DROP POLICY`, or simply read every tenant's rows. I demonstrated this live (see the probes above). It also puts the owner password in every runtime environment, its process memory and any crash dump.
- **Fix:**
  1. Define the `migrator` alias only for migrate and test jobs. For example, add it only when `PRESENCE_DB_MIGRATOR_PASSWORD` is set, or only in a separate `settings_migrate` module used by `make migrate` and the test runner.
  2. Never pass `PRESENCE_DB_MIGRATOR_PASSWORD` to the runtime deployment. Say this in `.env.example` and the deployment docs.
  3. Add a gate that rejects `using("migrator")`, `using('migrator')` and `connections["migrator"]` outside migrations and test helpers.
  4. Add a startup check that fails when a runtime process (not migrate, not test) has a `migrator` alias configured.

#### F2 — MINOR: a session-level SET leaks across pooled requests

- **Where:** `apps/core/presence_core/tenancy.py:42,52` are correct (`set_config(..., true)`), but nothing stops other code doing the wrong thing. `settings.py:30` sets `CONN_MAX_AGE = 60`, so connections are reused across requests.
- **Failure scenario:** one raw-SQL `SET presence.tenant_id = ...` or `set_config(..., false)` anywhere in the runtime persists on that connection. Later requests on it with no `tenant_context` see that tenant's rows, so the code fails open instead of closed. I showed live that 51 of tenant B's rows were visible this way.
- **Fix:** (a) on connection checkout or request start, run `RESET presence.tenant_id`, or assert `current_setting('presence.tenant_id', true)` is empty, for example through middleware or the `connection_created` and request-started signals; (b) add a gate that rejects `SET presence.` and `set_config(` with a non-`true` third argument outside `tenancy.py`; (c) when `tenant_context` is not nested, assert the outer value is empty.

#### F3 — MINOR: the unprotected-table check accepts any policy

- **Where:** `apps/core/presence_core/tenancy.py:84-95` (`unprotected_tenant_tables`), especially line 92 (`nspname = 'public' AND relkind IN ('r','p')`) and line 94 (`EXISTS (SELECT FROM pg_policy ...)`).
- **Failure scenario:**
  - A later table with `CREATE POLICY p ON t USING (true)` passes the check.
  - So does a protected table with an extra PERMISSIVE policy. Permissive policies are ORed, so the extra one widens what each tenant sees.
  - Tenant data in a materialized view (`m`), a view (`v`), a foreign table (`f`) or another schema is never checked. A materialized view ignores RLS completely.
- **Fix:**
  - Compare each table's policies in `pg_policies` (`qual`, `with_check`, `permissive`, `cmd`, `roles`) against the expected `tenant_isolation` expression, and flag any extra policy.
  - Flag any relkind `m`, `v` or `f`, in any non-system schema, that has a `tenant_id` column.
  - Also fail on any `prosecdef` function in application schemas.

#### F4 — MINOR: the primary key works as a cross-tenant existence oracle

- **Where:** the fixture models use a globally unique UUID primary key, so the PK constraint is checked against every tenant's rows. `docs/security/database-tenancy-rls.md:45` covers unique constraints but not the primary key.
- **Failure scenario:** a tenant who can choose IDs on insert (client-supplied UUIDs, imports, sync) can test whether an ID exists in another tenant from the duplicate-key error. This matters once IDs appear in URLs (R0-004 and later).
- **Fix:** generate IDs on the server only and never accept a client-chosen PK, or map unique violations to a generic error. Add a sentence to the doc next to line 45, or record it as an accepted risk.

#### F5 — MINOR: default privileges are set in an app migration

- **Where:** `apps/core/presence_core/migrations/0001_tenant_rls_fixtures.py:19-23`.
- **Failure scenarios:**
  1. Ordering: tables created before this migration runs (`django_migrations`, `django_content_type`) get no runtime grant. The report already lists this as a known gap.
  2. `migrate presence_core zero` revokes the default grants, so tables created later by other apps silently get none.
  3. The defaults grant full SELECT/INSERT/UPDATE/DELETE on every future table. That includes append-only tables such as the R0-006 audit log, which must not allow UPDATE or DELETE. Someone has to remember to revoke them each time.
- **Fix:** set the default privileges in role bootstrap (`infra/postgres/roles.sh`) or in a first migration that every app depends on. Or drop them and grant per table explicitly in the migration that creates each table. Either way, note the append-only exception in the "How to add a tenant table" section of the doc.

#### F6 — MINOR: a historical migration calls the live helper

- **Where:** `0001_tenant_rls_fixtures.py:52-53` call `protect_tenant_table()` from `tenancy.py:62`.
- **Failure scenario:** a later edit to `protect_tenant_table` (a new policy expression, a FOR clause, a rename) silently changes what migration 0001 does on fresh databases but not on existing ones. Dev, CI and production then drift apart, and `makemigrations --check` cannot detect it.
- **Fix:** freeze the SQL inside the migration, or treat the helper as versioned (`protect_tenant_table_v1`) and only ever add new versions.

#### F7 — MINOR: RLS denials are only partly observable

- **Where:** `tenancy.py:47`. Only a SQLSTATE 42501 raised inside `tenant_context` is logged as `rls_denied`.
- **Failure scenario:** denials outside a context are not logged, and nothing counts denials, although the spec's observability section says to "count and log" RLS failures. A read filtered by RLS returns no rows rather than an error, which is expected and cannot be logged.
- **Fix:** log denials wherever they happen (for example, a database error handler or middleware) and add a counter, or narrow the spec wording in the report.

#### F8 — NIT: PUBLIC grants that the runtime role does not need

- **Where:** role provisioning (`infra/postgres/roles.sh`).
- **Scenario:** `presence_app` inherits TEMP (it can create temporary tables and `pg_temp` functions) and CONNECT to the `postgres` database from PUBLIC. Neither breaks RLS, but they widen what an attacker who gets SQL access can do.
- **Fix:** `REVOKE TEMPORARY ON DATABASE presence FROM PUBLIC; REVOKE CONNECT ON DATABASE postgres FROM PUBLIC;` (or the equivalent per database) in provisioning, then grant only what is needed.

#### F9 — NIT: the migrator has CREATEDB in dev and CI

Already listed in the report's known limitations. The test runner needs it. Make sure production provisioning does not copy it.

### Not checked

- Production provisioning and secret delivery, which do not exist yet.
- Performance of the policy expression on large tables.
- Behaviour behind a transaction-mode pooler (PgBouncer). Transaction-scoped `set_config` is the right choice for that; it was not tested.

