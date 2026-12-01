# Implementation Report — R0-006 Audit and Observability

Written 2026-11-25; revised 2026-12-01 after the independent review. Spec: [R0-006](../../../specs/R0/R0-006-audit-observability.md). Decisions: [ADR-0038](../../../docs/adrs/ADR-0038-audit-and-trace-correlation.md).

- Starting commit: `219e776` (R0-003 branch head). Repair: merged `origin/feat/R0-003-postgres-rls` at `15237b2` (per-table grants, no runtime migrator alias), then fixed the review findings.
- Resulting commit: the head of branch `feat/R0-006-audit-observability`. It contains this report, so it cannot name its own hash.
- Execution profile: side session started by the operator's interactive session; owner away; no controller yet (R0-011).
- Harness: Claude Code, desktop app. Model: Claude Opus 5.5 (`claude-opus-5-5`). Reasoning: default for the session.
- Task/spec hash: sha256 `d4107100c8b57bf6d389f8ed659ae04784e873e6957c4d0374c8a12664d0bd17` of `specs/R0/R0-006-audit-observability.md`.
- Changed files: `apps/core/presence_core/{audit.py (new), observability.py, tenancy.py, tests.py, migrations/0002_audit.py (new)}`, `apps/web/{proxy.ts, test/smoke.test.js}`, `infra/postgres/roles.sh` (new NOLOGIN role `presence_audit_reader`), `docs/security/audit-ledger.md`, `docs/infrastructure/observability.md`, ADR-0038 (revised after review), `docs/DECISION_REGISTER.md`, `CHANGELOG.md`, generated exports.
- Migrations: `presence_core/0002_audit` creates schema `audit`, tables `tenant_event` (FORCE RLS) and `platform_event`, indexes, append-only triggers and per-column grants. Reverse drops the schema; tested by the existing `migrate presence_core zero` integration test and by hand (0002 → 0001 → 0002) on the dev database.
- Rollback: revert the branch and run the reverse migration while audit tables are empty. Once events exist, changes are forward-only (spec).

## Dependencies (review)
None added. Tracing is in-house W3C Trace Context; the OpenTelemetry SDK and Collector wait until a backend runs (ADR-0038).

## Tests
- `make check` passes: format, lint, mypy strict, `tsc`, Django unit tests (redaction and correlation included), contract schemas, web build and 3 web smoke tests. The smoke tests were run with `PRESENCE_SMOKE_PORT=3197`, because another session's `next start` held port 3199 (see Known limitations).
- `make test-integration` passes: 23 tests against PostgreSQL 18.7 on port 15443, including 9 audit tests.
- `make scan-secrets` and `tools/gate_selftest.sh` pass.
- Mutation checks (each made a test fail, then was reverted): granting UPDATE and DELETE to `presence_app`; granting TRUNCATE on `audit.platform_event` to `presence_app` (`test_privilege_matrix`); swallowing the exception in `append_audit` (`test_failed_audit_write_raises_and_rolls_back_the_operation`).
- Output: [test-output.txt](test-output.txt).

| Spec test | Where |
|---|---|
| Seeded bearer token, password, cookie and API-key patterns never stored | `RedactionTests`, `AuditTests` (checks the stored row and log output) |
| UPDATE and DELETE by the runtime role rejected | `test_runtime_role_cannot_change_or_delete_audit_rows` (both tables, UPDATE, DELETE and TRUNCATE, SQLSTATE 42501), `test_owner_role_cannot_change_or_delete_audit_rows_either`, `test_privilege_matrix` |
| Cross-tenant audit read denied | `AuditTests` |
| Trace propagation web → core → worker | Partly. The web smoke test checks that the edge starts its own trace; `CorrelationTests` checks that the core continues or replaces a `traceparent`. No test sends a request through the web proxy to the core, and the worker hop is not built (`apps/worker` has no code). |
| Audit-write failure rolls back the operation | `AuditTests` |

## Security checks
- `make scan-secrets`: gitleaks found no leaks. Seeded secrets in tests are built at run time from fragments, and the evidence files contain none of them ([redaction-sample.txt](redaction-sample.txt)).
- Runtime role: column INSERT and SELECT (tenant table, under RLS), column INSERT only (platform table); no UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER or MAINTAIN. Triggers refuse UPDATE, DELETE and TRUNCATE by the owner too.
- Tenant is never taken from correlation context into an audit row; RLS rejects a mismatched tenant.
- Incoming `X-Request-ID` and the core's `traceparent` are validated (full match); invalid ones are replaced, so they cannot forge log lines. The public web edge never continues an incoming trace.
- `append_audit` refuses to run outside a transaction; on failure it logs `audit_write_failed` without the event and re-raises.

## Acceptance criteria
| Criterion | Result |
|---|---|
| request/trace/tenant/profile/task/action IDs supported | yes, `correlate()`; tenant set by `tenant_context()` |
| redaction tests | yes |
| audit append path | yes, `append_audit(AuditEvent)` |
| representative login/profile/workflow events | names and fields fixed in the catalogue; wiring follows when R0-004 and R0-005 merge (spec dependency note) |
| dashboards/queries distinguish tenant without exposing others | baseline tenant-scoped SQL and log queries in `docs/infrastructure/observability.md`; Grafana not deployed |
| model/harness attribution fields reserved | yes, five reserved fields |
| runtime role cannot UPDATE or DELETE audit rows | yes, tested |
| an operation whose audit append fails does not commit | yes, tested |

## Reviewer
Independent review on PR #6: [independent-review.md](independent-review.md), verdict "changes requested" at `2d0b5d1`. Every finding is fixed:

| Finding | Fix | Test |
|---|---|---|
| M1 owner can erase the log | `audit.refuse_change()` triggers refuse UPDATE, DELETE and TRUNCATE by every role (42501); R0-003 removed the runtime migrator alias | `test_owner_role_cannot_change_or_delete_audit_rows_either` |
| M2 redaction misses secret shapes | quoted and `key: value` credentials, full `Authorization` values, Google OAuth tokens and codes, `code=` parameters, URL user-info, `signature`/`refresh` keys; non-text values redacted via their text | `test_common_secret_shapes_are_redacted`, `test_non_text_values_are_redacted_through_their_text_form` |
| M3 caller sets `id` and `occurred_at` | database defaults and per-column INSERT grants; no role may set `occurred_at`. A tenant event's `id` comes back with `RETURNING`. A platform event's `id` is a random UUID from `append_audit`, because `RETURNING` needs SELECT, which the runtime role must not have there; a caller cannot probe tenant IDs with it, since tenant events have their own table and key | `test_database_sets_id_and_time`, `test_privilege_matrix` |
| M4 surviving mutations | privilege matrix over every role, table and privilege; direct `append_audit` raise check; 42501 narrowing | `test_privilege_matrix`, `test_failed_audit_write_raises_and_rolls_back_the_operation`, `assert_refused` |
| L1 default privileges | `REVOKE ALL` before the grants. The suggested `ALTER DEFAULT PRIVILEGES` is not needed: R0-003 removed default privileges | `test_privilege_matrix` |
| L2 edge continues untrusted trace | web proxy always starts a new trace; logs a valid incoming one as `linked_trace_id` | web smoke test |
| L3 fields overwrite reserved keys | reserved keys win | `test_fields_cannot_overwrite_reserved_keys` |
| L4 evidence overstates | report and ADR-0038 corrected (trace row above, TRUNCATE now tested on both tables) | n/a (documentation) |
| L5 audit redaction hits discarded | `audit_redacted` warning with the count | `test_tenant_event_is_stored_redacted_and_correlated` |
| L6 platform reader wrong in ADR | NOLOGIN role `presence_audit_reader` with SELECT on `audit.platform_event`; ADR-0038 corrected | `test_privilege_matrix` |
| Nit traceparent `match` | `fullmatch` | `test_replaces_missing_or_invalid_trace` |

The fixes have not had a second review.

## Cost/tokens/cache
Not measured; the desktop session does not expose usage to the worker. No paid service used.

## Known limitations and follow-ups
- Wire login, logout, profile-switch and workflow events into R0-004 and R0-005.
- Worker trace hop when `apps/worker` gains code.
- OpenTelemetry SDK, Collector and telemetry-export-failure metric once a backend runs; Grafana dashboards.
- An operator login role that is a member of `presence_audit_reader` (with R0-004 sign-in).
- A test that sends a request through the web proxy to the core and checks the trace hop end to end.
- Any key containing `token` is redacted (over-redaction); rename such fields.
- The web smoke test defaults to port 3199. While another `next start` holds that port, plain `make check` fails; set `PRESENCE_SMOKE_PORT` to a free port.

## Docs updated
`docs/security/audit-ledger.md` (storage, fields, event catalogue, how to emit an event), `docs/infrastructure/observability.md` (backends, correlation, redaction, health signals, baseline queries), ADR-0038 (revised after review), `docs/DECISION_REGISTER.md`, `CHANGELOG.md`, generated exports.
