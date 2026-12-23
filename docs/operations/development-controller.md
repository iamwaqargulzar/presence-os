# Development Controller Runbook

> R0-011, 2026-12-02. Decision: [ADR-0040](../adrs/ADR-0040-in-repo-development-controller.md). Code: `apps/core/presence_core/devctl/`.

Runbook checked on 2026-12-23. [ADR-0040](../adrs/ADR-0040-in-repo-development-controller.md) remains Proposed.

Before a real run, verify Worker VM isolation using the [pre-audit checklist](../../evidence/R0/R0-010/pre-audit-2026-12-22.md#5-owner-decisions-and-hardwarelive-drills-required-to-close-r0-010). The development controller checks one task contract and can produce a candidate branch. It runs on the Worker VM only, spends no LLM tokens itself, and never merges: the candidate becomes a pull request that the owner reviews.

## Before the first real run
1. Check the pinned harness versions in `apps/core/presence_core/ai/registry_seed.json` against the Worker VM: `claude --version` and `prime-agent --version`. A mismatch makes the startup handshake refuse the run (on 2026-12-02 the seed pins Claude Code 2.1.331 while 2.1.332 is installed on the development machine). Change the seed, not the check.
2. For Prime, start `prime-agent --mode rpc` once by hand and compare its first lines with [prime-worker-adapter.md](../ai/prime-worker-adapter.md#implementation-status-r0-011-2026-12-02).
3. Set `PRESENCE_DEVCTL_REPO` (the repository the controller works on) and `PRESENCE_DEVCTL_WORK_ROOT` (where run worktrees go; default `/var/lib/presence-devctl/runs`). Gate commands come from `PRESENCE_DEVCTL["gate_policies"]` in settings, never from a worker.
4. The Worker VM has no production secrets and no management-LAN access (R0-009). Gates run without a sandbox until R0-012.

## Commands
All commands are `uv run python apps/core/manage.py devctl <action>`.

| Action | What it does |
|---|---|
| `ready` | Lists tasks whose `depends_on` tasks are done. |
| `submit --task R0-0xx --profile <execution profile> --started-by operator:<you> --allowed-path <glob> [--allowed-path <glob>]…` | Pins the spec hash and start commit and creates the run in PLANNED. The first `run` or `tick` moves it to READY once its dependencies are done. Prints the run ID. A `schedule:` starter is refused for subscription profiles. |
| `approve <run> --operator <you>` | Records an approval (12 hours) for this run and its current profile. Needed before a run on an `OPERATOR_SUBSCRIPTION` profile can launch; a reroute needs a new one. Run it yourself at a terminal; it asks for the owner's database password (`presence_migrator`) with a hidden prompt, so leave `PRESENCE_DB_MIGRATOR_PASSWORD` unset and the password never sits in the process environment. It refuses without a terminal or inside a development run. `run` and `tick` refuse while `PRESENCE_DB_MIGRATOR_PASSWORD` is set. |
| `run <run>` | Drives one run. The polling loop defaults to 600 seconds and can return a waiting or running state. Inspect the printed state and use `show` to check progress. Use `run` for a real task. |
| `tick` | Steps every unsettled run once and recovers runs whose controller has gone (expired lease). A short-lived process may leave a launched worker without a driver. Recovery of a running worker waits for a missing or expired lease. |
| `show <run>` | Prints the run report (`contracts/schemas/development-run.schema.json`). |
| `cancel <run> --operator <you>` | Asks the controller to stop the run. The controller driving it kills the whole process tree, releases the lease and removes the worktrees. |
| `requeue <run> --operator <you> [--profile <other>]` | Puts a BUDGET_EXHAUSTED, BLOCKED or ORPHANED run back in READY. The same profile resumes the same session; another profile starts a fresh session in the same workspace. |

The [HTTP endpoints](../../apps/core/presence_core/devctl/views.py) under `/api/dev/runs` check `request.user.is_operator` for submission, inspection, cancellation and resume. R0-004 supplies the signed-in user. PR #16 explicitly requires an authenticated, active operator and validates request fields; PR #21 adds single-use step-up (`POST /api/dev/runs/step-up` requesting Google OIDC `prompt=login`, `max_age=0`, and essential `auth_time` → cookie rotation → contract-bound `confirm` with `SELECT FOR UPDATE` + `salted_hmac` tombstone consumption, bounded by `PRESENCE_STEP_UP_MAX_AGE_SECONDS`, default 120 s / max 300 s) and a controller-signed Worker VM dispatch gate (`PRESENCE_DEVCTL_SIGNING_KEY`, >= 32 bytes, never `SECRET_KEY`) backed by `DatabaseReplayCache` (to be wired into `launch_worker` after PR #14 merges; when rotating the `DatabaseReplayCache` signing key, pause dispatch for 135 s so in-flight nonces expire first and keep all verifiers on the same cache key). PR #20 adds overlapping-path and per-schema migration lane serialization (E-028, E-029). Approval remains terminal-only.

## States
`PLANNED → READY → LEASED → WORKSPACE_READY → WORKER_RUNNING → VERIFYING → REVIEWING → INTEGRATING → MERGE_CANDIDATE`. `STAGING_READY` is reserved for the release step. Other ends, with `state_reason` saying why:
- `BLOCKED` if the spec changed or approval is missing at the final launch check. Before leasing, a run without approval waits in `READY`.
- `WORKER_FAILED`: the handshake refused the worker, the worker crashed, or `resume_refused:protected_path_modified` (the workspace touched a protected path such as `.claude/settings.json` before a resume);
- `GATE_FAILED`: a gate failed, the change touched a protected path or the spec, or the diff did not apply;
- `REVIEW_FAILED`: deterministic review found a problem (empty change, path outside `allowed_paths`);
- `BUDGET_EXHAUSTED`: a model-call, token, child, retry or provider usage limit was reached (requeue);
- `TIMED_OUT`: the wall-time limit or a gate timeout was reached (final; submit again);
- `CONFLICT`: the candidate does not merge cleanly into the base;
- `CANCELLED`;
- `ORPHANED`: the worker was on another host or its process tree survived; an operator decides.

## Recovery
- **Controller crashed.** Its lease expires after five minutes. The next `tick` or `run` attempts local cleanup. Successful recovery requeues the run for resume. A remote worker or surviving process tree leaves it in `ORPHANED`.
- **Run stuck in ORPHANED with `tree_survived`.** Find processes with `PRESENCE_DEVCTL_RUN_ID=<run id>` in their environment, stop them, then `requeue`.
- **Usage limit reached.** The run is BUDGET_EXHAUSTED with `resets_at` in its events. `requeue` after the reset, or reroute with `--profile`.
- **Gates failed.** The run is GATE_FAILED with the exit codes in `result.gates`; the worker's own success claim is never used.

## What the controller records
Run state and every transition (`devctl.transition` in the audit ledger), events per run, usage per actor class (controller, worker parent, children, tools) with a cost grade, the raw worker log (redacted) under the run's artifact folder, and the candidate branch and commit.
