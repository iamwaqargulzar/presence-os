# Implementation Report — R0-007 AI Capability, Execution Profiles and PresenceBench Skeleton

Written 2026-12-01. Spec: [R0-007](../../../specs/R0/R0-007-ai-presencebench.md). Decisions: ADR-0010, ADR-0012, ADR-0013, ADR-0025, ADR-0029, ADR-0033. No new ADR.

- Starting commit: `2d0b5d1` (feat(R0-006): add append-only audit log, redaction and trace correlation), the head of `feat/R0-006-audit-observability`. The base was merged again at `f941fe1` (it now includes the R0-003 fix `15237b2`).
- Resulting commit: the head of branch `feat/R0-007-ai-presencebench`. It contains this report, so it cannot name its own hash.
- Execution profile: an autonomous session that another operator-started session launched; the owner was away. No controller exists yet (R0-011).
- Harness: Claude Code, desktop app.
- Model: Claude Opus 5.5 (`claude-opus-5-5`).
- Reasoning: the session default.
- Task/spec hash: sha256 `5752076b00e7a9c413c87baef4ae4d5ae8d6424134baba20ba76c307a3c745f9` of `specs/R0/R0-007-ai-presencebench.md`.
- Changed files: see `git diff --stat 2d0b5d1..feat/R0-007-ai-presencebench` (the base merge is included).
  - New:
    - `apps/core/presence_core/ai/`: `gateway.py`, `models.py`, `registry.py`, `registry_seed.json`, `bench.py`, `interfaces.py`, `adapters/fake.py` and `tests.py`;
    - `management/commands/presencebench.py`;
    - migration `0003_ai_registry.py`;
    - `benchmarks/presencebench/tasks/seed-001-slugify/`;
    - `evidence/R0/R0-007/`.
  - Changed: `apps.py` (registry sync after migrate), `models.py`, `settings.py` (`PRESENCE_AI_ADAPTERS`), `pyproject.toml` (TID251 banned imports) and `execution-profile.schema.json` (`credential_ref`, `adapter`, `revision`). Docs are listed below.
- Migrations: `0003_ai_registry` creates six platform tables and grants the runtime role exactly what it needs. `0004_run_approval` adds the approval table, read-only to the runtime role. Reverse tested on the dev database (`migrate presence_core 0002`, then forward again); CI migrates every test database from empty.
- Rollback: revert the branch, then run `manage.py migrate presence_core 0002 --database migrator`. No deployed state.

## What was built
- **Gateway** (`ai/gateway.py`):
  - one `Gateway.call(profile, operation, inputs, ctx, ...)` covers all 11 spec operations, including reason, code, image, embed, stt, tts and realtime_voice;
  - adapters are plug-ins named in `settings.PRESENCE_AI_ADAPTERS`;
  - output is labelled `GENERATED` and authorizes nothing;
  - routing modes are declared (`CLOUD_ONLY` is the default; `LOCAL_*` are paused while local inference is off).
- **Resolution** (`resolve`) fails closed, with a reason for each refused profile. A profile is refused on:
  - status: only `QUALIFIED`, `CANARY` and `ACTIVE` route;
  - credential class: `OPERATOR_SUBSCRIPTION` needs a recorded, unexpired `RunApproval` for the run's task (E-061, E-066);
  - locality (E-062);
  - the tenant provider policy, a hard filter; a tenant run without a policy fails closed;
  - capability (E-006).

  `Gateway.call` rechecks every filter.
- **Registries** (`ai/models.py`): model, harness, development controller, execution profile, task-class route and evaluation run.
  - These are platform tables with no `tenant_id`, which is stated in the model docstring and the docs.
  - Migration 0003 grants `presence_app` `SELECT` on the registries and `SELECT, INSERT` on evaluation runs.
  - Registry rows change only inside `migrate`. A `post_migrate` handler (`registry.sync_registry`) applies `registry_seed.json` as the owner role. The handler:
    - validates status transitions;
    - bumps `revision` on every changed entry;
    - rejects routes to unknown profiles;
    - audits `ai.profile_status` and `ai.registry_apply`.
- **Seed data:**
  - harnesses: Claude Code Agent SDK (primary), Prime Agent (second, `ACTIVE`), Codex, Oh My Pi, OpenCode, ReasoniX and direct API;
  - controllers: OpenHands (`CANARY`), separate from the harnesses, plus presence-direct;
  - five execution profiles, all `CANDIDATE`;
  - six task-class routes.
- **Interfaces only** (`ai/interfaces.py`): the `HarnessAdapter` and `DevelopmentController` Protocols from the registry document.
- **Usage telemetry:**
  - each `Measure` has a value and a grade (A, B, C, D or X). X always means the value is `null`, never 0.
  - Provider cache reads and writes are kept apart from harness cache.
  - `RunUsage` attributes usage to the controller, the worker parent, worker children, the reviewer and external resources.
- **PresenceBench:**
  - seed task `seed-001-slugify` with hard token, time and cost limits;
  - its verifier is pinned by SHA-256 and runs in a separate isolated process with a per-run nonce;
  - an evaluation identity record (model, harness, reasoning, system-prompt hash, context strategy, task, trial, environment);
  - the command `manage.py presencebench --operator <id>`;
  - the stored run is in [seed-run.json](seed-run.json) (success true, fake adapter, cost 0 grade A, cache fields grade X).

## Dependencies (review)
None added. `jsonschema` was already a dev dependency and the import-boundary test uses the installed `ruff`.

## Tests
36 tests in `apps/core/presence_core/ai/tests.py` (26 unit, 10 integration) after the review fixes.
- Routing:
  - each task class resolves to its configured profile; an unmapped class fails closed;
  - scheduled and client runs cannot use an `OPERATOR_SUBSCRIPTION` profile;
  - a missing capability fails closed;
  - only routable statuses resolve;
  - an unknown profile in a route is reported;
  - the provider policy is a hard filter;
  - local modes pause while local inference is off.
- Gateway:
  - an adapter swap needs no caller change;
  - every filter is rechecked at call time;
  - the log line has usage and no prompt or output, and survives the R0-006 redactor;
  - adapters load from settings.
- Lifecycle: valid and invalid transitions; unavailable usage is `null` with grade X, never zero.
- Bench:
  - the reference solution passes and records graded usage;
  - wrong output and output that fakes the pass line both fail;
  - the token limit is enforced;
  - a tampered verifier is refused;
  - a retired profile cannot be benchmarked.
- Seed and contract: every route names a seeded profile; seeds start unroutable; profiles validate against `execution-profile.schema.json`.
- Import boundary: `import anthropic` or `openai` outside `ai/adapters/` fails ruff TID251.
- Integration (PostgreSQL, real roles):
  - the runtime role reads the registries and cannot insert, update or delete them; it cannot rewrite or delete evaluation runs;
  - nothing resolves until a profile is promoted;
  - a route change and a status change are data-only, versioned and audited;
  - an invalid transition is rolled back;
  - a route to an unknown profile is rejected;
  - re-syncing an unchanged seed changes nothing;
  - the runtime role stores a bench run.

Gate results, run locally on 2026-12-01 after the review fixes and after merging the base again (it now includes `main`):

| Gate | Result |
|---|---|
| `make check` (fmt-check, lint, typecheck, unit tests, web) | passed |
| `make test-integration` (makemigrations --check, 33 integration tests across the app) | passed |
| `make scan-secrets` | passed |
| `tools/gate_selftest.sh` | passed |
| `python3 tools/build_docs.py` | `links: ok` |

## Security checks
- Vendor SDK imports are banned outside `presence_core/ai/adapters/` by ruff TID251, with a test proving it.
- Credentials are only referenced by name (`credential_ref`), never stored or logged. No real credential exists in this branch.
- Telemetry logs usage numbers and IDs only, never prompts or outputs.
- The registries are not writable by the runtime role; the owner role is used only by `migrate` and tests, which R0-003's `forbidden_db_access` check still enforces.
- Benchmark integrity: the verifier's hash is pinned, and the verifier runs in an isolated interpreter (`-I`, empty environment, temporary directory) with a nonce the worker never sees.
- Limit: the verifier and the generated code still run as this user with only a timeout. Real worker output must not be verified before the R0-012 sandbox exists (`shortcut:` comment in `bench.py`).

## Acceptance criteria
| Criterion | Result |
|---|---|
| AI Capability Gateway interface | yes |
| Model Registry, Harness Registry | yes |
| ExecutionProfile entity and contract | yes; schema refined |
| Adapters are pluggable | yes; swap test |
| Initial worker-harness entries | yes. Claude Code is primary and Prime second, per ADR-0033 (the spec text says Prime primary; see Assumptions) |
| Controller registry distinct, OpenHands canary | yes |
| PresenceBench runs a tiny audited seed task and records success/cost/cache/time | yes, with the fake adapter |
| No module imports a vendor SDK outside the adapter layer | yes, enforced by lint |
| DevelopmentRun telemetry attributes controller, parent, children/reviewer, external | yes, `RunUsage` shape; filled by R0-011 |
| Scheduled or unattended run cannot resolve `OPERATOR_SUBSCRIPTION` | yes; only a recorded operator approval unlocks it |
| Task-class mapping change is a data change | yes; edit `registry_seed.json`, run `make migrate` |
| Seed task run once on the frontier and once on the low-cost profile | **open**: no real adapter or API key yet (see below) |
| Reverse migrations tested | yes, on the dev database |
| Seed run record stored as evidence for R0-010 | yes, [seed-run.json](seed-run.json) |

## Assumptions (also in `docs/ASSUMPTIONS_AND_OPEN_QUESTIONS.md`)
- **Primary worker.** The spec says Prime Agent is primary. ADR-0033 and `AGENTS.md` make Claude Code primary and Prime the qualified second worker. The higher-authority text wins: the ADR outranks the spec's older wording on this point because the spec predates it. The seed follows ADR-0033.
- **No real adapter.** No API key exists, and live code would go untested. The frontier and low-cost runs wait for the Anthropic and DeepSeek adapters after the R0-008 secrets broker.
- **Registry writes run in `migrate` only.** R0-003 now keeps the owner role out of every runtime process. So there is no operator command and no base-revision check: the data file is the single source and `migrate` the single writer. Revisit this when R1 adds an operator console.
- All seed profiles start `CANDIDATE`; nothing routes until the operator promotes one in the data file.
- Gateway telemetry is a structured log line, not a table.
- Usage buckets are named harness-neutrally (`worker_parent`, `worker_children`, `reviewer`).
- Prices are empty and harness versions `unpinned`; revalidate before use.

## Reviewer
An independent review on the pull request requested changes; it is saved as [independent-review.md](independent-review.md). The owner reviews the draft pull request.

## Fixed after the independent review
- M1, provider policy opt-in: a run with a `tenant_id` and no provider policy now fails closed (`provider_policy_missing`), in `resolve` and in `Gateway.call`.
- M2, claimable approval: `RunContext.approved_by` and `operator_authorized` are gone. An `OPERATOR_SUBSCRIPTION` profile needs `approval_id` and `task_id` naming a recorded, unexpired `RunApproval` row (migration 0004). The runtime role can only read that table. Nothing writes it until the R1 operator console exists, so subscription profiles do not resolve outside tests until then. `presencebench --approval <id>` passes one.
- m1: the seed may not set `revision`, may not start a new profile routable, and may not swap an existing profile's model or harness. Entries it no longer lists are logged (`registry_entry_not_in_seed`).
- m2: callers can narrow the allowed statuses but not widen them past the evaluable set.
- m3: the runtime role can still insert an evaluation run; documented with a `shortcut:` note and in presencebench.md. R0-010 must recheck runs before promotion.
- n1: `docs/delivery/gates.md` says to copy the new `.env.example` keys after merging R0-003.
- n2: follow-up. The reverse-migration check stays manual; automating it changes the protected Makefile.
- New tests: a forged approval is refused (claimed operator, unknown ID, another task's approval, no task, expired, no lookup), a tenant run without a policy fails closed, statuses cannot be widened, the seed rules, unlisted entries, and the runtime role cannot write approvals.

## Cost/tokens/cache
Not measured for the session. Tests and the seed run use the fake adapter and spend nothing.

## Fixed in the base while building this
- `ruff format --check` failed on the base: `docs/security/audit-ledger.md` had an unformatted Python block, and the compiled exports copy it. The block is reformatted here and the exports are rebuilt.
- Another worktree held web smoke port 3199. This worktree's untracked `.env` sets `PRESENCE_SMOKE_PORT=15463`; nothing is committed for it.

## Known limitations
- The verifier is in the repository, so it is readable by a worker with repository access. Hiding it waits for R0-012.
- The low-cost profile's `public`-only data class for new tenants is R1-012.
- The registry seed has no operator UI; edits are reviewed like code.
- Found in the base, not fixed here: the web smoke test (`apps/web/test/smoke.test.js`) leaves its `next-server` running after `make test`. The next run then tests the stale server, and after a code change it fails. Stop the leftover process before rerunning.

## Docs updated
`docs/ai/capability-gateway.md`, `docs/ai/model-harness-registry.md`, `docs/ai/presencebench.md`, `benchmarks/presencebench/README.md`, `evals/README.md`, `docs/security/audit-ledger.md`, `docs/delivery/gates.md`, `docs/ASSUMPTIONS_AND_OPEN_QUESTIONS.md`, `CHANGELOG.md`, handoff files.
