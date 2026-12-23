# Changelog

## 2026-12-23 — R0-011/R0-012 third review round on PR #14

- Recovery checks and renews its lease right before a teardown and stops only the launch attempt it claimed, so a controller that was paused cannot stop a replacement.
- A run is refused with `task_teardown_pending` while another run of the same task may still have a worker. Launches stored by `93bfa67` without a mark of how they ended count as outstanding, with unknown spending if no usage was stored.
- Each verification runs in a worktree of its own (`verify-<uuid>`), and the lease is checked before the worktree is made, before the gates and before the candidate commit. `run-sandbox gate` accepts that directory: **reinstall the launcher together with the controller.**
- Usage records without a credential class take the run's, if the harness is still the same. A repeated Prime `child_end` no longer raises the number of children alive at once.
- Limits: `wall_seconds` is 1 second to 365 days, counts are at most 10^8, and a sandbox profile must write out every limit.
- `observability`: `pwd` is a secret name; an unquoted value is redacted up to the next `name=`, quote, closing bracket or line end; escaped quotes inside escaped JSON stay in the value; an object whose `str()` fails cannot make `logging` print raw arguments.

## 2026-12-23 — R0-011/R0-012 second review round on PR #14

- Ownership: a spawn, a finished worker and a gate result are recorded only while the controller holds the live lease and the row names its launch attempt. Containers are named and labelled by attempt (`run-sandbox … --attempt`), so a controller that lost its lease stops only its own. A dead controller's verification is taken over on the same host.
- An unconfirmed worker on another host keeps `teardown_pending`, still counts towards the two-worker cap, and blocks a relaunch until its own host confirms the teardown.
- Harness and credential class are checked as a pair everywhere, `run-sandbox` included: Prime Agent runs on `API` profiles only (`harness_credential_mismatch`). Claude Code's `apiKeySource` is matched against an exact list. `--credential-class` may be given once.
- Accounting: a crash before the first usage checkpoint makes the run's spending unknown instead of zero (`limit:usage_unknown`); a metric that one model call left out is grade X; `limit:children` counts children alive at once; limits are validated strictly (`invalid_limits`).
- Control directories (`.claude`, `.prime`, `.codex`) are protected as entries, so a link in their place is caught. Git failures end the run with `git_inspection_failed`. Gate policy failures are `unknown_gate_policy` or `gate_policy_revision_mismatch` (was `gate_policy_revision_changed`).
- Sessions stored before this branch are kept once, audited, with unexpected files quarantined.
- `observability`: redaction covers more secret names, `(key, value)` pairs and messages that fail to format, without backtracking.

## 2026-12-23 — R0-011 launch ownership, credential routing, budgets and resume checks on PR #14

- Closed audit findings B02, M02, M05 and M06. A launch is claimed under the run's lease before a process exists; lease loss stops only the controller's own launch attempt; two root workers at most run at once.
- Credential classes are parsed, never defaulted: `run-sandbox worker` and `verify` now require `--credential-class`. `PRESENCE_DEVCTL` has a `sandbox_launcher` entry and `harness_commands` names only the harness. Model, reasoning, session and tool values are validated before they reach an argument list.
- Cumulative run budgets (cost, tokens, model calls, tool calls, wall time, retries) are inclusive (`>=`), count startup time and survive a controller crash; a resume gets the remaining budget. Structural child caps (`children`, `child_depth`) remain exclusive (`>`) so ADR-0033's default of 2 direct children at depth 1 works.
- Protected files are checked on disk, ignored ones included, and `claude-state` keeps only session data and is cleared when a run is rerouted to another harness or credential class.

## 2026-12-23 — R0-011 process control on PR #14

- Fixed worker teardown and cancellation retries, final event delivery, usage grades and redaction. Added subprocess and timing regressions.

## 2026-12-22 — R0-012 autonomous development sandbox and supply-chain controls

- Versioned sandbox profile (`infra/devsandbox/profiles/dev-worker.v1.json`), gate policies (`r0-default.v1.json`, `r0-default.v2.json`), and contract schemas (`sandbox-profile`, `gate-policy`, `run-provenance`); `development-run.schema.json` references provenance and pinned profile/policy revisions.
- `presence_core.devctl`: mandatory pre-launch sandbox verification (`verify_sandbox`, `devctl/sandbox.py` credential sweep and session artifact scrubbing), tool-call and USD cost limits re-checked at `VERIFYING`, pinned gate-policy revisions, `foreign_licence_notice` deterministic review check, per-run `provenance.json` + `devctl.provenance_written` audit event, `cleanup_orphans` / `manage.py devctl cleanup`, sandboxed container handshake paths (`/workspace`, `/session`), and strict separation between `--credential-class subscription` and `--credential-class api`.
- Supply-chain gate `tools/supply_chain_check.py` (`make supply-chain`, CI `supply-chain` stage, `gate_selftest.sh` GPL seed, protected `infra/devsandbox/license-reviews.json`): checks `uv.lock` and `pnpm-lock.yaml` registries/hashes, ADR-0033 license policy, npm install scripts, and `@sha256:` container image pinning.
- Host sandbox stack under `infra/devsandbox/` with offline tests in `infra/tests/test_devsandbox.py`: root launcher `run-sandbox` (`worker`, `gate`, `verify`, `stop`, `list`, `--dry-run`, static IP/lease allocation, symlink-safe `fwalk`/`O_NOFOLLOW`/`fchmod` permission repair), in-container `verify-inside.py`, in-house dual-listener `proxy.py` (`10.88.0.1:3128` + `10.88.1.1:3128` CONNECT allow-list and `10.88.1.1:3129` API-key reverse proxy on separate bridge `br-presence-api` for Anthropic, DeepSeek, and Google/Gemini), `sandbox.nft`, `presence-devsandbox-proxy.service`, digest-pinned `Dockerfile`, operator-only `install.sh` (Docker `>= 25.0.5` + `tmpfiles.d`) and `revoke-login.sh`.
- Proposed ADRs `ADR-0041` to `ADR-0044`, runbook `docs/runbooks/dev-sandbox.md`, and PR #10 finding N2 documented in `docs/operations/development-controller.md`.

## 2026-12-22 — Security patch: Django 6.1.4

- Upgraded `django` from `6.1.3` to `6.1.4` in `pyproject.toml` and `uv.lock` to resolve 7 published security advisories (`CVE-2026-115868`, `CVE-2026-119642`, `CVE-2026-124827`, `CVE-2026-125673`, `CVE-2026-127929`, `CVE-2026-132092`, `CVE-2026-132809`) flagged by `make audit`.

## 2026-12-02 — R0-011 development controller

- `presence_core.devctl`: in-repo deterministic development controller (ADR-0040; OpenHands not deployed). State machine with compare-and-set transitions, one lease per task with expiry and recovery, worktree per run, spec and start-commit pinning, dependency readiness, `Limits` enforcement, cancellation that kills the whole process tree.
- Worker adapters for Claude Code (`claude` stream-json, primary) and Prime Agent (`prime-agent --mode rpc`) with a fail-closed startup handshake, normalised events, graded usage records and `stop_tree`; a fake harness for tests.
- Independent verification: protected paths and the task spec cannot be changed by the run; gates re-run in a fresh worktree with a scrubbed environment; the worker's success claim is ignored.
- `OPERATOR_SUBSCRIPTION` runs wait for a live operator `RunApproval`, checked again before launch. Approvals are bound to run and profile and written only by the owner at a terminal with the owner's database role; the runtime role stays read-only on `RunApproval`. Migration 0005 adds the run tables, column-limited UPDATE grants and a state-machine trigger.
- Claude Code workers start with no user/project settings, hooks or project MCP servers; harness and gate configuration files are protected and a resume is refused if the workspace touched them; gates get a fresh `HOME`. ADR-0040 is Proposed.
- Command `manage.py devctl`; endpoints under `/api/dev/runs` answer 403 until R0-004. Audit events `devctl.*`. `development-run.schema.json` now describes the run report. Runbook `docs/operations/development-controller.md`.
## 2026-12-01 — R0-004 identity, profile and tenant kernel

- `presence_core.identity`: Person, Tenant, Profile, Membership, Invitation, with RLS on every tenant table and composite profile keys; tenant lifecycle states, R0 reaches PROVISIONING → ACTIVE.
- Google sign-in by invitation only through django-allauth 65.22.1 (dependency review in ADR-0039); no password anywhere, enforced by code and a database check; rate-limited callback; session list at `/accounts/sessions/`.
- Acting context resolved on every request; JSON endpoints under `/api/` for person, profiles, context, switch, tenants, invitations and membership removal. Audit events through a narrow interface until R0-006.
- `bootstrap_operator` command; new `.env` values `PRESENCE_GOOGLE_CLIENT_ID`, `PRESENCE_GOOGLE_CLIENT_SECRET`. Added `docs/operations/identity-recovery.md`. ADR-0039.
- Review fixes: account linking refused and unused allauth routes removed; invitations expire (7 days, 1 for operator; migration 0003); the last owner cannot be removed; provider error text kept out of audit; sign-up rolled back if the invitation is gone.

## 2026-12-01 — R0-008 security brokers

- Fetch Broker `presence_core.fetch_broker.fetch()`: scheme, port, host-form, internal-name and address checks on every hop; connects to the checked address (DNS-rebinding safe); IPv4-in-IPv6 unwrapping; 10 MB, 15 s, 3 redirects; decisions written to the audit ledger. New setting `PRESENCE_FETCH_DENY_NETWORKS`.
- File quarantine pipeline `presence_core.files` with table `presence_core_fileobject` (forced RLS), ClamAV INSTREAM client, archive limits and untrusted extracted text. Contract `contracts/schemas/file-object.schema.json`.
- Secrets Broker `presence_core.secret_broker` with table `presence_core_secretreference` (forced RLS), OpenBao KV v2 client and a `SecretValue` that never prints. Contract `contracts/schemas/secret-reference.schema.json`.
- Migration `0003_brokers`. No new dependencies.
- Review fixes: the 15 s limit now covers DNS and HTTPS (the watchdog shuts the TLS socket); empty `PRESENCE_FETCH_DENY_NETWORKS` denies every fetch outside `DEBUG` (`none` opts out); https→http redirects denied; database triggers restrict file-state edges and make secret references revoke-only; OpenBao writes use check-and-set; `trust_label` cannot be overridden; tests keep every ruff security rule except S311 and S608.

## 2026-12-01 — R0-007 AI gateway, registries and PresenceBench skeleton

- `presence_core.ai`: provider-neutral gateway with fail-closed routing, credential-class gate, capability check, provider-policy filter and local-inference pause; deterministic fake adapter; `HarnessAdapter` and `DevelopmentController` interfaces.
- Platform registry tables (models, harnesses, controllers, execution profiles, task-class routes, evaluation runs), read-only to the runtime role (which may append evaluation runs); `registry_seed.json` is applied after every `migrate`, so a route or status change is a data-file edit; command `presencebench`; audit events `ai.registry_apply`, `ai.profile_status`.
- Import-boundary gate active (ruff TID251). `execution-profile.schema.json` gains `credential_ref`, `adapter`, `revision`.
- PresenceBench seed task `seed-001-slugify` with a pinned, nonce-checked verifier.
- Review fixes: subscription profiles need a recorded `RunApproval` (owner-written, runtime read-only; migration 0004) instead of a claimable string; a tenant run without a provider policy fails closed; callers cannot widen statuses past the evaluable set; the seed may not set revisions, start a profile routable or swap a profile's model or harness.

## 2026-12-01 — R0-009 review repair

- Edge: cloudflared runs as its image user (65532) with metrics on 127.0.0.1; the tunnel itself requires a Cloudflare Access token for the console.
- Runbook: firewall staged off with a dead-man switch, PostgreSQL 18 set-up on the Data VM, an isolated restore drill, snapshots before changes and a guarded rollback, retention moved to the backup server, pinned Debian image.
- `verify.sh` gains an `edge` role and name-resolution checks; `pg-backup.sh` fails on an empty database list and logs failures; host A drops new LAN-to-bridge connections. Review saved in `evidence/R0/R0-009/independent-review.md`.

## 2026-11-25 — R0-009 infrastructure baseline

- `infra/proxmox`: Proxmox firewall files (default drop, explicit allow list, Worker isolated from everything private), host-only bridges with NAT, `presence.internal` names, VM and backup-job script, inference-host nftables, nightly `pg_dump`, acceptance check script.
- `infra/compose` and `infra/cloudflare`: Edge VM cloudflared 2026.11.2 and Caddy 2.11.9 pinned by digest, no published ports.
- `infra/tests` offline checks, run by `make test`. Runbook `docs/runbooks/infrastructure-baseline.md` for the steps on the real hardware; backup strategy, internal RPO/RTO and drill cadence documented.
## 2026-11-25 — R0-005 Temporal foundation

- Temporal worker package `apps/worker/presence_worker`: typed contracts, reference workflow (checkpointed draft, human wait with timeout, revalidated idempotent effect), client with 64 KiB payload limit and workflow ID convention; `make dev-worker`.
- `temporalio` 1.36.1 added (MIT, review in ADR-0037). Temporal development server 1.10.1 in `compose.yaml`, bound to 127.0.0.1.
- Unit and replay tests run in `make test`; integration tests (timeout, cancel, retry, duplicate start, oversized payload, worker kill and restart) run in `make test-integration`.
- Workflow conventions, versioning and worker deployment policy, outbox design: `docs/architecture/workflows-and-temporal.md`; new guide `docs/architecture/how-to-write-a-workflow.md`. ADR-0037.
- Review repair (2026-12-01): tenant-scoped activities are synchronous on a worker thread pool; `TenantContext.tenant_id` is a UUID; artifact blobs are keyed by tenant; the workflow checks its ID against the input tenant; `revalidate()` refuses unknown actions; atomic checkpoint marker and bounded retries; four replay histories cover the human wait. ADR renumbered from 0036 to 0037.

## 2026-11-25 — R0-006 audit and observability

- Append-only audit schema (`audit.tenant_event` under RLS, `audit.platform_event` insert-only) and typed append interface `presence_core.audit.append_audit(AuditEvent)`. ADR-0038.
- Redaction of secrets and personal data in every log line and audit row, with a `redactions` count; correlation IDs via `observability.correlate()`; W3C `traceparent` continued from the web proxy to the core.
- Event catalogue and emit guide in `docs/security/audit-ledger.md`; `PRESENCE_SMOKE_PORT` overrides the web smoke-test port.
- Review fixes: triggers make audit rows append-only for every role, the owner included; the database sets `occurred_at`; per-column grants after `REVOKE ALL`; NOLOGIN role `presence_audit_reader` for platform events; wider redaction and an `audit_redacted` warning; reserved log keys protected; the public web edge starts its own trace (`linked_trace_id`).

## 2026-11-25 — R0-003 PostgreSQL tenancy and RLS

- Roles `presence_migrator` and `presence_app` (`infra/postgres/roles.sh`, run by `make services-up`); new `.env` values `PRESENCE_DB_MIGRATOR_PASSWORD`, `PRESENCE_DB_APP_PASSWORD`.
- `presence_core.tenancy`: `tenant_context()`, `protect_tenant_table()`, unprotected-table check, `rls_denied` log. `presence_core.rls_testing`: reusable isolation test case.
- Fixture tables with forced RLS and a composite foreign key; isolation tests run as the runtime role. ADR-0036.
- Review fixes: the migrator alias exists only for migrate and test jobs (`make migrate`; startup check and source scan); tenant setting reset at request start; stricter unprotected-object check; per-table grants instead of default privileges; no TEMP for PUBLIC.

## 2026-11-25 — R0-002 CI and environments

- GitHub Actions workflow `.github/workflows/ci.yml` runs `tools/ci_run.py`: static, unit, integration, security, protected-paths and gate-selftest stages; result contract `contracts/schemas/ci-result.schema.json`; reports kept 30 days.
- PostgreSQL 18.7 from `compose.yaml` for local and CI integration tests; psycopg 3.3.9 added (LGPL-3.0, review note in ADR-0035); `django.contrib.contenttypes` so migrations run from empty.
- New gate targets: `test-integration`, `services-up`, `services-down`. Gate self-test now also covers a broken migration and a known-vulnerable dependency.
- Protected paths listed in `.github/protected-paths`; changes need the owner's label.
- Added `docs/delivery/worktree-workflow.md` (linked from `AGENTS.md`), concrete environment conventions, CI stage mapping and the flaky-test rule. ADR-0035.

## 2026-11-25 — R0-001 repository and toolchain

- Pinned toolchain: Python 3.15.2 (uv 0.13.10), Node 26.13.1 LTS (pnpm 12.23.0), Django 6.1.3, Next.js 16.4.6, React 19.3.1, TypeScript 7.0.2. Lockfiles committed.
- `apps/core`: Django skeleton with `/healthz`, request-ID middleware and JSON logs. `apps/web`: Next.js placeholder page with a request-ID proxy.
- Root `Makefile` holds the gate command contract; `tools/gate_selftest.sh` proves each gate fails on a seeded violation.
- Pre-commit secret scan (gitleaks, digest-pinned image), `.env.example`, contract schema test.
- ADR-0034: tooling choices; Node pinned without Corepack; pnpm release cooldown kept.
- Added `docs/runbooks/developer-bootstrap.md`; gate targets listed in `docs/delivery/gates.md`.
- `tools/build_docs.py` reformatted by ruff (no behaviour change).

## 2026-11-25 — repository baseline

- Git initialised on `main`; the specification package is the baseline. `TREE.txt` and `MANIFEST.sha256` retired; Git history is the integrity record.
- Ponytail plugin (5.3.3) installed by the owner; `CLAUDE.md` says project rules win over its minimal-change style.
- Added: `CLAUDE.md`, `CONTRIBUTING.md`, `SECURITY.md`, `.gitattributes`, `.github/CODEOWNERS`, `.github/pull_request_template.md`, `docs/DOCUMENTATION_STANDARDS.md`, `evidence/README.md`.
- Added the session handoff system: `docs/handoff/README.md` (protocol), `docs/handoff/STATUS.md` (living status), `docs/handoff/log/` (session handoffs), `templates/SESSION_HANDOFF_TEMPLATE.md`.
- Moved: `OPENHANDS_START_HERE.md` → `docs/ai/openhands-controller-start.md`; `PRIME_WORKER_TASK_TEMPLATE.md` → `templates/`; `BOOTSTRAP_CHECKLIST.md` → `docs/archive/BOOTSTRAP_CHECKLIST_v2.md` (replaced by `STATUS.md`).
- Fixed stale text saying the primary development worker was undecided (ADR-0033 decided it).

## 2026-11-15 — R2 and R3 task contracts

- R2 (Presence Intelligence): 17 task contracts written, `specs/R2/R2-001` to `R2-017`, with the task list and dependency order in `specs/R2/README.md`.
- R3 (Business Presence): 14 task contracts written, `specs/R3/R3-001` to `R3-014`, with the task list and dependency order in `specs/R3/README.md`.
- All are revision 1, written to the full template before R1 is built. Each must be rechecked against the R1 (and for R3 also the R2) implementation reports before its task starts. This is earlier than `specs/R1/R1-010-kernel-exit.md` and the old R2 README intended ("only after R1 reality is known"); the recheck rule is the answer to that.
- Every R2- and R3-tagged edge case in the register is assigned to a contract. The exit contracts (R2-017, R3-014) list them.
- No owner decision was invented. Undecided points are marked "Decision required" with a proposed default, and collected in `docs/ASSUMPTIONS_AND_OPEN_QUESTIONS.md` (R2/R3 section).
- Where sources differed, the newer or higher source was followed: image generation goes through the AI Capability Gateway, cloud by default (release plan, ADR-0030), not "local image generation"; R3 is built in-house (ADR-0030, ADR-0031), not as an integration of third-party applications as the 2026-11-10 research note suggested; push notifications are in R2 (owner decision), although `docs/architecture/notifications-and-attention.md` still says "push later".
- Gap found: tenant export and offboarding (E-058, E-059, E-082, E-086, tagged "R1+") has no contract in R0 to R3. Recorded as an open decision in R3-014.
- `00_START_HERE.md`, `README.md`, `PROJECT_MANIFEST.yaml`, `specs/README.md` updated to list the new contracts.

## 2026-11-15

- Owner decision: scheduled tasks prepare and wait by default; unattended only per task for low-risk work.
- Owner decision: mobile surface is the installable web console with push notifications.
- Owner decision: social connector order is Meta (Facebook and Instagram), then LinkedIn.
- Owner decision: low-cost model is DeepSeek V4.1 Flash for now, replaceable by configuration; default data limits for new clients recorded.
- Owner decision: budgets in US dollars with rupees shown for reading; starting caps recorded.
- Owner decision: clients cannot revoke or pause the operator's access; the operator ends service from the console.
- Owner decision: the operator console is `console.iamwaqargulzar.com` for the time being; the domain for client sites and previews is still to be chosen.
- Owner decision: the second backup copy is an encrypted USB drive on the server for the time being; cloud storage replaces it before the first client's production data.
- Owner decision: the operator's personal profile is its own tenant.
- Owner decision: the model gateway is built in-house.
- ADR-0033 added: technical defaults for R0 and R1. The "Decision required" lines it settles in the task contracts are replaced with the decision. AGENTS.md: Claude Code is the primary development worker, Prime second.
- Contracts: `OUTCOME_UNKNOWN` added to the Action states; `created_at` added to the authorization grant; `id` added to the tenant access grant.
- Owner decision: clients without a Google account create one on their own email, or have no login and the operator records their approval.

## 2026-11-14 — operator-run model

- ADR-0030 accepted: Presence OS is run by one operator for their own companies and managed clients; it is not sold. Plans, subscriptions, seats, billing, AI tiers sold in plans and AI Compute Units removed.
- Client roles (viewer, requester, approver); no client role can start AI work.
- Google sign-in only, by invitation.
- Operator console on its own hostname through the Cloudflare Tunnel; Proxmox/SSH by local network or the operator's WireGuard VPN.
- Cloud-only inference by default; GPU host optional.
- Task-class model routing (frontier and low-cost API), credential classes, tenant provider policy.
- Claude Code through the Claude Agent SDK added as a worker harness, with an operator start/approve gate.
- ADR-0031: social platform connectors are built in-house; the same-day proposal to self-host Postiz was withdrawn.
- Build preference recorded: features built in-house; other applications studied, not deployed or copied.
- Specs: R0-004, R0-007, R0-009, R0-011, R0-012, R1-001, R1-007 amended (revision 3); R1-004, R1-012, R1-013 rewritten (revision 4); small wording fixes in R1-006, R1-010, R1-011.
- Edge-case register extended from E-060 to E-090; E-002, E-004, E-005, E-008, E-052 reworded for the new model.
- New: `docs/delivery/gates.md`, `tools/build_docs.py`, `docs/archive/`.
- Rewritten: `00_START_HERE.md`, `README.md`, `PROJECT_MANIFEST.yaml`, `docs/DECISION_REGISTER.md`, `docs/ASSUMPTIONS_AND_OPEN_QUESTIONS.md`, and the focused documents on limits/budgets, tenant AI, model changes, tenant lifecycle, roles, onboarding, operator experience and vision.
- Archived: go-to-market and competitive documents, `plan-ai-entitlement.schema.json`, the legacy Codex handoff prompt, the August audit and changelog.
- Research: `docs/research/OPEN_SOURCE_LANDSCAPE_OPERATOR_RUN_2026-11-14.md` added (survey for the operator-run model). Edge cases E-091 to E-094 added from it. AgenticOS was read directly and its section corrected.
- ADR-0032 added: toolchain versions, package managers and repository. R0-001 has no blocking decisions left.

## 2026-11-10

- All R0 and R1 task contracts expanded to the full template (revision 2).
- `docs/research/GITHUB_LANDSCAPE_2026-11-10.md` added.

## 2026-08-10

- First v2 specification baseline. See `docs/archive/CHANGELOG_2026-08-10.md`.
