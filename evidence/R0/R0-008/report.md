# Implementation Report — R0-008 Security Brokers

Written 2026-12-01. Spec: [R0-008](../../../specs/R0/R0-008-security-brokers.md). Decisions: [ADR-0033](../../../docs/adrs/ADR-0033-technical-defaults-for-r0-and-r1.md) (limits, OpenBao, ClamAV, Garage). No new ADR.

- Starting commit: `2d0b5d1` (feat(R0-006): add append-only audit log, redaction and trace correlation), the head of `feat/R0-006-audit-observability`.
- Resulting commit: the head of branch `feat/R0-008-security-brokers`. It contains this report, so it cannot name its own hash.
- Base update: `origin/feat/R0-006-audit-observability` at `d80f78e` (its review fix, which includes the R0-003 review fix `15237b2`) was merged in as `3b222fa`; the merge was clean.
- Execution profile: a side session started by the operator's coordinating session and run unattended overnight; no controller exists yet (R0-011).
- Harness: Claude Code, desktop app.
- Model: Claude Opus 5.5 (`claude-opus-5-5`).
- Reasoning: the session default.
- Task/spec hash: sha256 `951f8909305884c44cde8989790a879665323fb1a16e22b09cb5d2ba7b071421` of `specs/R0/R0-008-security-brokers.md`.
- Changed files: see `git diff --stat 2d0b5d1..feat/R0-008-security-brokers`.
  - New: `apps/core/presence_core/fetch_broker.py`, `files.py`, `secret_broker.py`, their tests `test_fetch_broker.py`, `test_files.py`, `test_secret_broker.py`, migration `0003_brokers.py`, `contracts/schemas/file-object.schema.json`, `contracts/schemas/secret-reference.schema.json`, `evidence/R0/R0-008/`.
  - Changed: `rls_testing.py` (`TenantIsolationTestCase` cleanup lifts the append-only triggers, inside one transaction, only for the `audit.*` tables a test lists), `models.py` (`FileState`, `FileObject`, `SecretReference`), `settings.py` (`PRESENCE_FETCH_DENY_NETWORKS`), `pyproject.toml` (test files may use `assert`-style security rules), `.env.example`, the docs listed below.
  - `docs/security/audit-ledger.md` (from R0-006) was only reformatted: ruff's markdown code-block check failed on it.
- Migrations: `0003_brokers` creates `presence_core_fileobject` and `presence_core_secretreference`, each with forced RLS through `protect_tenant_table()` and an explicit `SELECT, INSERT, UPDATE, DELETE` grant to `presence_app` (grants are per table since the R0-003 fix; there are no default privileges). Reverse: see Tests.
- Rollback: revert the branch, and migrate back with `manage.py migrate presence_core 0002 --database migrator`. No deployed state.

## Dependencies (review)
None added. Everything uses the Python standard library: `ipaddress`, `socket`, `ssl`, `http.client`, `urllib.request`, `zipfile`, `hashlib`. ClamAV and OpenBao are separate services (ADR-0033) reached by their network protocols; no client libraries were added for them.

## What was built
**Fetch Broker** (`fetch(request, policy)`):
- checks every hop before it connects: scheme, userinfo, port, host form, internal names, the allow-list, and every resolved address;
- connects to the address it checked and never looks the name up again, so DNS rebinding cannot reach an internal host;
- the connector checks the connected peer too;
- unwraps IPv4-mapped, NAT64 and 6to4 addresses, and denies Teredo;
- denies non-canonical numeric hosts as `encoded_address`;
- limits: 10 MB, 15 s for the whole fetch (enforced by a watchdog that shuts the socket), 3 redirects plus a loop check, and a content-type allow-list;
- logs every decision and writes it to the audit ledger as `fetch.decision`.

**File quarantine pipeline**:
- states `uploaded → quarantined → type_validated → limits_checked → scanned → parsed → available | rejected`;
- each step is its own transaction, a guarded state update and an audit event;
- the type is detected from the content, and the extension and MIME type must agree with it;
- zip limits (entries, encryption, nesting, real expanded bytes);
- ClamAV INSTREAM client that fails closed;
- extracted text comes back as `UntrustedText` labelled `EXTERNAL_UNTRUSTED`;
- objects are named by generated IDs and written once.

**Secrets Broker**:
- `SecretReference` rows hold the backend, path and version only;
- OpenBao KV v2 client (proxies off, error bodies never shown);
- namespace `tenants/<tenant>/<property or _tenant>/<environment>/<name>` (E-022);
- `SecretValue` never shows its value in str, repr, format, pickle or JSON; only `reveal()` returns it;
- create, resolve (success, denied, failure) and revoke are audited with caller and purpose;
- a reference whose path was changed to point outside its own namespace is denied.

## Tests
Gates, run locally on 2026-12-01 after merging `d80f78e`, with the grant fix, on a database volume created from empty, with `PRESENCE_SMOKE_PORT=3471` and `PRESENCE_DB_PORT=15471`; all exit 0:

| Gate | Result |
|---|---|
| `make check` | passed: format, lint, mypy strict, 51 core unit tests, contracts, tools, web build and 3 web smoke tests |
| `make test-integration` | passed: 41 tests, plus `makemigrations --check` |
| `make scan-secrets` | passed, no leaks found |
| `tools/gate_selftest.sh` | passed, every gate rejects its seeded violation |


- Fetch negative suite (`evidence/R0/R0-008/fetch-negative-suite.txt`, for R0-010), 22 tests, deterministic: a local `ThreadingHTTPServer` plus a fake resolver and connector; no real network. It covers:
  - loopback; each private range; link-local; metadata (AWS, GCP, Azure, Alibaba, ECS, IPv6);
  - IPv6 equivalents (mapped, NAT64, 6to4, Teredo, unique-local);
  - decimal, octal, hex, short and percent-encoded hosts;
  - disallowed schemes and confusing URLs; the configured deny list; a name with one private answer among public ones;
  - a redirect to a private address; a redirect loop and redirect count;
  - DNS rebinding directly and on a redirect: the second answer is private, and the test asserts the connection went to the pinned address and the name was resolved once per hop;
  - an oversized body, both announced and unannounced; a slow response hitting the whole-fetch deadline;
  - content type; the allow-list; an unresolvable name;
  - positive cases: a public endpoint, public IP literals, and a safe redirect;
  - injected instructions in a body stay labelled untrusted data;
  - seeded fuzz of `check_url` and `address_class`.
- Files:
  - the whole pipeline from quarantined to available, with one audit row per step;
  - read before available is denied;
  - text extraction from a zip;
  - mismatches rejected: a zip named `.txt`, a wrong MIME type, HTML, and an executable;
  - archive limits, including declared sizes that lie;
  - oversized uploads rejected without being stored;
  - malware rejected; a scanner outage fails closed and the file can be retried;
  - a tampered object is rejected;
  - cross-tenant reads denied;
  - SELECT/INSERT/UPDATE/DELETE isolation on `presence_core_fileobject`;
  - a fake clamd server;
  - seeded fuzz over 3000 mutated inputs.
- Secrets:
  - the seeded secret never appears in logs, the trace context, audit rows, the business table, an exception message or a captured prompt;
  - cross-tenant resolve is denied and audited;
  - names in different tenants and properties do not collide;
  - revoked references and an unavailable store fail closed;
  - a tampered path is denied; invalid names are rejected;
  - SELECT/INSERT/UPDATE/DELETE isolation on `presence_core_secretreference`;
  - a fake OpenBao server whose error responses echo the value.
- Fetch audit: a denied fetch is recorded in the tenant ledger with a tenant, and in the platform ledger without one.
- Reverse migration: `migrate presence_core` to 0003, back to 0002 (both tables dropped), then forward to 0003 again, all OK on a local database created from empty; at 0002 neither table exists.

## Acceptance criteria
| Criterion | Result |
|---|---|
| Rejects localhost/private/link-local/metadata and unsafe schemes | yes, negative suite |
| Redirect revalidation tests | yes, redirect to private and rebinding on redirect |
| Size/time limits | yes, 10 MB and 15 s for the whole fetch, tested |
| File state machine QUARANTINE → AVAILABLE | yes, audited per step |
| Tenant-scoped object access | yes, RLS plus cross-tenant read tests |
| Secret references, not raw credentials, in business modules | yes, `SecretReference` holds no value; checked by dumping the table |
| No secrets passed to model prompts in tests | yes, a captured prompt is checked |
| DNS rebinding between resolution and connection blocked | yes, pinned address |
| A file cannot be read before AVAILABLE | yes |

## Security checks
- Untrusted content: fetched bodies and extracted text carry `EXTERNAL_UNTRUSTED`; nothing in the brokers reads content as instructions.
- Every broker fails closed: errors in policy evaluation, DNS, the scanner or OpenBao deny.
- Production code never uses the `migrator` database alias or sets the tenant itself (checked against the rule in the R0-003 review fix).
- Independent security review: **pending**. A security-critical task needs one before merge.

## Reviewer
No independent review yet (pending, see above).

## Cost/tokens/cache
Not measured.

## Assumptions (also in `docs/ASSUMPTIONS_AND_OPEN_QUESTIONS.md`)
- `LocalObjectStore` stands in for Garage until the S3 adapter exists (marked `shortcut:` in code).
- OpenBao is not deployed. The client is tested against a fake server; policy and token setup belong to infrastructure work.
- ClamAV is not running here. Its CPU and memory cost on the Worker VM was **not measured**, which the spec's budget section asks for; measure it when the service is deployed.
- HTTPS through the broker (certificate and host name checked against the original name) is built but not tested against a local TLS server.
- Fetch is GET only. The decision log is the audit ledger (`fetch.decision`), not a separate table.
- Parsers run in-process for plain text and zip only (marked `shortcut:`); risky formats wait for the ADR-0016 sandbox.
- No endpoint serves files yet; the first must send `Content-Disposition: attachment` and `X-Content-Type-Options: nosniff`.
- There is no rotate function; the rotation runbook covers it with create, switch callers, then revoke.
- Defaults: allowed content types are HTML, plain text, XML, JSON, PDF, RSS and Atom; archives are limited to 1000 entries, 100 MB expanded and 100 times their own size.

## Known limitations
- The first CI run on the PR failed: the new tables had no grant, and local tests had passed only because the old local volume still held the default privileges that R0-003 removed. Fixed by the explicit grant and checked on a fresh volume.
- The web smoke test leaves its `next start` server running after it ends (the `pnpm exec` child outlives the kill). This predates R0-008; a stale server on the smoke port makes the next run test old code.
- The web smoke test's default port 3199 was taken by another worktree's server; the gates ran with `PRESENCE_SMOKE_PORT=3471`.

## Docs updated
`docs/security/fetch-broker.md`, `docs/security/file-ingestion.md`, `docs/security/secrets.md` (each with limits, ranges or states and a "how to" section), `docs/security/threat-model.md`, `docs/DECISION_REGISTER.md`, `docs/ASSUMPTIONS_AND_OPEN_QUESTIONS.md`, `CHANGELOG.md`, `.env.example`, compiled exports via `tools/build_docs.py`. `docs/handoff/STATUS.md` is left to the coordinating session.
