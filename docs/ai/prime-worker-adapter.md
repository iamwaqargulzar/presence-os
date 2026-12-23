# PrimeWorkerAdapter Contract

> Initial worker adapter contract — 2026-08-10.

## Purpose

Control Prime Agent as a replaceable development worker without making OpenHands or Presence depend on Prime's TUI.

Preferred transport: `prime-agent --mode rpc` with JSONL event stream. JSON mode may be used for one-shot observation. CLI process commands may manage daemon-backed sessions as a recovery/operator path.

## Required adapter operations

- `capabilities()`
- `start(run_spec)`
- `resume(session_id)`
- `send(message, mode=steer|follow_up)`
- `get_state()`
- `stream_events()`
- `get_usage()`
- `get_children()`
- `abort_current()`
- `stop_tree()`
- `collect_changed_files()`
- `collect_session_artifacts()`
- `terminate()`

## Startup handshake

Before assigning work, verify:
- exact Prime version;
- requested provider/model observed;
- reasoning/effort setting observed;
- session directory is isolated;
- current working directory is expected worktree;
- context files are the expected project controls;
- allowed tool/extension/skill set;
- autonomous limits;
- no stale retained child agents/schedules/heartbeats from another run.

Fail closed if version/capability does not match the run spec.

## Event normalization

Normalize Prime events into Presence development events:
- RUN_STARTED
- TURN_STARTED / TURN_FINISHED
- MODEL_MESSAGE
- TOOL_STARTED / TOOL_FINISHED
- COMPACTION_STARTED / FINISHED
- RETRY_STARTED / FINISHED
- CHILD_CREATED / CHILD_FINISHED
- USAGE_SNAPSHOT
- WORKER_IDLE
- WORKER_FAILED
- RUN_FINISHED

Keep raw sanitized event artifacts for debugging, but business logic consumes normalized events.

## Leases and duplicate prevention

Each task run has a unique immutable `development_run_id`. Controller holds a renewable lease for the task/worktree. A disconnected controller must recover the existing session by run metadata rather than blindly launching a duplicate.

Prime session ID and process group ID are recorded. `stop_tree()` must stop root + retained children + run-owned schedules/heartbeats and verify termination.

## Usage

Do not rely solely on TUI totals. Parse persisted session/event usage when available. Record parent and child usage separately and preserve provenance grade. Never replace unavailable values with zero.

## Security

- no production credentials/environment;
- restricted egress;
- dedicated untrusted worker environment;
- session/log redaction;
- no unrestricted management-network access;
- no unreviewed Prime packages/extensions/skills;
- no self-refinement for a pinned qualified profile.

## Result contract

A Prime response saying “done” is not success. Adapter returns worker status; controller independently verifies repository diff and configured gates before declaring task completion.

## Implementation status (R0-011, 2026-12-02)

`PrimeWorkerAdapter` in `apps/core/presence_core/devctl/adapters.py`, beside `ClaudeCodeWorkerAdapter` (the primary worker). Both share one process adapter: own process group, run marker in the environment, allow-listed environment, redacted raw log, `stop_tree` that verifies no process survives.

Documented here versus what the code assumes. Nothing below has been observed on a real Prime run yet; it was tested only against the fake harness.

| Topic | This contract | Adapter today |
|---|---|---|
| Launch | `--mode rpc` | `prime-agent --mode rpc --model … --thinking … --session-dir … --no-self-refine --session-id …` (or `--resume …`) |
| Handshake | version, model, reasoning, session dir, cwd, context files, tools, limits, stale children | first message `{"type":"ready"}` with version, model, thinking, cwd, session_dir, session_id, children; context files, tools and limits are not reported, so they are not checked |
| Events | normalised set | `turn_start/end`, `message_end` (usage), `tool_execution_start/end`, `auto_compaction_*`, `auto_retry_*`, `child_start/end` (the end names the child in `child` or `id`), `limit`, `error`, `agent_end`; names are assumed |
| Usage | per actor | parent and each child separately; tokens grade B, cost grade C, and grade X for a metric once a usage report lacks a required value. A child's cost is added to the parent's |
| Credential | API profiles only (`HARNESS_CREDENTIALS`); a credential source reported in the handshake must be `API` |
| Self-refinement | disabled for pinned profiles | `--no-self-refine` always passed |

Before the first real run: start `prime-agent --mode rpc` once by hand on the Worker VM, compare its first lines with the table, and correct the adapter and this table.
