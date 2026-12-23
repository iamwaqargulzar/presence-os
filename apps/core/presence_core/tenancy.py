"""Tenant context and protected-table declarations (R0-003, docs/security/database-tenancy-rls.md).

Every query on a tenant table runs inside `tenant_context()`. The tenant is a transaction-scoped setting
(`set_config(..., true)`), so it ends with the transaction and a reused connection cannot carry it into the
next request (ADR-0033 section 5). With no tenant set, policies match no row and reject every write.
"""

import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

from django.db import DEFAULT_DB_ALIAS, DatabaseError, Error, connections, migrations, transaction

from presence_core.observability import correlate, correlation

TENANT_SETTING = "presence.tenant_id"
_CURRENT_TENANT = f"NULLIF(current_setting('{TENANT_SETTING}', true), '')::uuid"
# How PostgreSQL 18 prints the policy expression above (pg_get_expr); unprotected_tenant_tables() compares to it.
_POLICY_EXPR = "(tenant_id = (NULLIF(current_setting('presence.tenant_id'::text, true), ''::text))::uuid)"
_TABLE_NAME = re.compile(r"^([a-z_][a-z0-9_]{0,62}\.)?[a-z_][a-z0-9_]{0,62}$")  # optional schema
_INSUFFICIENT_PRIVILEGE = "42501"  # SQLSTATE for an RLS write rejection or a missing grant

logger = logging.getLogger("presence.rls")


class MigrateWithMigratorOnly:
    """Database router: schema changes run only as the migration role, never as the runtime role."""

    def allow_migrate(self, db: str, app_label: str, **hints: Any) -> bool:
        return db == "migrator"


@contextmanager
def tenant_context(tenant_id: UUID, using: str = DEFAULT_DB_ALIAS) -> Iterator[None]:
    """Run the block in a transaction (or savepoint) that sees only `tenant_id`'s rows.

    Nested use restores the outer tenant on exit; on error the rollback restores it.
    """
    nested = connections[using].in_atomic_block
    outer = correlation().get("tenant_id")  # read before correlate() below replaces it
    with transaction.atomic(using=using), correlate(tenant_id=tenant_id):
        with connections[using].cursor() as cursor:
            cursor.execute("SELECT coalesce(current_setting(%s, true), '')", [TENANT_SETTING])
            (previous,) = cursor.fetchone()
            if previous and not (nested and previous == outer):
                # Not set by an enclosing tenant_context: a session-level SET, which would leak to later requests.
                raise RuntimeError(f"{TENANT_SETTING} was set at session level outside tenant_context")
            cursor.execute("SELECT set_config(%s, %s, true)", [TENANT_SETTING, str(tenant_id)])
        try:
            yield
        except DatabaseError as error:
            sqlstate = getattr(error.__cause__, "sqlstate", None)
            if sqlstate == _INSUFFICIENT_PRIVILEGE:
                # Never log row contents; the request ID is added by the JSON formatter.
                logger.warning("rls_denied", extra={"fields": {"tenant_id": str(tenant_id), "sqlstate": sqlstate}})
            raise
        with connections[using].cursor() as cursor:
            cursor.execute("SELECT set_config(%s, %s, true)", [TENANT_SETTING, previous])


def reset_tenant_setting(**_: Any) -> None:
    """request_started handler: drop any session-level tenant left on a reused connection (review F2)."""
    for connection in connections.all(initialized_only=True):
        if connection.connection is not None:
            try:
                with connection.cursor() as cursor:
                    cursor.execute(f"RESET {TENANT_SETTING}")
            except Error:
                # Database outage: a closed connection holds no tenant, and the request still gets an error response.
                connection.close()


def current_tenant_id(using: str = DEFAULT_DB_ALIAS) -> UUID | None:
    with connections[using].cursor() as cursor:
        cursor.execute("SELECT nullif(current_setting(%s, true), '')", [TENANT_SETTING])
        (value,) = cursor.fetchone()
    return UUID(value) if value else None


def protect_tenant_table(table: str) -> migrations.RunSQL:
    """Migration operation: enable and FORCE row-level security on `table` with the tenant policy.

    Put it in the same migration that creates the table. FORCE makes the owner obey the policy too.
    Frozen (v1): applied migrations call it, so changing its SQL would make new and old databases differ.
    Never edit it; add protect_tenant_table_v2 instead. test_protect_tenant_table_is_frozen guards this.
    """
    if not _TABLE_NAME.match(table):
        raise ValueError(f"unexpected table name: {table!r}")
    return migrations.RunSQL(
        [
            f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY",
            f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY",
            f"CREATE POLICY tenant_isolation ON {table} "
            f"USING (tenant_id = {_CURRENT_TENANT}) WITH CHECK (tenant_id = {_CURRENT_TENANT})",
        ],
        reverse_sql=[
            f"DROP POLICY tenant_isolation ON {table}",
            f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY",
            f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY",
        ],
    )


def unprotected_tenant_tables(using: str = DEFAULT_DB_ALIAS) -> list[str]:
    """Database objects that could expose tenant rows across tenants. Empty means every tenant table is protected.

    Flags, in every application schema:
    - a table with a tenant_id column without enabled and forced RLS, or whose only policy is not exactly the
      permissive tenant_isolation policy for all commands and roles (an extra permissive policy widens access);
    - any view, materialized view or foreign table with a tenant_id column (they do not apply the table's RLS);
    - any SECURITY DEFINER function (it runs as its owner, who owns the tables).
    """
    with connections[using].cursor() as cursor:
        cursor.execute(
            """
            WITH app_ns AS (
                SELECT oid FROM pg_namespace
                WHERE nspname NOT IN ('pg_catalog', 'information_schema') AND nspname NOT LIKE 'pg\\_%%'
            )
            SELECT c.oid::regclass::text FROM pg_class c
            JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = 'tenant_id' AND NOT a.attisdropped
            WHERE c.relnamespace IN (SELECT oid FROM app_ns) AND (
                c.relkind IN ('v', 'm', 'f')
                OR c.relkind IN ('r', 'p') AND NOT (
                    c.relrowsecurity AND c.relforcerowsecurity
                    AND (SELECT count(*) FROM pg_policy p WHERE p.polrelid = c.oid) = 1
                    AND EXISTS (
                        SELECT FROM pg_policy p WHERE p.polrelid = c.oid AND p.polname = 'tenant_isolation'
                        AND p.polpermissive AND p.polcmd = '*' AND p.polroles = '{0}'
                        AND pg_get_expr(p.polqual, p.polrelid) = %s AND pg_get_expr(p.polwithcheck, p.polrelid) = %s
                    )
                )
            )
            UNION ALL
            SELECT p.oid::regprocedure::text FROM pg_proc p
            WHERE p.prosecdef AND p.pronamespace IN (SELECT oid FROM app_ns)
            ORDER BY 1
            """,
            [_POLICY_EXPR, _POLICY_EXPR],
        )
        return [name for (name,) in cursor.fetchall()]
