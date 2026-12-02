## Independent review — R0-006 audit and observability (head `2d0b5d1`)

**Verdict: changes requested.** The runtime-role grants are correct and hold up when tested live. Merge only after R0-003's migrator-credential fix lands, and after findings M1–M4 below are fixed. I found no blockers in the runtime path itself.

### How it was tested
- Ran `make services-up` with PostgreSQL 18.7 on port 15481, then `make test-integration`: **18/18 pass**.
- Migrated the dev database as `presence_migrator`, then probed it with psql as `presence_app` (NOINHERIT, NOBYPASSRLS, member of no other role).
- Ran redaction and `traceparent` probes against `observability.py`.
- Ran 8 mutations of the code. Each was a local edit, reverted afterwards; nothing was pushed.

### Live proof: append-only for the runtime role ✅
I ran these as `presence_app`:
- `UPDATE`, `DELETE` and `TRUNCATE` on both tables: `permission denied`.
- `SELECT` on `audit.platform_event`: denied.
- `CREATE TRIGGER` on `audit.tenant_event`: denied.
- `ALTER TABLE … DISABLE ROW LEVEL SECURITY`: `must be owner`.
- `CREATE TABLE` in `audit` or `public`: denied.
- `SET ROLE presence_migrator`: denied.
- `has_table_privilege` for REFERENCES, TRIGGER and MAINTAIN: all false.

Table ACLs are `presence_app=ar` on the tenant table and `presence_app=a` on the platform table. Both tables are owned by `presence_migrator`. The only default ACLs are `IN SCHEMA public`, so they do not reach `audit`.

Tenant isolation also holds. With no tenant context, a SELECT returns 0 rows. Inserting a row for another tenant fails `WITH CHECK`. SELECT, INSERT, UPDATE and DELETE are all covered by the single `FOR ALL` policy, and the table uses FORCE RLS.

---

### Medium

**M1. The owner role can still erase the audit log, so append-only depends on R0-003's open fix.**
Tested live as `presence_migrator`: `TRUNCATE audit.tenant_event` and `ALTER TABLE audit.tenant_event DISABLE ROW LEVEL SECURITY` both succeed. FORCE RLS does not stop TRUNCATE. The earlier R0-003 finding still applies: the migrator credentials are reachable from runtime. Until that is fixed, any runtime compromise can wipe the audit tables.

ADR-0038 rejects triggers because "the owner can bypass triggers anyway". That is only half true. A trigger does block the owner's UPDATE, DELETE and TRUNCATE. To get past it, the owner has to run deliberate DDL (`DROP TRIGGER`), and that is exactly what a data migration or ORM mistake would not do.

*Fix:*
- (a) Do not merge before R0-003's credential separation lands.
- (b) Add `BEFORE UPDATE OR DELETE` (row-level) and `BEFORE TRUNCATE` (statement-level) triggers that `RAISE EXCEPTION`, on both tables.
- (c) Preferred over (b): make the `audit` schema and tables owned by a dedicated `NOLOGIN` role (for example `presence_audit_owner`) that `presence_migrator` is not a member of. Create them from `roles.sh` or a superuser bootstrap step.
- Update ADR-0038 to match.

**M2. Redaction misses common secret shapes, including Google OAuth ones (sign-in is Google-only).**
Probe results. Each of these came back unchanged (`hits=0`):

| Input | Result |
|---|---|
| `{"password": "hunter2xyz"}` (JSON-quoted key) | leaked |
| `{"access_token":"abcdefgh…"}` (value shortened in this copy so the secret scanner passes) | leaked |
| `Authorization: Token abcdef…`, `authorization=abcdef…` (any scheme other than Bearer/Basic) | leaked |
| `code=4/0Aean…` (OAuth authorization code), `1//0gAbC…` (Google refresh token), `{"refresh": …}` | leaked |
| `postgres://presence:s3cretpw@localhost:5432/db` (DSN with a dotless host; dotted hosts are caught only by the email rule) | leaked |
| `X-Amz-Signature=…` (presigned URL, relevant to R0-008's S3 API) | leaked |
| `bytes` or `set` values inside a dict | passed through unredacted, then `json.dumps(default=str)` printed them verbatim |

*Fix:*
- Allow optional quotes around the key=value separator: `["']?\s*[=:]\s*["']?`.
- Add `authorization` to the key=value list.
- Add the Google shapes: `\b1//[0-9A-Za-z_-]{20,}`, `\bya29\.[0-9A-Za-z_-]+`, and `(?:^|[?&])code=[^&\s]+`.
- Add URL userinfo: `://[^/\s:@]+:[^/\s@]+@`.
- Add `signature|sig` and `refresh` to `_SENSITIVE_KEY`.
- In `redact()`, run anything that is not a str/Mapping/list/tuple/number/bool/None through `str()` first, then redact it.
- Add each shape to `SEEDED_SECRETS`.

**M3. The app chooses `id` and `occurred_at`, so audit time can be forged.**
Tested live: as `presence_app` I inserted a `tenant_event` with `occurred_at = '1999-01-01'` and `actor = 'user:victim'`, and it was accepted. The ledger is ordered by `occurred_at`, including in the baseline query in `observability.md`. A caller-chosen `id` also lets a caller probe whether another tenant's event ID exists, because the primary key is global and a duplicate raises `unique_violation`.

*Fix:*
- Set `id uuid DEFAULT gen_random_uuid()` and `occurred_at timestamptz DEFAULT statement_timestamp()`.
- Grant INSERT on the other columns only, e.g. `GRANT INSERT (tenant_id, action, …) ON audit.tenant_event`, so the runtime role cannot set those two columns.
- Get the ID back with `RETURNING id` in `append_audit`.

**M4. Two code mutations survive the tests.**
- *Granting `TRUNCATE` on `audit.platform_event` to `presence_app`:* all tests still pass. TRUNCATE is only tested on the tenant table, although the report says "both tables, plus TRUNCATE".
- *Swallowing the exception in `append_audit`* (`except: log; return event_id`): all tests still pass. `test_failed_audit_write_rolls_back_the_operation` passes only by accident. PostgreSQL marks the transaction as aborted, so `tenant_context`'s closing `set_config` raises `InternalError`. The test never checks that `append_audit` itself raises.

*Fix:*
- Add a privilege-matrix test. For each audit table and each of `UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER, MAINTAIN`, assert `has_table_privilege('presence_app', t, p)` is false, and assert SELECT is false on the platform table. This also catches a future default-privilege regression (see L1).
- Assert that `append_audit(...)` raises directly, e.g. `with self.assertRaises(DatabaseError): append_audit(...)` placed inside the `tenant_context`.
- Narrow `assertRaises(DatabaseError)` in the grant tests to SQLSTATE `42501`. As written, a typo in the SQL would also make them pass.

### Low

**L1. Default privileges are about to move.**
R0-003 is moving `ALTER DEFAULT PRIVILEGES` out of migration 0001. If the new form drops `IN SCHEMA public`, for example `ALTER DEFAULT PRIVILEGES FOR ROLE presence_migrator GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO presence_app`, then every new table in `audit` gets UPDATE and DELETE for the runtime role.
*Fix:* in 0002, run `REVOKE ALL ON audit.tenant_event, audit.platform_event FROM PUBLIC, presence_app` before the GRANTs. Also add `ALTER DEFAULT PRIVILEGES IN SCHEMA audit REVOKE ALL ON TABLES FROM presence_app`. The M4 privilege-matrix test then guards this.

**L2. The public edge continues an untrusted `traceparent`.**
`apps/web/proxy.ts` is the internet edge, and it adopts any well-formed incoming trace ID. An outside caller can therefore pin its requests to a chosen trace ID, including one seen in another tenant's response header. Once Tempo/Loki exist, that mixes its spans and logs into another tenant's trace view. This is the spec's own threat about the telemetry backend exposing cross-tenant data.
*Fix:* at the public edge, always start a new trace and keep the incoming ID only as an attribute or span link (the OTel recommendation for untrusted boundaries). Keep continuation for internal hops (web → core).

**L3. Log fields can overwrite reserved keys.**
`JsonFormatter` spreads `fields` after `msg`, `level` and `ts`. I tested it: `fields={"msg": "forged", "level": "CRITICAL", "redactions": 0}` produced a line with a forged level and message.
*Fix:* build `entry` as `{**fields, **reserved}`, or reject colliding keys.

**L4. The evidence overstates what the tests cover.**
- The report says "web → core: smoke test and `CorrelationTests`". But `apps/web` never calls the core, the smoke test checks only the web's own response header, and `CorrelationTests` calls the core directly. No test crosses the hop.
- The report also says "plus TRUNCATE" for both tables (see M4), and ADR-0038 §1 says "Tests prove each is rejected".

*Fix:* correct `evidence/R0/R0-006/report.md` and ADR-0038. Mark the web → core hop as not yet exercised until the web calls the core.

**L5. Redaction hits from audit rows are thrown away.**
`append_audit` discards the hit count (`row, _ = redact(row)`). The spec asks for redaction hits to be measured.
*Fix:* when `hits > 0`, log `audit_redacted` with the action and count.

**L6. ADR-0038 has the platform-event reader wrong.**
ADR-0038 §2 makes the *owner* role (the migrator) the reader of platform events. That conflicts with ADR-0033 ("readable only by the operator role"), and it gives the migrator a runtime job that R0-003 is trying to remove.
*Fix:* record it as a temporary deviation with an owner and date, or add the `presence_audit_reader` role now. It is one `CREATE ROLE` and one `GRANT SELECT`.

### Nits
- `_TRACEPARENT` ends in `$`, which also matches a trailing `\n`. It is harmless, because only the captured group is used, but `fullmatch` or `\Z` says what is meant.
- The incoming sampled flag is ignored; responses always send `-01`.
- Versions above `00` are rejected rather than parsed leniently as W3C asks for future versions. This is acceptable for now.
- A mutation that takes the tenant from correlation context survived, but it is equivalent: the platform path deletes `tenant_id`. Nothing to fix.

### What is good
- One append path, which refuses to run outside a transaction.
- The tenant is always named explicitly.
- No ORM model, so there are no `update()` or `delete()` paths.
- RLS uses FORCE.
- `unprotected_tenant_tables` now covers every schema.
- Incoming request IDs and trace IDs are validated against tight patterns.
- No new dependencies.
- The mutations that drop key redaction, the email pattern, audit redaction or the all-zero trace check are all caught.

