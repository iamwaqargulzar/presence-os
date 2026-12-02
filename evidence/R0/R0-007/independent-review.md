# Independent review — R0-007 AI execution profiles and PresenceBench (PR #9)

Reviewer: an independent Claude Code session (Claude Opus 5.5). It did not write this change. Written 2026-12-01.
Reviewed head: `d37c842`. Scope: `git diff origin/feat/R0-006-audit-observability...origin/feat/R0-007-ai-presencebench` (R0-007's own changes only), the spec `specs/R0/R0-007-ai-presencebench.md` and `evidence/R0/R0-007/report.md`.

## Gates
Run on `d37c842`, with a gitignored `.env`: `PRESENCE_DB_PORT=15442`, role passwords from `openssl rand -hex 24`, and `PRESENCE_SMOKE_PORT=15473`.

| Command | Result |
|---|---|
| `make check` | pass: 44 + 2 + 8 unit tests, web smoke 0 failures |
| `make test-integration` | pass: `makemigrations --check` clean, 29 integration tests |
| `tools/gate_selftest.sh` | pass: "all gates reject seeded violations" |
| `make services-down` | done, 0 containers left |

Environment notes, not caused by this PR:
- On the first run the web smoke test failed. A stale `next-server` from another worktree held port 3199, so the test hit the wrong server. This is the leftover-server problem the report already lists under known limitations. Setting `PRESENCE_SMOKE_PORT` fixed it.
- `.env.example` now needs `PRESENCE_DB_APP_PASSWORD` and `PRESENCE_DB_MIGRATOR_PASSWORD` (R0-003).

## What is good
- **No hardwiring:**
  - Adapters are data (`PRESENCE_AI_ADAPTERS`, `ExecutionProfile.adapter`).
  - Vendor SDK imports are banned outside `ai/adapters/` by ruff TID251, and a test proves it.
  - The adapter-swap test needs no caller change.
  - Usage buckets are harness-neutral.
- **The subscription gate fails closed** for scheduled and client contexts, and `Gateway.call` rechecks it.
- **Registry tables:**
  - `presence_app` gets `SELECT` only on the five registries and `SELECT, INSERT` on evaluation runs.
  - The integration test proves the runtime role cannot INSERT, UPDATE or DELETE registries, or rewrite or delete runs.
  - The tables have no `tenant_id` by design, and that is stated.
- **No secrets.** `credential_ref` is a name only, and `seed-run.json` holds only hashes, IDs and usage. Unavailable usage is `null` with grade X, never 0.
- **No new dependency.** `uv.lock` is unchanged, and `pyproject.toml` changes only the ruff config.
- **Bench integrity:**
  - the verifier is pinned by SHA-256;
  - it runs isolated (`-I`, empty env, temp directory) with a stdin nonce;
  - a run that fakes the pass line fails.

  The unsandboxed run is honestly marked `shortcut:` until R0-012.
- **The open criterion is reported, not hidden.** The real frontier and low-cost runs wait for real adapters, as STATUS.md and the report say.

## Findings

### M1 — major — The tenant provider policy is opt-in, so leaving it out fails open
`ai/gateway.py:186, 198, 222, 304`; `ai/bench.py:84`.
- **What is wrong:**
  - `allowed_providers=None` means "no tenant policy" and skips the check entirely, even when `ctx.tenant_id` is set.
  - The policy comes from the caller, not from the tenant, so each caller must remember to load it and pass it.
  - `run_task` passes none.
  - The test `test_tenant_provider_policy_is_a_hard_filter` only shows that a policy is enforced *when given*.
- **Failure scenario:** R1-012 or any later caller makes a tenant-scoped call (`RunContext(tenant_id=…)`) and forgets `allowed_providers`. The call routes to any provider, including one the tenant has excluded. `AGENTS.md` asks for the policy to be "a hard filter", which means it cannot be skipped.
- **Fix:**
  - In `denial_reasons`, deny with `provider_policy_missing` when `ctx.tenant_id is not None and allowed_providers is None`. Keep `None` only for platform runs with no tenant, such as PresenceBench.
  - Better, once R1-012 lands: have the gateway load the policy for `ctx.tenant_id` itself and stop taking it from the caller.
  - Add a test: a tenant context with no policy is denied in both `resolve` and `Gateway.call`.

### M2 — major — "Operator started or approved" is a string anyone can claim
`ai/gateway.py:166-167`; `management/commands/presencebench.py:21, 33`.
- **What is wrong:**
  - `operator_authorized` only checks that `started_by` or `approved_by` starts with `"operator:"`.
  - Both are free strings set by the caller.
  - `presencebench --operator <anything>` builds `started_by="operator:<anything>"` from argv.
- **Failure scenario:** a cron job, a scheduled Temporal activity or a client-triggered queue worker builds `RunContext(started_by="operator:owner")`, or shells out to `presencebench --operator owner`. It can then resolve an `OPERATOR_SUBSCRIPTION` profile with nobody present. This is the exact case E-061 and the spec criterion ("a scheduled or unattended run cannot resolve `OPERATOR_SUBSCRIPTION`") forbid. Today the routing tests only prove that honest callers label themselves correctly.
- **Fix (smallest):**
  - Make the authorization a value only trusted code can create. For example, `RunContext.approval_id` must name a recorded approval: an audit `ai.run_approved` event or row written by the operator console or session, and `resolve` checks that it exists and matches `task_id`. Until such a record exists, `OPERATOR_SUBSCRIPTION` stays unresolvable.
  - Document the trust boundary in `capability-gateway.md`.
  - For the CLI, mark it as an operator-only interactive tool. Require a TTY (`sys.stdin.isatty()`) or deny subscription profiles from it until the approval record exists.
  - Add a test: a context that only claims `operator:` without a valid approval is denied.

### m1 — minor — The registry seed can bypass the lifecycle and the revision rules
`ai/registry.py:86-96`.
- **What is wrong:**
  1. A **new** entry is created with whatever status it carries (`create(**entry)`), so `check_transition` never runs. A seed line `{"id": "new", "status": "ACTIVE", …}` routes immediately, skipping CANDIDATE, QUALIFIED and CANARY.
  2. `revision` can be set from the seed and is then overwritten by `setattr` before `+= 1`.
  3. An existing profile's `model` or `harness` can change in place, keeping its ID and history. The lifecycle comment says a changed model or harness is a new profile.
  4. Entries removed from the seed linger in the database, and nothing reports them.
- **Failure scenario:** a reviewer approving a data-only seed change can promote an unqualified model to ACTIVE, or swap the model under a qualified profile, and the change reads like a normal edit. PresenceBench results recorded against the old model then appear to qualify the new one.
- **Fix:**
  - For new execution profiles, allow only an initial status of `DISCOVERED` or `CANDIDATE`; raise otherwise.
  - Reject a `revision` key in seed entries.
  - Reject a change to `model` or `harness` on an existing profile, with an error that says to create a new profile ID.
  - Log, or raise on, database entries absent from the seed; RETIRED is the way to remove one.
  - Add a test for each rule in `RegistryDatabaseTests`.

### m2 — minor — Callers choose which statuses are allowed
`ai/gateway.py:187, 303`.
- **What is wrong:** `statuses` is a free parameter of `resolve` and `Gateway.call`. Passing `set(Status)` routes `REJECTED` and `RETIRED` profiles. Only `bench.py` needs a wider set (`EVALUABLE`).
- **Fix:** have `denial_reasons` intersect `statuses` with `EVALUABLE`, so `REJECTED` and `RETIRED` can never be called. Add an assert-based test. Better still, give PresenceBench its own entry point and drop the parameter from `Gateway.call`.

### m3 — minor — Any runtime process can store a benchmark result
`migrations/0003_ai_registry.py:242`.
- **What is wrong:** `presence_app` may INSERT any `EvaluationRun`, including `success=true` for a profile that never ran. R0-010 will use these rows as qualification evidence.
- **Fix:** accept this for R0, but write the limit down in `docs/ai/presencebench.md` and the assumptions document. A `shortcut:` comment is fine. Before R0-010 relies on these rows, record the verifier result where the runtime role cannot forge it: a separate `presence_bench` role, or an audit event that is cross-checked.

### n1 — nit — `.env.example` and gate environment
Not this PR's fault, but it bit this review. After R0-003 merges, every existing worktree `.env` lacks the two role passwords, and the failure is an opaque integration error. One line in `docs/delivery/gates.md` would help ("copy the new `.env.example` keys after merging R0-003"), and so would a `make` check that the variables are set.

### n2 — nit — The reverse migration is tested only by hand
The report says the reverse migration was tested on the dev database. CI only migrates forward. That is acceptable for R0, but a one-line `migrate presence_core 0002 && migrate` step in `test-integration` would make it permanent.

## Focus-area summary
| Area | Result |
|---|---|
| No hardwiring to a model, provider or harness | yes |
| Tenant provider policy is a hard filter | **no**: opt-in, fails open when left out (M1) |
| `OPERATOR_SUBSCRIPTION` only for operator-started or approved runs | gate exists and fails closed, but the authorization can be claimed (M2) |
| Registries are data, written only during migrate | yes for the runtime role; the seed can skip the lifecycle (m1) |
| No secrets in fixtures | yes |
| Deterministic tests with a fake adapter | yes |
| RLS and grants on new tables | platform tables, no RLS by design; grants minimal and tested |
| Dependency review | none added, verified |

## Verdict
**Changes requested.** No blockers, and every gate passes. M1 and M2 should be fixed before merge. They are the two invariants this task exists to establish, and later tasks (R0-011, R1-012) will build on the gateway as written. m1 and m2 are small and belong in the same repair pass. m3 can be documented now and fixed before R0-010.

