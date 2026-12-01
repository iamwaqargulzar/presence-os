# Independent Review — R0-005 Temporal Durable Workflow Foundation (PR #5)

Written 2026-11-25. Reviewer: independent Claude Code session (Claude Opus 5.5, `claude-opus-5-5`); it did not write the change.
Reviewed head: `b0eade9` on `feat/R0-005-temporal-foundation`, diff against `origin/feat/R0-002-ci-environments`.
Read: `AGENTS.md`, the R0-005 spec, `evidence/R0/R0-005/report.md`, ADR-0036, the workflow docs, the full diff and all of `apps/worker/presence_worker/`, plus R0-003's `tenancy.py` and ADR on `origin/feat/R0-003-postgres-rls` for the tenant-context hand-off.

## Gates run
`.env` from `.env.example`, passwords from `openssl rand -hex 24`, `PRESENCE_DB_PORT=15442`, `PRESENCE_TEMPORAL_PORT=15443`.

| Command | Result |
|---|---|
| `make check` | pass (worker unit tests: 7, including the replay test) |
| `make test-integration` | pass (8 worker integration tests, 44 s; Django integration tests pass) |
| `tools/gate_selftest.sh` | pass, including "scan-staged rejects a seeded credential" in this worktree |
| `make services-down` | done |

Extra checks:
- `docker compose ps`: `127.0.0.1:15442->5432`, `127.0.0.1:15443->7233`; nothing else published. The UI is off (`--headless`).
- The pulled Temporal image's repo digest is `sha256:b228dadf…41225`, matching `compose.yaml`. `temporalio==1.36.1` is pinned in `pyproject.toml` and `uv.lock`. The licences are recorded in ADR-0036 and the report.
- Every payload in `tests/histories/reference_v1.json` was decoded. All values are synthetic (`tenant-a`, `r50755406`, hashes); none is a secret.
- `.gitleaksignore` lists exactly the two reviewed `b8cc918` fingerprints, and the file is in `.github/protected-paths`.
- Replay-test mutation check (each mutation was reverted afterwards):

| Mutation in `workflows.py` | Replay test |
|---|---|
| Extra `workflow.sleep(1)` before `prepare_draft` | fails (good) |
| `datetime.now()` in the workflow | fails (sandbox, good) |
| Timeout removed from the human wait | **passes** (see M1) |
| Extra timer in the `timed_out` branch | **passes** (see M1) |

## Findings

### M1 — major — The replay test does not cover the human wait
`apps/worker/presence_worker/tests/histories/reference_v1.json` (events 1–3) and `tests/test_integration.py:175-188`.
- **What is wrong:** the only committed history comes from the approve test, which signals right after the start. The signal is recorded before the first workflow task, so `wait_condition` returns at once. No timer is started and none is cancelled.
- **Failure scenario:** someone edits the wait. They drop or change the timeout, add a timer to the timeout or reject path, or reorder commands after a late signal. `make test` stays green. Workflows already waiting in production (approvals wait up to 7 days) then hit non-determinism errors on the new worker. Two such mutations passed the replay test above. E-081 and the versioning policy rely on this test.
- **Suggested fix:** record more histories: the signal arriving after the wait has started (timer started, then cancelled), a timeout, a rejection and a cancel during the wait. Replay all of them. Have the test assert that the approve history contains `EVENT_TYPE_TIMER_STARTED`, so the history cannot silently drop back to the shortcut path.

### M2 — major — `tenant_scope` cannot take R0-003's `tenant_context()` as-is
`apps/worker/presence_worker/activities.py:44-58, 71-95` and `contracts.py:9-21`.
- **What is wrong:** the report says R0-003 "plugs in the transaction and `set_config` there" and that the interface does not change. But:
  - Both activities are `async def` and run on the worker's event loop. R0-003's `tenant_context(tenant_id: UUID)` is a synchronous `transaction.atomic` plus a cursor. Django raises `SynchronousOnlyOperation` when the ORM is used from a thread with a running event loop.
  - `TenantContext.tenant_id` is a free string matching `[A-Za-z0-9._-]{1,64}`, while R0-003 expects a UUID.
  - The synchronous file I/O in these async activities already blocks the event loop, which Temporal's Python guidance forbids.
- **Failure scenario:** R0-003 or R1-003 wires `tenant_context` into `tenant_scope` as the shortcut comment says. Every activity then fails at run time. Or a later author works around the error with `sync_to_async` and loses the per-transaction scoping. The current tests cannot catch this, because `tenant_scope` only logs.
- **Suggested fix:**
  - Make tenant-scoped activities plain `def` and give the `Worker` an `activity_executor` (a `ThreadPoolExecutor`), so each attempt runs on a thread where Django transactions work.
  - Type `tenant_id` as `uuid.UUID`, or validate it as a UUID now, to match R0-003.
  - Update the shortcut comment, the report and `how-to-write-a-workflow.md` to say so.

### M3 — major — The artifact store is shared across tenants, and `read_artifact` checks no tenant
`apps/worker/presence_worker/activities.py:27-40`; `contracts.py:24-27`.
- **What is wrong:** blobs live at `var/artifacts/blobs/<sha256>` for every tenant, and `ArtifactRef` carries no tenant. `read_artifact(ref)` returns any blob whose hash is known. Checkpoints and effects are tenant-scoped, but the content is not. The "Checkpoints" and "Payloads" conventions teach later tasks to copy this store.
- **Failure scenario (indirect resource access, AGENTS.md):** tenant B's workflow or activity input carries an `ArtifactRef` taken from tenant A, through a bug, a replayed input or a crafted start. The activity then reads A's draft under B's context. Deduplication across tenants also tells a caller whether another tenant already stored the same bytes.
- **Suggested fix:** key blobs by tenant (`blobs/<tenant_id>/<sha256>`) and make `put_artifact` and `read_artifact` take the `TenantContext`. Add a unit test: tenant B reading tenant A's reference fails. When the store moves to the object store or PostgreSQL (R0-009/R1), it keeps the tenant key, under RLS.

### m1 — minor — ADR number clash
`docs/adrs/ADR-0036-temporal-foundation.md`. `origin/feat/R0-003-postgres-rls` already has `docs/adrs/ADR-0036-postgres-roles-and-tenant-context.md`. Whichever branch merges second will have two ADR-0036s, and links will be ambiguous. Renumber this one (for example to ADR-0037) and update the report, the workflow docs, `DECISION_REGISTER.md`, `CHANGELOG.md` and the test docstring. Then run `tools/build_docs.py`.

### m2 — minor — `.` and `..` pass the safe-ID check and break path scoping
`contracts.py:6` and `activities.py:23-24`.
- **What is wrong:** `[A-Za-z0-9._-]{1,64}` accepts `..`. `_key_path("effects", ctx, k)` then resolves to `var/artifacts/<hash>`, and so does `_key_path("checkpoints", …)`, so checkpoints and effects share a directory.
- **Failure scenario:** tenant `..` with `request_key="apply"`. The checkpoint key `{wf_id}/apply` equals the effect's idempotency key, so `apply_effect` finds the file already there. It returns `first_time=False` and the effect is silently never applied. The report presents this regex as the path-safety control.
- **Suggested fix:** require a UUID (this also fixes part of M2), or reject IDs that start with `.`. Add `"."` and `".."` to `test_tenant_context_rejects_unsafe_ids`.

### m3 — minor — Workflow input carries the tenant, and nothing binds it to the caller or the workflow ID
`client.py:47-60` and `workflows.py:35-58`.
- **What already works:** the context fails closed when missing. It is a required field, validated, and a decode error fails the task.
- **What is missing:**
  - Any process that can reach the Temporal frontend can start a run with any `tenant_id` and signal any run. Temporal has no auth here, and inside the compose network port 7233 listens on all interfaces, so other containers can reach it.
  - The workflow does not check that `inp.ctx.tenant_id` matches the tenant segment of its own workflow ID.
  - `Decision.decided_by` is a string the caller claims, yet the guide says "Record who sent it".
- **Failure scenario:** a later start path builds `TenantContext` from request data instead of the authenticated session. Activities then act for the named tenant with no second check.
- **Suggested fix:**
  - In the workflow, assert that `workflow.info().workflow_id` has the form `{kind}/{inp.ctx.tenant_id}/…`.
  - Document that `start_*` helpers are the trust boundary and must derive `ctx` from the authenticated server-side session.
  - Say that `decided_by` is unverified until the Action Broker checks it.
  - Note mTLS or namespace authorization for R0-009.

### m4 — minor — The checkpoint marker is written non-atomically, and retries are unbounded
`activities.py:76-79` and `workflows.py:37-42`.
- **What is wrong:** `marker.write_text(...)` can leave truncated JSON if the worker dies mid-write. `prepare_draft` has no `retry_policy`, so the default applies: unlimited attempts.
- **Failure scenario:** every later attempt fails in `json.loads` and retries forever. The workflow is stuck and the logs fill up.
- **Suggested fix:**
  - Write the marker with tmp-plus-`replace`, as `put_artifact` already does.
  - Give `prepare_draft` an explicit retry policy with `maximum_attempts`, and mark decode errors non-retryable, as the guide's "timeout and a retry policy" rule says.

### m5 — minor — The real activities do not heartbeat, and the cancel test uses a substitute
`workflows.py:51-57` and `tests/test_integration.py:214-236`.
- **What is wrong:** `apply_effect` uses `WAIT_CANCELLATION_COMPLETED` but never heartbeats, so a cancel cannot reach it until it finishes. The test proves cancellation only for a heartbeating stand-in. Neither activity sets a `heartbeat_timeout`.
- **Failure scenario:** once `prepare_draft` becomes a real model call, a worker killed mid-stage is detected only after `start_to_close` (5 min).
- **Suggested fix:** when an activity can run long, heartbeat in it and set a `heartbeat_timeout`. Say in the guide that the cancel test must use the real activity once it can block.

### m6 — minor — `revalidate()` fails open
`activities.py:61-63`. It is documented as a shortcut until R1-003, and the reference effect is harmless. But the guide tells later tasks to call it "before any external side effect", and today it allows every action.
- **Failure scenario:** a workflow added before R1-003 copies the pattern and performs a real side effect with no authority check.
- **Suggested fix:** allow only `"reference.apply"` and raise for any other action, so copied code fails closed until the Action Broker lands.

### n1 — nit — The recorded history includes the developer's hostname
`tests/histories/reference_v1.json` holds the worker identity `949532@pop-os` in a public repository. Set `identity="test-worker"` on test workers before re-recording (M1 needs a re-record anyway).

### n2 — nit — The retry test does not change workers
`tests/test_integration.py:238-253` retries on the same in-process worker. The test is still valid, because the context comes from the input. The report's wording "after a retry on another worker" claims slightly more than the test shows.

## Checklist summary
| Area | Result |
|---|---|
| Determinism | No wall clock, randomness or I/O in workflow code; the sandbox and replay catch obvious changes. Replay coverage of the wait is missing (M1). |
| Idempotency | Workflow ID policy and the effect record with `O_EXCL` are correct. Edge cases: m2, m4. |
| Large payloads | 64 KiB codec on client and worker; the history-size test passes; references only. |
| Tenant context | Typed, required and fails closed when missing. Not bound to the caller (m3), not UUID-compatible with R0-003, and async activities cannot host the DB scope (M2). The artifact store is not tenant-scoped (M3). |
| Exposure | 127.0.0.1 only; UI off; verified. |
| Secrets | None in inputs, history or logs (history decoded). |
| Dependencies and pins | Image pinned by digest (verified), SDK pinned and its cooldown explained, licences recorded. |
| Tests | Deterministic and passed on first run. Integration tests use real one- or two-second timeouts and take about 45 s; no flakiness seen in one run. |
| Allowlist | Exactly the two reviewed fingerprints; protected path. |

## Verdict
**Changes requested.** No blockers. Three major findings (M1 replay coverage of the human wait, M2 async activities incompatible with R0-003's tenant context, M3 cross-tenant artifact store) should be fixed before merge, because later workflows will copy these conventions. All gates pass. The minor findings and nits can be fixed in the same repair pass. m1 (the ADR-0036 clash) must be settled before whichever of R0-003 and R0-005 merges second.

