# ADR-0038 — Audit Schema, Redaction and Trace Correlation
Status: Accepted (2026-11-25). Made during R0-006 under the owner's delegation in ADR-0032 and ADR-0033. Revised 2026-12-01 after the independent review (`evidence/R0/R0-006/independent-review.md`).

## Context
R0-006 needs an append-only, tenant-scoped audit log, redaction of secrets and personal data in logs and audit payloads, and correlation IDs across the web and core apps. ADR-0033 picks the OpenTelemetry Collector, Prometheus, Loki, Tempo and Grafana, but none is deployed yet, and the worker has no code. ADR-0033 also says audit is readable only by the operator role, while the R0-006 spec lets the runtime role insert and select. By the authority order in `AGENTS.md`, the task contract wins; this ADR records how the two are reconciled.

## Decision
1. **Schema `audit`, two tables.** `audit.tenant_event` holds events about one tenant, with FORCE RLS like every tenant table (ADR-0036); `presence_app` may INSERT the caller columns and SELECT under RLS. `audit.platform_event` holds events with no tenant; `presence_app` may INSERT only. Grants are explicit per column after `REVOKE ALL`; neither table grants UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER or MAINTAIN. The database sets `occurred_at` (`statement_timestamp()`), which no role may supply; it also sets a tenant event's `id`. A platform event's `id` is a random UUID from `append_audit`, because `INSERT … RETURNING` needs SELECT, which the runtime role must not have there. Triggers (`audit.refuse_change()`, SQLSTATE 42501) refuse UPDATE, DELETE and TRUNCATE by every role, the owner included. A privilege-matrix test checks every role, table and privilege.
2. **Readers.** A tenant's own events are readable in its tenant context (spec). Platform events are readable only by the NOLOGIN role `presence_audit_reader` (SELECT on `audit.platform_event`), which an operator login role will be granted (ADR-0033).
3. **One append path.** `presence_core.audit.append_audit(AuditEvent)` writes in the caller's transaction and refuses to run outside one. A failed write logs `audit_write_failed` and raises, so the operation rolls back rather than proceeding unaudited. The tenant is always named explicitly, never taken from context.
4. **Redaction in one place.** `observability.redact()` runs on every JSON log line and every audit row: sensitive keys and credential, OAuth, URL-userinfo or email patterns become `[REDACTED]`; values that are not text are redacted through their text form. Log lines count hits in `redactions`, and an audit append that redacted something logs `audit_redacted` with the count. Reserved log keys (`ts`, `level`, correlation IDs) cannot be overwritten by caller fields.
5. **In-house W3C Trace Context.** The public web edge always starts a new trace and logs a valid incoming one only as `linked_trace_id`, so outsiders cannot choose trace IDs; it forwards its own `traceparent` to the core. The core continues a valid `traceparent` (it is reached only through the proxy) and otherwise starts one. Parsing uses a full match. No OpenTelemetry SDK or Collector until a backend runs, so no new dependency.
6. **Correlation context.** `observability.correlate()` holds request, trace, tenant, profile, workflow, task and action IDs for the current request or job; `tenant_context()` adds the tenant.

## Alternatives considered
- One audit table with nullable `tenant_id`: an RLS policy would need a special case for platform rows, and the runtime role could read them. Rejected.
- Grants alone, without triggers: the owner could still change rows. Rejected in review; triggers now refuse it, and only a deliberate DDL change (dropping a trigger) could bypass them.
- OpenTelemetry SDK now: two dependencies and exporter configuration with nowhere to export to. Deferred.
- Django ORM model for audit: the ORM invites `update()` and `delete()` calls that would only fail at run time. Raw insert instead.

## Consequences
- Login, profile and workflow events are named in the catalogue (`docs/security/audit-ledger.md`) but wired by R0-004 and R0-005.
- Any key containing `token` is redacted, including harmless ones such as `tokens_used`; such fields must be renamed.
- Spans are not exported; a trace ID joins logs only.

## Security impact
Audit rows cannot be changed or removed by any role without a DDL change. Tenant audit isolation is enforced by the database, not by application filters. Platform events, which may concern unknown users, are not readable by the runtime role. Redaction is a safety net; callers must still not log secrets.

## Cost
None. No new service or dependency.

## Migration/rollback
Migration `presence_core/0002_audit` creates the schema; its reverse drops it with all audit rows. Rolling back in production would lose audit history, so it is for development only.

## Supersedes
None. Refines ADR-0033 on audit readers.

## Superseded by
None.
