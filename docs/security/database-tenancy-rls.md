# Database Tenancy and Row Level Security

## Baseline

Shared PostgreSQL with `tenant_id` and Row Level Security. Do not create a database or schema per tenant.

Built in R0-003; decisions in [ADR-0036](../adrs/ADR-0036-postgres-roles-and-tenant-context.md). Code: `apps/core/presence_core/tenancy.py`, `apps/core/presence_core/rls_testing.py`, `infra/postgres/roles.sh`.

## Roles

| Role | Used by | Attributes |
|---|---|---|
| bootstrap superuser (`POSTGRES_USER`) | `infra/postgres/roles.sh` only | creates the two roles below; Django never connects as it |
| `presence_migrator` | Django alias `migrator`, defined only when `PRESENCE_DB_MIGRATOR_PASSWORD` is set: `make migrate` and the test runner | owns the database and every table; NOSUPERUSER, NOBYPASSRLS, NOCREATEROLE. CREATEDB locally and in CI only, so Django can create test databases; never in production |
| `presence_app` | Django alias `default`: every request and job | owns nothing; NOSUPERUSER, NOBYPASSRLS, NOCREATEDB, NOCREATEROLE, NOINHERIT; not a member of `presence_migrator`; only the privileges each table's migration grants it (no TRUNCATE); no TEMP on the database; no CONNECT to the `postgres` database |

- **The runtime never holds the owner's credentials.** The `migrator` alias exists only when `PRESENCE_DB_MIGRATOR_PASSWORD` is set. The Makefile passes it only to `services-up`, `migrate` and `test-integration`. Never give it to a web, worker or other runtime deployment.
- `presence_core.apps.check_no_runtime_migrator` stops any process that has the alias, unless it is `manage.py migrate`, `makemigrations`, `showmigrations`, `sqlmigrate` or `test`.
- A test (`forbidden_db_access`) rejects `using("migrator")` and `connections["migrator"]` outside migrations and test helpers. It also rejects `SET presence.…` and `set_config(` outside `tenancy.py`.
- A database router (`MigrateWithMigratorOnly`) lets migrations run only on the `migrator` alias.
- No default privileges. The migration that creates a table grants `presence_app` exactly what it needs on that table. Tables created by Django itself (`django_migrations`, `django_content_type`) are not granted; a later task that needs them grants them in a migration.
- Read/reporting roles: placeholder only. A future reporting role gets its own policies and is never given BYPASSRLS.
- `roles.sh` is idempotent and runs on every `make services-up`, so a password change in `.env` is applied on the next run.

## Tenant context

- On every request start (`request_started`), each open connection runs `RESET presence.tenant_id`, so a stray session-level `SET` cannot outlive its request. `tenant_context` also refuses to start when it finds a session-level value outside a transaction.
- `tenant_context(tenant_id)` opens a transaction (a savepoint when nested) and runs `set_config('presence.tenant_id', <uuid>, true)`. The setting is transaction-scoped, so it ends with the transaction and a pooled or reused connection cannot carry it into the next request (ADR-0033 §5). Nested use restores the outer tenant.
- Every policy is `tenant_id = NULLIF(current_setting('presence.tenant_id', true), '')::uuid` in both USING and WITH CHECK. With no context the comparison is NULL: reads return no rows and every write is rejected (fails closed).
- Cost: two extra statements per transaction. This works with Django's persistent connections and with a transaction-mode pooler; a session-mode-only design is not needed.
- Profile is enforced in the service layer until R1 (ADR-0033).

## FORCE ROW LEVEL SECURITY

FORCE is on for every tenant table, by default and without per-table exceptions. The owner (`presence_migrator`) therefore obeys the policies too, so a data migration must also run inside `tenant_context(..., using="migrator")`. A table that needs an exception needs an ADR.

| Table | RLS | FORCE |
|---|---|---|
| `presence_core_rlsfixtureparent` (fixture, R0-003) | on | on |
| `presence_core_rlsfixturechild` (fixture, R0-003) | on | on |

## Foreign keys and integrity checks

PostgreSQL runs foreign-key checks without row security. A plain `child.parent_id → parent.id` key would accept a child pointing at another tenant's parent, and its error would reveal that the row exists. So:

- the parent gets `UNIQUE (tenant_id, id)`;
- the child gets the composite key `FOREIGN KEY (tenant_id, parent_id) REFERENCES parent (tenant_id, id)`, added with `RunSQL`; the Django field uses `db_constraint=False`.

Unique constraints have the same property: a unique violation can reveal another tenant's value. Include `tenant_id` in every unique constraint on a tenant table, unless global uniqueness is the point.

The primary key is globally unique, so a duplicate-key error tells a caller that an ID exists somewhere. Generate IDs on the server only; never accept a client-chosen primary key. If a later feature must accept client IDs (import, sync), map unique violations to one generic error. Until then this is an accepted risk (review F4).

## Cross-tenant lookups use pointers

A tenant table never gets a second policy. When code must find a person's rows across tenants (R0-004 sign-in and acting context), a non-tenant pointer store lists the tenant IDs to look in (`Person.tenant_ids`, `InvitedEmail`), and each row is then read inside `tenant_context()` for that tenant. A pointer holds no tenant data and grants nothing: a stale or wrong pointer finds no rows (ADR-0039).

## How to add a tenant table

1. Give the model a non-null `tenant_id = models.UUIDField()`.
2. In the migration that creates the table, add `protect_tenant_table("<table>")` from `presence_core.tenancy` right after `CreateModel`. It enables and forces RLS and creates the `tenant_isolation` policy, with a reverse. The helper is frozen because applied migrations call it; a new policy shape is a new `protect_tenant_table_v2`.
3. In the same migration, grant the runtime role only what it needs, for example `GRANT SELECT, INSERT, UPDATE, DELETE ON <table> TO presence_app`. **Append-only tables** (such as the audit log) grant `SELECT, INSERT` only, never `UPDATE` or `DELETE`, and a test asserts `has_table_privilege` is false for both.
4. Reference other tenant tables only through a composite `(tenant_id, …)` foreign key, as above.
5. Write a test class on `TenantIsolationTestCase` (`presence_core.rls_testing`): list the table in `tenant_tables`, call `assert_crud_isolated(Model, make_fields)` and add join tests for its relationships.
6. Run all queries inside `tenant_context()`.

`test_every_tenant_table_is_protected` (`unprotected_tenant_tables`) checks every application schema. It fails on any of these:

- a table with a `tenant_id` column that lacks enabled and forced RLS;
- a table whose policies are not exactly the one permissive `tenant_isolation` policy, with the expected expression, for all commands and roles;
- any view, materialized view or foreign table with a `tenant_id` column;
- any SECURITY DEFINER function.

A view that must exist needs `security_invoker` and an ADR.

## Observability

A rejected write raises SQLSTATE 42501. `tenant_context` logs it as `rls_denied` on logger `presence.rls` with `tenant_id` and `sqlstate` (the JSON formatter adds `request_id`), never the row contents. Reads are filtered, not rejected, so they produce no log.

## Caches (E-044)

Any cache shared between requests is keyed by tenant ID (and profile, from R1). A cache key without the tenant is a defect, the same as a missing policy.

## Tests

`apps/core/presence_core/tests.py` runs as `presence_app` against real PostgreSQL in CI. Cross-tenant tests cover SELECT, INSERT, UPDATE, DELETE, joins/relationships, missing context, connection reuse and nested contexts, the runtime role's attributes, and detection of an unprotected table. Later modules extend the suite to:

- vector retrieval
- object metadata
- browser profiles
- credentials references
- workflows/tasks
- caches
- notifications
- audit references
- exports.

Never rely on an application filter alone.
