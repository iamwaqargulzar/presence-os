# Development Controller Runbook

> R0-011 / R0-012, 2026-12-22. Decisions: [ADR-0040](../adrs/ADR-0040-in-repo-development-controller.md), [ADR-0041](../adrs/ADR-0041-separate-sandbox-users-and-root-launcher.md), [ADR-0042](../adrs/ADR-0042-egress-proxy-api-key-injection.md), [ADR-0043](../adrs/ADR-0043-harness-login-isolation-and-residual-risk.md), [ADR-0044](../adrs/ADR-0044-in-house-egress-proxy.md). Code: `apps/core/presence_core/devctl/`, `infra/devsandbox/`.

The development controller turns one task contract into one verified candidate branch. It runs on the Worker VM only, spends no LLM tokens itself, and never merges: the candidate becomes a pull request that the owner reviews.

## Before the first real run
1. Check the pinned harness versions in `apps/core/presence_core/ai/registry_seed.json` against the Worker VM: `claude --version` and `prime-agent --version`. A mismatch makes the startup handshake refuse the run (on 2026-12-02 the seed pins Claude Code 2.1.331 while 2.1.332 is installed on the development machine). Change the seed, not the check.
2. For Prime, start `prime-agent --mode rpc` once by hand and compare its first lines with [prime-worker-adapter.md](../ai/prime-worker-adapter.md#implementation-status-r0-011-2026-12-02).
3. Set `PRESENCE_DEVCTL_REPO` (the repository the controller works on) and `PRESENCE_DEVCTL_WORK_ROOT` (where run worktrees go; default `/var/lib/presence-devctl/runs`). Gate commands come from `PRESENCE_DEVCTL["gate_policies"]` in settings, never from a worker.
4. The Worker VM has no production secrets and no management-LAN access (R0-009). Apply [dev-sandbox.md](../runbooks/dev-sandbox.md) (`infra/devsandbox/install.sh`) so every worker and gate runs inside a verified `runsc` container (`dev-worker@1`, gate policy `r0-default@2`).

## Harness and credential class
Checked at `submit`, before the launch, in the adapter and again in `run-sandbox`. Any other pair is refused with `harness_credential_mismatch`.

| Harness | `API` | `OPERATOR_SUBSCRIPTION` |
|---|---|---|
| Claude Code | yes; `apiKeySource` must be `ANTHROPIC_API_KEY` or `apiKeyHelper` | yes; `apiKeySource` must be `none` |
| Prime Agent | yes | no |

## Commands
All commands are `uv run python apps/core/manage.py devctl <action>`.

| Action | What it does |
|---|---|
| `ready` | Lists tasks whose `depends_on` tasks are done. |
| `submit --task R0-0xx --profile <execution profile> --started-by operator:<you> --allowed-path <glob> [--allowed-path <glob>]…` | Pins the spec hash and start commit and creates the run in READY. Prints the run ID. A `schedule:` starter is refused for subscription profiles. |
| `approve <run> --operator <you>` | Records an approval (12 hours) for this run and its current profile. Needed before a run on an `OPERATOR_SUBSCRIPTION` profile can launch; a reroute needs a new one. Run it yourself at a terminal; it asks for the owner's database password (`presence_migrator`) with a hidden prompt, so leave `PRESENCE_DB_MIGRATOR_PASSWORD` unset and the password never sits in the process environment. It refuses without a terminal or inside a development run. `run` and `tick` refuse while `PRESENCE_DB_MIGRATOR_PASSWORD` is set. |
| `run <run>` | Drives the run until it settles: lease, worktree, worker, verification, review, candidate branch. Prints the final state. Use this, not `tick`, for a real run: the worker lives only as long as this process, which stays until the run settles and stops the worker if it is interrupted. |
| `tick` | Steps every unsettled run once and recovers runs whose controller has gone (expired lease). It does not launch workers: only the process that holds a run's lease may, and each `tick` is a new process. |
| `show <run>` | Prints the run report (`contracts/schemas/development-run.schema.json`). |
| `cancel <run> --operator <you>` | Asks the controller to stop the run. The controller driving it kills the whole process tree, releases the lease and removes the worktrees. |
| `requeue <run> --operator <you> [--profile <other>]` | Puts a BUDGET_EXHAUSTED, BLOCKED or ORPHANED run back in READY. The same profile resumes the same session; another profile starts a fresh session in the same workspace. |
| `cleanup` | Recovers expired leases, stops orphaned processes and containers (`run-sandbox list`/`stop`), cleans finished worktrees, and prunes run artifacts past their 90-day `retain_until` retention window. |

The HTTP endpoints under `/api/dev/runs` answer 403 until R0-004 adds operator sign-in. There is no approve endpoint.

## States
`READY → LEASED → WORKSPACE_READY → WORKER_RUNNING → VERIFYING → REVIEWING → INTEGRATING → MERGE_CANDIDATE`. `STAGING_READY` is reserved for the release step. Other ends, with `state_reason` saying why:
- `BLOCKED`: approval missing or expired, the spec changed after pinning, the sandbox could not be verified, or a stored launch value was refused (`invalid_credential_class`, `credential_class_mismatch`, `invalid_model`, `invalid_reasoning`, `invalid_session_id`, `invalid_allowed_tools`, `invalid_limits`, `harness_credential_mismatch`, `legacy_session_state_invalid`), or git could not read the repository before a workspace existed (`git_inspection_failed`), or another run of the same task may still have a worker (`task_teardown_pending`): requeue or cancel that run on its own host first, then requeue this one;
- `WORKER_FAILED`: the handshake refused the worker, the worker crashed, or `resume_refused:protected_path_modified` (the workspace touched a protected path such as `.claude/settings.json` before a resume, whether or not git ignores it) or `resume_refused:persistent_state_tampered` (the persistent `claude-state` directory held anything but session data; the entries are removed and named in `result.persistent_state_unexpected`), or `git_inspection_failed` before the launch;
- `GATE_FAILED`: a gate failed, the change touched a protected path or the spec, the diff did not apply, the pinned gate policy is gone (`unknown_gate_policy`) or has another revision (`gate_policy_revision_mismatch`), or git could not read the workspace the worker left (`git_inspection_failed`; the log names the run and state, never git's own text);
- `REVIEW_FAILED`: deterministic review found a problem (empty change, path outside `allowed_paths`), or `git_inspection_failed`;
- `BUDGET_EXHAUSTED`: a model-call, token, tool-call, cost, child, retry or provider usage limit was reached (requeue). Cumulative budgets are inclusive (`>=`) and count all attempts of the run (structural child caps `children` and `child_depth` remain exclusive `>` per ADR-0033; `children` counts the children alive at the same time, not all that ever ran), so a requeue after `limit:usd` stops again without starting a worker. `limit:usage_unknown` means an earlier attempt's spending cannot be read, for example an API attempt that ended before the harness reported its cost, or a controller that died before the first usage checkpoint: submit a new run;
- `TIMED_OUT`: the wall-time limit or a gate timeout was reached (final; submit again);
- `CONFLICT`: the candidate does not merge cleanly into the base, or `git_inspection_failed` while integrating;
- `CANCELLED`;
- `ORPHANED`: the worker was on another host or its process tree survived; an operator decides. After a requeue the run launches only on the original host, once that host has confirmed the old worker is gone.

`WORKSPACE_READY` with `worker_capacity_full` is waiting: two workers already run (ADR-0033). A worker whose teardown nobody has confirmed still counts, so an ORPHANED run holds a place until it is requeued and stopped, or cancelled. `run` returns; start it again when one has finished. If the first `run` process has exited, its lease must expire first (five minutes).

## Recovery
- **Controller crashed.** Its lease expires after five minutes. The next `tick` or `run` takes over the lease, stops the launch attempt that the run records and resumes the same session; no second worker starts. Usage was saved while the worker ran, so the resumed session gets only the remaining budget. During verification, review or integration the next controller on the same host stops the old gate and repeats that step from the workspace. Each verification has a worktree of its own, `verify-<uuid>`; all of them are removed when the run ends.
- **Controller lost its lease** (paused for longer than five minutes). It stops its own launch, identified by `PRESENCE_DEVCTL_LAUNCH_ATTEMPT_ID` (containers carry the same attempt in their name and label), and leaves the run to whoever holds the lease.
- **Run stuck in ORPHANED with `tree_survived`.** Find processes with `PRESENCE_DEVCTL_RUN_ID=<run id>` in their environment, stop them, then `requeue`.
- **Run started before 2026-12-23.** Its stored session is kept on the first resume and audited as `devctl.legacy_session_adopted`. Files in `claude-state` that are not session data move to `claude-state-quarantine`. `legacy_session_state_invalid` means the directory is missing or is a link: submit a new run. A launch stored without a mark of how it ended counts as a possibly running worker, and holds a place, until the run is requeued or cancelled on its own host; without stored usage the run then ends with `limit:usage_unknown`.
- **Usage limit reached.** The run is BUDGET_EXHAUSTED with `resets_at` in its events. `requeue` after the reset, or reroute with `--profile`.
- **Gates failed.** The run is GATE_FAILED with the exit codes in `result.gates`; the worker's own success claim is never used.

## What the controller records
Run state and every transition (`devctl.transition` in the audit ledger), events per run, usage per actor class (controller, worker parent, children, tools) with a cost grade, the raw worker log and scrubbed session artifacts under the run's artifact folder (90-day retention), `sandbox-evidence.json`, `provenance.json` (`contracts/schemas/run-provenance.schema.json`, hash audited as `devctl.provenance_written`), and the candidate branch and commit.

## Release verification note (PR #10 finding N2)
The PostgreSQL trigger on `DevelopmentRun` checks only the **shape** of `result.gates` when entering `MERGE_CANDIDATE`, not where those exit codes came from: a compromised runtime database role could still walk valid state transitions with a forged `result` payload. Therefore `MERGE_CANDIDATE` is never sufficient release evidence on its own—`R0-010` and the Release Controller **must re-run the gate policy independently on the candidate commit** (and CI on the pull request must pass) before merging or promoting.
