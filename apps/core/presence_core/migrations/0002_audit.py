"""Append-only audit tables (R0-006, ADR-0038, docs/security/audit-ledger.md).

Raw SQL, not models: nothing reads these through the ORM. The runtime role may INSERT the caller-supplied columns
(and, for tenant events, SELECT under RLS) only. The database sets `occurred_at` (and the tenant event `id`), and
triggers refuse UPDATE, DELETE and TRUNCATE by anyone, the owner included, unless a deliberate DDL change drops them.
"""

from django.db import migrations

from presence_core.tenancy import protect_tenant_table

# Columns the caller supplies; names match presence_core.audit.AuditEvent.
_CALLER_COLUMNS = (
    "action, result, actor, authority_source, operator_context, target, policy_decision, connection_id, "
    "artifact_refs, rollback_ref, break_glass_reason, request_id, trace_id, workflow_id, task_id, action_id, "
    "model, harness, reasoning_profile, execution_profile_id, development_run_id, detail"
)
_COMMON = """
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    occurred_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    action text NOT NULL,
    result text NOT NULL CHECK (result IN ('success', 'denied', 'failure')),
    actor text NOT NULL,
    authority_source text, operator_context text, target text, policy_decision text, connection_id text,
    artifact_refs text[] NOT NULL DEFAULT '{}', rollback_ref text, break_glass_reason text,
    request_id text, trace_id text, workflow_id text, task_id text, action_id text,
    model text, harness text, reasoning_profile text, execution_profile_id text, development_run_id text,
    detail jsonb NOT NULL DEFAULT '{}'
"""
_TABLES = ("audit.tenant_event", "audit.platform_event")


def _append_only(table: str) -> list[str]:
    name = table.split(".")[1]
    return [
        f"CREATE TRIGGER {name}_no_change BEFORE UPDATE OR DELETE ON {table} "
        "FOR EACH ROW EXECUTE FUNCTION audit.refuse_change()",
        f"CREATE TRIGGER {name}_no_truncate BEFORE TRUNCATE ON {table} "
        "FOR EACH STATEMENT EXECUTE FUNCTION audit.refuse_change()",
    ]


class Migration(migrations.Migration):
    dependencies = [("presence_core", "0001_tenant_rls_fixtures")]

    operations = [
        migrations.RunSQL(
            [
                "CREATE SCHEMA audit",
                "REVOKE ALL ON SCHEMA audit FROM PUBLIC",
                f"CREATE TABLE audit.tenant_event (tenant_id uuid NOT NULL, profile_id text, {_COMMON})",
                "CREATE INDEX tenant_event_tenant_time ON audit.tenant_event (tenant_id, occurred_at)",
                f"CREATE TABLE audit.platform_event ({_COMMON})",
                "CREATE INDEX platform_event_time ON audit.platform_event (occurred_at)",
                "CREATE FUNCTION audit.refuse_change() RETURNS trigger LANGUAGE plpgsql AS "
                "$$ BEGIN RAISE EXCEPTION 'audit rows are append-only' USING ERRCODE = '42501'; END $$",
                *_append_only("audit.tenant_event"),
                *_append_only("audit.platform_event"),
                # Explicit per-table grants (ADR-0036); revoke first so no default privilege can widen them.
                f"REVOKE ALL ON {', '.join(_TABLES)} FROM PUBLIC, presence_app, presence_audit_reader",
                "GRANT USAGE ON SCHEMA audit TO presence_app, presence_audit_reader",
                f"GRANT INSERT (tenant_id, profile_id, {_CALLER_COLUMNS}) ON audit.tenant_event TO presence_app",
                "GRANT SELECT ON audit.tenant_event TO presence_app",
                # RETURNING needs SELECT, which the runtime role lacks here, so the app supplies a random ID.
                f"GRANT INSERT (id, {_CALLER_COLUMNS}) ON audit.platform_event TO presence_app",
                # Operator reads of platform events (ADR-0033); the role cannot log in, operators get membership.
                "GRANT SELECT ON audit.platform_event TO presence_audit_reader",
            ],
            reverse_sql=["DROP SCHEMA audit CASCADE"],
        ),
        protect_tenant_table("audit.tenant_event"),
    ]
