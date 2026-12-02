# Implementation Report — R0-008 Security Brokers

Written 2026-12-01. Spec: [R0-008](../../../specs/R0/R0-008-security-brokers.md). Decisions: [ADR-0033](../../../docs/adrs/ADR-0033-technical-defaults-for-r0-and-r1.md) (limits, OpenBao, ClamAV, Garage). No new ADR.

- Starting commit: `2d0b5d1` (feat(R0-006): add append-only audit log, redaction and trace correlation), the head of `feat/R0-006-audit-observability`.
- Resulting commit: the head of branch `feat/R0-008-security-brokers`. It contains this report, so it cannot name its own hash.
- Base update: `origin/feat/R0-006-audit-observability` at `d80f78e` was merged in as `3b222fa`; after the review, the branch again (now including `main`) as `40fae5e`. Both merges were clean. After the re-review, `origin/main` (with R0-006, R0-007 and R0-009) was merged; conflicts in `.env.example`, `settings.py`, `pyproject.toml`, `CHANGELOG.md` and the compiled export were resolved by keeping both sides, and `0005_merge_brokers_ai` joins the two migration branches (`0003_brokers` and R0-007's `0004_run_approval`). The reviewed code is unchanged.
- Review repair: the independent review of head `0936c30` (`evidence/R0/R0-008/independent-review.md`) requested changes; the fixes are in the commit after `40fae5e`. See Review findings.
- Execution profile: a side session started by the operator's coordinating session and run unattended overnight; no controller exists yet (R0-011).
- Harness: Claude Code, desktop app.
- Model: Claude Opus 5.5 (`claude-opus-5-5`).
- Reasoning: the session default.
- Task/spec hash: sha256 `951f8909305884c44cde8989790a879665323fb1a16e22b09cb5d2ba7b071421` of `specs/R0/R0-008-security-brokers.md`.
- Changed files: see `git diff --stat 2d0b5d1..feat/R0-008-security-brokers`.
  - New: `apps/core/presence_core/fetch_broker.py`, `files.py`, `secret_broker.py`, their tests `test_fetch_broker.py`, `test_files.py`, `test_secret_broker.py`, migration `0003_brokers.py`, `contracts/schemas/file-object.schema.json`, `contracts/schemas/secret-reference.schema.json`, `evidence/R0/R0-008/`.
  - Changed: `rls_testing.py` (`TenantIsolationTestCase` cleanup lifts the append-only triggers, inside one transaction, only for the `audit.*` tables a test lists), `models.py` (`FileState`, `FileObject`, `SecretReference`), `settings.py` (`PRESENCE_FETCH_DENY_NETWORKS`), `pyproject.toml` (test files keep every ruff security rule except S311 seeded randomness and S608 SQL from fixed table names), `.env.example`, the docs listed below.
  - `docs/security/audit-ledger.md` (from R0-006) was only reformatted: ruff's markdown code-block check failed on it.
- Migrations: `0003_brokers` creates `presence_core_fileobject` and `presence_core_secretreference`, each with forced RLS through `protect_tenant_table()` and an explicit `SELECT, INSERT, UPDATE, DELETE` grant to `presence_app` (grants are per table since the R0-003 fix; there are no default privileges), plus the guard triggers `fileobject_guard` and `secretreference_guard` (review M2). Reverse: see Tests.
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
- limits: 10 MB, 15 s for the whole fetch, 3 redirects plus a loop check, and a content-type allow-list. The deadline covers DNS (a thread pool, abandoned at the deadline), connect, the TLS handshake and the body: a watchdog shuts the socket, re-pointed at the TLS socket once it is wrapped, and each read gets only the time left. A run more than 0.5 s over is flagged `over_deadline` in the decision;
- an empty deny list outside `DEBUG` denies every fetch (`deny_list_unset`); `none` opts out;
- an `https` page may not redirect to `http` (`scheme_downgrade`);
- logs every decision and writes it to the audit ledger as `fetch.decision`.

**File quarantine pipeline**:
- states `uploaded → quarantined → type_validated → limits_checked → scanned → parsed → available | rejected`;
- each step is its own transaction, a guarded state update and an audit event;
- a database trigger allows only the documented edges, makes `available` and `rejected` final, and keeps the file's identity columns fixed;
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
- a reference whose path points outside its own namespace is denied;
- a database trigger allows a reference to change only from not revoked to revoked;
- OpenBao writes use check-and-set 0, so a path is written once.

## Tests
Gates, run locally on 2026-12-02 after merging `origin/main` (the review-repair run on 2026-12-01 also passed), on a database volume created from empty, with `PRESENCE_SMOKE_PORT=3471` and `PRESENCE_DB_PORT=15471`; all exit 0:

| Gate | Result |
|---|---|
| `make check` | passed: format, lint, mypy strict, 86 core unit tests, contracts, tools, worker and infra tests, web build and 3 web smoke tests |
| `make test-integration` | passed: 54 core and 9 worker tests, plus `makemigrations --check` |
| `make scan-secrets` | passed, no leaks found |
| `tools/gate_selftest.sh` | passed, every gate rejects its seeded violation |

What each claim rests on. "Tested" below means a test asserts it; nothing here was tested against real sites, a real OpenBao or a real ClamAV.

- Fetch negative suite (`evidence/R0/R0-008/fetch-negative-suite.txt`, for R0-010), 31 tests, deterministic. It uses a local `ThreadingHTTPServer`, a local TLS server whose certificate is made per run with `openssl`, and a fake resolver and connector; no real network. It covers:
  - loopback; each private range; link-local; metadata (AWS, GCP, Azure, Alibaba, ECS, IPv6);
  - IPv6 equivalents (mapped, NAT64, 6to4, Teredo, unique-local);
  - decimal, octal, hex, short and percent-encoded hosts; port 0 is not read as the default port;
  - disallowed schemes and confusing URLs; the configured deny list; a name with one private answer among public ones;
  - an unset deny list denies every fetch with `DEBUG` off (`deny_list_unset`);
  - a redirect to a private address; a redirect loop and redirect count; an https→http redirect (`scheme_downgrade`);
  - DNS rebinding directly and on a redirect: the second answer is private, and the test asserts the connection went to the pinned address and the name was resolved once per hop;
  - an oversized body: announced (denied before reading), unannounced, and a length header that lies;
  - time limit, each with a 1 s limit, measured: a plain-HTTP trickle, an HTTPS body trickle, a slow DNS answer. Each must end within the limit plus a margin and not be flagged `over_deadline`. With the M1 fix removed, the HTTPS trickle ran 9.9 s. A trickled TLS handshake is also tested, as a regression check only: CPython already bounds the handshake by the socket timeout, so it passed without the fix too. The 15 s default itself is not timed;
  - HTTPS: a successful fetch, and a certificate for the wrong name fails;
  - content type; the allow-list; an unresolvable name;
  - positive cases: a public endpoint, public IP literals, and a safe redirect;
  - injected instructions in a body stay labelled untrusted data, and `trust_label` cannot be set by the caller;
  - seeded fuzz of `check_url` and `address_class`.
- Files:
  - the whole pipeline from quarantined to available, with one audit row per step;
  - read before available is denied;
  - the runtime role cannot forge state: skipping to `available`, skipping a step, going back, rejecting without a reason, validating without a type, setting evidence without its step, changing the hash, size, name or tenant, inserting a row as `available`, or leaving `available`. With the triggers removed, every case but the tenant move (RLS) succeeded;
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
  - the runtime role cannot change a reference's version, path, backend, name or creator, cannot un-revoke it and cannot revoke it twice. With the trigger removed, every case succeeded;
  - a racing create (the path already written) fails and leaves no reference; the fake OpenBao refuses a second write without check-and-set;
  - a reference row whose path points into another tenant is denied; invalid names are rejected;
  - SELECT/INSERT/UPDATE/DELETE isolation on `presence_core_secretreference`;
  - a fake OpenBao server whose error responses echo the value.
- Fetch audit: a denied fetch is recorded in the tenant ledger with a tenant, and in the platform ledger without one.
- Reverse migration: on a volume created from empty, `migrate` to 0003 (2 tables, 2 guard triggers, 2 guard functions), back to 0002 (none of them), then forward to 0003 again (all back); every step OK. Run on 2026-12-01, before the merge of `main`; not repeated through `0005_merge_brokers_ai`.

## Acceptance criteria
| Criterion | Result |
|---|---|
| Rejects localhost/private/link-local/metadata and unsafe schemes | yes, negative suite |
| Redirect revalidation tests | yes, redirect to private and rebinding on redirect |
| Size/time limits | yes: 10 MB tested; the whole-fetch deadline tested at 1 s for plain HTTP, HTTPS and DNS (the 15 s default is configuration, not timed) |
| File state machine QUARANTINE → AVAILABLE | yes, audited per step, and enforced by a database trigger |
| Tenant-scoped object access | yes, RLS plus cross-tenant read tests |
| Secret references, not raw credentials, in business modules | yes, `SecretReference` holds no value; checked by dumping the table |
| No secrets passed to model prompts in tests | yes, a captured prompt is checked |
| DNS rebinding between resolution and connection blocked | yes, pinned address |
| A file cannot be read before AVAILABLE | yes |

## Security checks
- Untrusted content: fetched bodies and extracted text carry `EXTERNAL_UNTRUSTED`; nothing in the brokers reads content as instructions.
- Fail closed, as tested: a policy denial, an unresolvable or slow name, an unset deny list, a scanner outage and an unreachable OpenBao each deny or fail without returning content or a value. Not every possible error path has its own test.
- Production code never uses the `migrator` database alias or sets the tenant itself (checked against the rule in the R0-003 review fix).
- Independent security review: changes requested → fixed; re-review approved at `d8fab5c` (PR comment 7320700658).

## Review findings
The independent review of head `0936c30` is saved in `evidence/R0/R0-008/independent-review.md`.

| Finding | Status |
|---|---|
| M1 HTTPS watchdog shut the detached plain socket | fixed: the watchdog follows the TLS socket and each read gets the time left; HTTPS trickle test (9.9 s before, ~1 s after) |
| M2 runtime role could forge file state and un-revoke secrets | fixed with triggers `fileobject_guard` and `secretreference_guard`; tests run the forged writes as `presence_app` and fail without the triggers. Not column grants: they would make the shared isolation test's zero-row UPDATE/DELETE raise. Follow-up: a pipeline-worker role, since the runtime role can still walk valid edges in order |
| M3 empty home deny list by default | fixed: `deny_list_unset` outside `DEBUG`, `none` to opt out; tested |
| M4 evidence overclaimed | fixed: Tests now says what each claim rests on |
| L1 DNS outside the deadline | fixed: thread pool abandoned at the deadline; slow-DNS test. Limit: 8 hung lookups exhaust the pool (`shortcut:` in code) |
| L2 https→http redirect allowed | fixed: `scheme_downgrade`; tested |
| L3 secret create not atomic | fixed: OpenBao check-and-set 0; racing-create test |
| L4 `trust_label` overridable | fixed: not an init field; tested |
| L5 ruff ignored every S rule in tests | fixed: only S311 and S608 ignored; one S104 `noqa` with its reason |
| Nit: port `:0` read as default | fixed; tested |
| Nit: name unique even after revoke | follow-up: reuse needs versioned OpenBao writes, which check-and-set 0 now forbids |
| Nit: `create()` takes a plain `str` value | follow-up: accept `SecretValue` and add `sensitive_variables` when an endpoint calls it |
| Nit: `Content-Disposition` | already a recorded rule for the first file endpoint |
| R0-006 hint: test cleanup can lift the audit triggers as owner | for the R0-006 re-review: the real fix is ownership by a NOLOGIN role |
| DELETE still granted on both broker tables | follow-up: a retention role, with the isolation test adapted |

Re-review of `d8fab5c`: approved. Its non-blocking findings are follow-ups, not fixed here:

| Finding | Follow-up |
|---|---|
| L-a: no test fails when the watchdog is not re-pointed at the TLS socket (`current[0] = sock`); without it a header trickle ran 30 s | add an HTTPS header-trickle test that fails without the re-pointing |
| L-b: a revoked secret comes back through DELETE then INSERT | `REVOKE DELETE` on `presence_core_secretreference`, adapting the shared isolation test (same as the DELETE row above) |
| L-c: the runtime role can still walk the valid file edges to `available` | a separate pipeline-worker database role (already recorded under M2) |
| Nit: the rule that `scan_version` changes only on entering `scanned` or `rejected` has no test | add a forged-update case for it |

## Cost/tokens/cache
Not measured.

## Assumptions (also in `docs/ASSUMPTIONS_AND_OPEN_QUESTIONS.md`)
- `LocalObjectStore` stands in for Garage until the S3 adapter exists (marked `shortcut:` in code).
- OpenBao is not deployed. The client is tested against a fake server; policy and token setup belong to infrastructure work.
- ClamAV is not running here. Its CPU and memory cost on the Worker VM was **not measured**, which the spec's budget section asks for; measure it when the service is deployed.
- HTTPS is tested against a local TLS server with a per-run certificate, not against real sites.
- `PRESENCE_FETCH_DENY_NETWORKS` empty outside `DEBUG` denies every fetch; `none` is the explicit opt-out for a host with nothing to add.
- Fetch is GET only. The decision log is the audit ledger (`fetch.decision`), not a separate table.
- Parsers run in-process for plain text and zip only (marked `shortcut:`); risky formats wait for the ADR-0016 sandbox.
- No endpoint serves files yet; the first must send `Content-Disposition: attachment` and `X-Content-Type-Options: nosniff`.
- There is no rotate function; the rotation runbook covers it with create, switch callers, then revoke.
- Defaults: allowed content types are HTML, plain text, XML, JSON, PDF, RSS and Atom; archives are limited to 1000 entries, 100 MB expanded and 100 times their own size.

## Known limitations
- The first CI run on the PR failed: the new tables had no grant, and local tests had passed only because the old local volume still held the default privileges that R0-003 removed. Fixed by the explicit grant and checked on a fresh volume.
- The web smoke test leaves its `next start` server running after it ends (the `pnpm exec` child outlives the kill). This predates R0-008; a stale server on the smoke port makes the next run test old code. One was still on port 3471 during the repair run; the web code did not change in the repair, so that run's 3 smoke tests are not fresh evidence for it.
- The web smoke test's default port 3199 was taken by another worktree's server; the gates ran with `PRESENCE_SMOKE_PORT=3471`.

## Docs updated
`docs/security/fetch-broker.md`, `docs/security/file-ingestion.md`, `docs/security/secrets.md` (each with limits, ranges or states and a "how to" section), `docs/security/threat-model.md`, `docs/DECISION_REGISTER.md`, `docs/ASSUMPTIONS_AND_OPEN_QUESTIONS.md`, `CHANGELOG.md`, `.env.example`, compiled exports via `tools/build_docs.py`. `docs/handoff/STATUS.md` is left to the coordinating session.
