# ADR-0040 — In-Repo Deterministic Development Controller
Status: Proposed (2026-12-02). Drafted during R0-011 with the owner away; the owner accepts or rejects it on the R0-011 pull request (#10). Until then the spec (rev 3) and `AGENTS.md` ("OpenHands/controller owns…") still name OpenHands; both are owner follow-ups.

## Context
R0-011 asks for an "OpenHands development controller". Two rules in `AGENTS.md` (ADR-0030) conflict with deploying OpenHands as that controller: product features are built in this repository, and other open-source applications are studied for ideas but not deployed. OpenHands is an application (agent server, runtime images, UI), not a library behind a dependency review. The spec also lists a fallback that "can operate Prime directly if OpenHands infrastructure is unavailable", and ADR-0033 makes Claude Code through the Claude Agent SDK the primary worker and Prime Agent the second worker. The task brief says that, on this conflict, the smallest in-repo controller is built and the conflict recorded here.

## Decision
1. **No OpenHands deployment.** The development controller is `presence_core.devctl` in this repository, registered as controller `presence-direct` (version `in-repo`). The `openhands` registry row stays CANARY with version `not-deployed` and is never selected. The spec's "fallback path" is the only path.
2. **Deterministic by default.** Lifecycle, leases, worktrees, gates, review and integration are plain code. No model client exists in the controller; every finished run records a controller usage record with `model_calls = 0` (grade A), and a non-zero value raises `devctl.controller_llm_alert` (E-041). `REASONING_ESCALATION` mode exists only as a recorded value.
3. **State in PostgreSQL, not Temporal, for R0.** `DevelopmentRun`, `TaskLease`, `DevelopmentEvent` and `UsageRecord` are platform tables (no tenant data). State changes are compare-and-set on a version column, each with a `devctl.transition` audit event. One unreleased lease per task is enforced by a partial unique index; a lease expires unless renewed, and an expired lease lets another controller recover the run. A Temporal wrapper (R0-005) is deferred until runs need durable timers beyond one controller loop; `manage.py devctl run` is the driver.
4. **Workers through process adapters.** `ClaudeCodeWorkerAdapter` drives the official `claude` CLI in `--print --input-format stream-json --output-format stream-json` mode, the same JSON-lines protocol the Claude Agent SDK uses. `PrimeWorkerAdapter` drives `prime-agent --mode rpc`. Both start in their own process group with a run marker in the environment, check a startup handshake (exact version, model, working directory, session, credential source; Prime also reasoning, session directory and stale children) and fail closed. `stop_tree` kills the group and any process carrying the run marker, then verifies none survives. No TUI scraping, no OAuth token handling: subscription runs use the harness's own login on the Worker VM.
5. **Independent verification.** The worker's claim of success is ignored. The controller takes the worker's diff, refuses it if it touches a protected path (as listed at the pinned commit) or the task's spec, applies it in a fresh worktree and runs the gate policy's commands there with a scrubbed environment, recording exit codes. Review in R0 is deterministic (non-empty change, allowed paths only); model review and the owner's review stay on the pull request.
6. **Approval gate.** A run on an `OPERATOR_SUBSCRIPTION` profile is refused at submission when started by a schedule, waits in READY without a live `RunApproval`, and is checked again just before launch. The approval record alone authorizes the run; `started_by` is only a label. Approvals are bound to the run and its execution profile (a reroute clears them) and are written only by `devctl approve`, which needs the owner at a terminal (a TTY, outside any development run) and the owner's database role. The runtime role keeps R0-007's read-only grant on `RunApproval`, and `devctl run`/`tick` refuse to start while the owner's role is configured. The database stamps `approved_at` and refuses an expiry more than 24 hours later. Shortcut: a terminal plus the owner's password proves presence, not identity; R0-004 sign-in plus a dedicated approver role replaces it (an R0-004 endpoint running as the runtime role would not, on its own).

## Alternatives considered
- Deploy OpenHands as the controller with a Prime adapter: conflicts with ADR-0030's build-in-repo rule and adds a service with its own sandbox and model calls to qualify. Rejected for R0.
- Temporal workflow per run now: durable, but it doubles the state model before one real run has happened. Deferred.
- Claude Agent SDK Python package instead of the CLI's stream-json mode: a new dependency that wraps the same CLI process. Rejected; the adapter speaks the protocol directly.

## Consequences
- Spec text that names OpenHands is satisfied by the in-repo controller; `docs/ai/openhands-prime-development-factory.md` records this.
- Scheduling is one process per Worker VM; two controllers can run safely (leases), but there is no queue service.
- Gates run without a sandbox until R0-012 (`sandbox_profile_id = none-r0-012`); the Worker VM's isolation (R0-009) is the boundary until then.
- The real end-to-end run on a low-risk task, required by the definition of done, is still open.

## Security impact
No production secrets reach a worker: the worker and gate environments are built from an allow-list of variables, and the gate environment also drops the worker's. Raw worker output is redacted before it is written. A worker cannot change its spec, the protected-path list or the gates for its own run, because all three are read from the pinned commit, not the workspace. Operator endpoints answer 403 to everyone until R0-004 supplies operator identity. The runtime role may update only the run's lifecycle columns (not its task, spec hash, start commit, allowed paths, limits or starter), and a trigger refuses any state change outside the state machine and any MERGE_CANDIDATE without recorded passing gates and a candidate commit. Gates run with a fresh empty `HOME`. Claude Code workers start with `--setting-sources=` (no user, project or local settings), a controller-written `--settings` file that disables hooks and project MCP servers, and `--strict-mcp-config`. The controller also protects `.claude/*`, `.mcp.json`, the agent instruction files and the gate configuration (`pyproject.toml`, `uv.lock`, `.pre-commit-config.yaml`, the web package and lint/TS config), and refuses to resume a session whose workspace touched any of them. Limit: gates still run as the controller's Unix user until the R0-012 sandbox.

## Cost
No new service or dependency. Worker cost is bounded per run by `Limits` (wall time, model calls, tokens, children, depth, retries); defaults follow ADR-0033 (two children, depth one).

## Migration/rollback
Migration `presence_core/0005_devctl` adds the four tables, their grants, and the `RunApproval` database default and 24-hour check; its reverse removes them (tested on the development database). Rolling back loses run history, so it is for development only.

## Supersedes
None. Refines `docs/ai/openhands-prime-development-factory.md` (controller choice) and ADR-0033 (controller default).

## Superseded by
None.
