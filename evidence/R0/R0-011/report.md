# Implementation Report — R0-011 Development Controller and Worker Adapters

Written 2026-12-02. Spec: [R0-011](../../../specs/R0/R0-011-openhands-prime-controller.md), revision 3 (its "ADR-0030 amendments" section overrides older text). Decisions: ADR-0025 to ADR-0028, ADR-0030, ADR-0033, and new [ADR-0040](../../../docs/adrs/ADR-0040-in-repo-development-controller.md).

- Starting commit: `f586058` (Merge pull request #9, R0-007), on `main`.
- Resulting commit: the head of branch `feat/R0-011-openhands-prime-controller`. It contains this report, so it cannot name its own hash.
- Execution profile: an autonomous session that another operator-started session launched; the owner was away. No controller existed yet; this task builds it.
- Harness: Claude Code, desktop app.
- Model: Claude Opus 5.5 (`claude-opus-5-5`).
- Reasoning: the session default.
- Task/spec hash: sha256 `8085339b5562dfa4c8aa68531c071d2bbca6af2f7223a64411ee6c26c2a40392` of `specs/R0/R0-011-openhands-prime-controller.md`.
- Changed files: see `git diff --stat f586058..feat/R0-011-openhands-prime-controller`.
  - New:
    - `apps/core/presence_core/devctl/`: `contracts.py` (states, transitions, events, limits, run spec), `models.py`, `controller.py`, `adapters.py`, `git.py`, `taskgraph.py`, `views.py`, `fake_harness.py`, `tests.py`;
    - `management/commands/devctl.py`;
    - migration `0005_devctl.py`;
    - `docs/adrs/ADR-0040-in-repo-development-controller.md`, `docs/operations/development-controller.md`;
    - `evidence/R0/R0-011/`.
  - Changed: `settings.py` (`PRESENCE_DEVCTL`), `urls.py` (`/api/dev/runs`), `ai/registry_seed.json` (controller `presence-direct` selected, OpenHands `not-deployed`, Claude Code pinned 2.1.331), `ai/models.py` (`RunApproval` database default and 24-hour check), `ai/interfaces.py` (the R0-007 Protocols now match the implementation), `ai/tests.py`, `contracts/schemas/development-run.schema.json` (now the run report). Docs are listed below.
- Migration: `0005_devctl` creates `DevelopmentRun`, `TaskLease` (partial unique index: one unreleased lease per task), `DevelopmentEvent` and `UsageRecord`, grants the runtime role SELECT/INSERT/UPDATE only (no DELETE), and gives it a column-limited INSERT on `RunApproval` with a database default for `approved_at` and a check that expiry is at most 24 hours later. Reverse tested on the dev database (`migrate presence_core 0004 --database migrator`, then forward again); CI migrates every test database from empty.
- Rollback: revert the branch, then `manage.py migrate presence_core 0004 --database migrator`. Run history is lost; no deployed state exists.

## What was built
- **Controller** (`devctl/controller.py`), registered as `presence-direct`. OpenHands is not deployed: it conflicts with the `AGENTS.md` rule to build product features here and not deploy other applications; ADR-0040 records the conflict and the decision.
  - State machine with all 19 spec states; every change is compare-and-set on `version` and audited (`devctl.transition`) in the same transaction.
  - All 12 spec operations: `register_task_graph`, `ready_tasks` (reads `depends_on` from `specs/`), `acquire_lease` (renewed while running, expires after 5 min), `create_workspace` (worktree per run at the pinned commit), `launch_worker`, `monitor_worker`, `execute_gate_policy`, `request_review`, `integrate_candidate` (commits a `dev/<task>-<run>` branch and checks it merges into the base), `recover_orphaned_run`, `cancel_run`, `aggregate_usage`.
  - Pins per run: spec sha256, start commit, authority revision (Git object IDs of `AGENTS.md` and `docs/adrs/` at the start commit), controller id/version/mode, execution profile and revision, sandbox profile, gate policy and revision, allowed paths, tools, network, limits. A spec changed after pinning blocks the run.
  - `Limits` (wall time, model calls, tokens, children, child depth, retries, USD) checked on every event; a breach stops the tree and ends in `TIMED_OUT` or `BUDGET_EXHAUSTED`.
  - Controller modes `DETERMINISTIC` (default) and `REASONING_ESCALATION` (recorded only). The controller has no model client; each finished run writes a controller usage record with `model_calls = 0`, grade A; non-zero raises `devctl.controller_llm_alert` (E-041).
- **Approval gate** (E-061, E-066): an `OPERATOR_SUBSCRIPTION` run started by a schedule is refused at submission; an operator-started one waits in READY until a live `RunApproval` exists, and the approval is checked again immediately before launch (expired → `BLOCKED`).
- **Adapters** (`devctl/adapters.py`): one process adapter implementing all 13 spec operations, with `ClaudeCodeWorkerAdapter` (primary, `claude --print --input-format stream-json --output-format stream-json`, the Agent SDK protocol) and `PrimeWorkerAdapter` (`prime-agent --mode rpc --no-self-refine`).
  - Own process group, run marker in the environment, environment built from an allow-list.
  - Startup handshake fails closed on version, model, working directory, session, credential source (subscription vs API key); Prime also reasoning, session directory and stale children.
  - Events normalised to 17 Presence types and stored redacted; raw output goes, redacted, to an artifact file outside the database.
  - Usage per actor (parent, each child) with grades: C for API, D for subscription (estimates); reasoning tokens stored as unavailable (X).
  - `stop_tree` kills the group and any process with the run marker, then verifies nothing survives.
  - Provider limits (subscription window or paid credit) are both "limit reached" with a reason and reset time; the adapter does not depend on how usage is billed.
- **Independent verification**: the worker's claim is ignored. The controller diffs the workspace against the pinned commit, refuses any change to a protected path (list read at the pinned commit) or the task spec, applies the diff in a fresh worktree and runs the gate policy's argv commands there with a scrubbed environment and a timeout, recording exit codes. Deterministic review: non-empty change, only `allowed_paths`.
- **Operator access**: `manage.py devctl submit|approve|cancel|requeue|run|tick|ready|show`. The four spec endpoints exist under `/api/dev/runs` and answer 403 to everyone until R0-004 provides operator identity.
- **Contract**: `development-run.schema.json` rewritten (draft 2020-12, `additionalProperties: false`) to describe the run report; the success test validates a real report against it.

## Dependencies (review)
None added. Standard library for processes and signals (`subprocess`, `os.killpg`, `/proc` scan); `git` CLI already required; `jsonschema` already a dev dependency (tests only). No code was copied from OpenHands, Prime or the Claude Agent SDK.

## Tests
20 tests in `apps/core/presence_core/devctl/tests.py`, all through the fake harness (`devctl/fake_harness.py`), which speaks both protocols. No real Claude Code, Prime or OpenHands process was started and no credential was used.
- Contract (unit): every state has a rule and terminal states are final; `depends_on` parsing; profile checks; every operator endpoint refuses without identity.
- Adapter conformance (unit, run for both adapters):
  - success: events, graded usage, changed files;
  - handshake fails closed on wrong version, model, working directory and stale children;
  - wrong credential source fails closed;
  - `stop_tree` kills an escaped grandchild (new session, same marker);
  - rate limit and children are reported;
  - Prime argv always disables self-refinement.
- Controller (integration, PostgreSQL with real roles):
  - both workers take the fixture task to `MERGE_CANDIDATE` with gates rerun independently; the transition list is exact and the report validates against the schema;
  - a subscription run without approval never reaches `WORKER_RUNNING`; an approval that expires before launch gives `BLOCKED`; a scheduled start is refused;
  - a worker that claims success with failing tests ends `GATE_FAILED`; tampering with a protected test or the spec ends `GATE_FAILED`; a path outside `allowed_paths` ends `REVIEW_FAILED`; a wrong model fails the handshake;
  - a usage limit ends `BUDGET_EXHAUSTED` with the reason; the run resumes the same session, or is rerouted to an API profile;
  - child-count and wall-time limits stop the worker;
  - cancel kills every process of the run and releases the lease;
  - two controllers contend: one lease, one worker; after the leaseholder dies, recovery resumes the same session with no second `RUN_STARTED`;
  - dependency order and spec pinning;
  - controller model calls raise the alert;
  - the runtime role cannot delete run records.

Gate results, run locally on 2026-12-02 on the final tree:

| Gate | Result |
|---|---|
| `make check` (fmt-check, lint, typecheck of 53 files, unit tests, web) | passed |
| `make test-integration` (makemigrations --check, 43 + 9 integration tests) | passed |
| `make scan-secrets` | passed (no leaks) |
| `tools/gate_selftest.sh` | passed |
| `python3 tools/build_docs.py` | `links: ok` |

## Security checks
- No production secrets: worker and gate environments are allow-listed; the gate environment drops the worker's variables. Raw output is redacted before it is written.
- A worker cannot change its spec, protected tests or gates for its own run: all are read from the pinned commit.
- No TUI scraping, no OAuth token handling, no header imitation: the official CLIs in their documented machine modes, logged in by the harness itself.
- Subscription runs need a recorded operator approval checked twice; LLM output never authorizes anything.
- Runtime role cannot delete runs, leases, events or usage.
- Limits: gates run without a sandbox until R0-012 (`sandbox_profile_id = none-r0-012`); worker stderr is discarded (`shortcut:` comment).

## Acceptance criteria
| Criterion | Result |
|---|---|
| DevelopmentRun schema, entity, state machine | yes |
| Lease prevents a duplicate active worker | yes; contention and recovery tests |
| Isolated worktree allocation and cleanup | yes |
| Prime handshake checks version, model, reasoning, cwd, session isolation | yes, against the fake harness; Prime event names are assumed |
| Event stream normalised and persisted with redaction | yes |
| Parent and subagent usage attributed when exposed | yes |
| Cancel/timeout stops root and run-owned children | yes |
| Independent gate runner after worker completion | yes |
| Controller and worker usage recorded separately | yes |
| Fallback operates Prime directly without OpenHands | yes; it is the only path (ADR-0040) |
| Integration test uses a tiny safe fixture repo | yes |
| Spec changed after pinning is not accepted | yes |
| DETERMINISTIC run records zero controller LLM calls | yes |
| Fixture task completes through `ClaudeCodeWorkerAdapter` with the same verification | yes |
| Subscription run without approval never reaches WORKER_RUNNING | yes |
| Subscription rate limit → BUDGET_EXHAUSTED, resumable or reroutable | yes |
| **DoD:** one real low-risk task run end to end with telemetry | **open**: tests may use the fake harness only; needs the owner to approve a real run |
| **DoD:** independent review of the process-control code | **pending** |

## Assumptions (also in `docs/ASSUMPTIONS_AND_OPEN_QUESTIONS.md`)
- OpenHands is not deployed (ADR-0040); the owner may reverse this.
- State in PostgreSQL; a Temporal (R0-005) wrapper is deferred. `devctl run` is the driver; `tick` from a short-lived process leaves a launched worker for the next tick to recover.
- Prime RPC event names and the `ready` handshake fields are assumed; check by hand before the first real Prime run.
- Claude Code's `init` message does not report reasoning effort, so it is passed but not verified.
- Version drift: the seed pins Claude Code 2.1.331; this machine has 2.1.332. The handshake would refuse it; update the seed before a real run. Prime 0.7.1 pinned; not run.
- The runtime role gained a column-limited INSERT on `RunApproval` (R0-007 had it read-only), because the controller's operator command must record approvals; the database caps expiry at 24 h.
- Review inside the controller is deterministic; model and owner review stay on the pull request.

## Reviewer
Independent review: **pending**. The owner reviews the draft pull request.

## Cost/tokens/cache
Not measured for the session. All tests use the fake harness and spend nothing.

## Known limitations
- No sandbox for gates (R0-012); worker stderr discarded.
- No Temporal workflow; one controller process per Worker VM.
- Endpoints are 403 until R0-004.
- Reverse migration checked by hand (automating it changes the protected Makefile).

## Docs updated
`docs/adrs/ADR-0040-in-repo-development-controller.md`, `docs/operations/development-controller.md`, `docs/ai/openhands-prime-development-factory.md`, `docs/ai/prime-worker-adapter.md`, `docs/ai/openhands-controller-start.md`, `docs/DECISION_REGISTER.md`, `docs/security/audit-ledger.md`, `docs/ASSUMPTIONS_AND_OPEN_QUESTIONS.md`, `CHANGELOG.md`, handoff files.
