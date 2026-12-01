# Implementation Report — R0-005 Temporal Durable Workflow Foundation

Written 2026-11-25. Spec: [R0-005](../../../specs/R0/R0-005-temporal-foundation.md). Decisions: [ADR-0037](../../../docs/adrs/ADR-0037-temporal-foundation.md).

- Starting commit: `1f5d8a4` (docs(R0-002): record public repository and branch protection on main), on branch `feat/R0-002-ci-environments`.
- Resulting commit: the head of branch `feat/R0-005-temporal-foundation`. It contains this report, so it cannot name its own hash.
- Execution profile: autonomous side session started by the operator's coordinating session; operator away. No controller yet (R0-011).
- Harness: Claude Code, desktop app. Model: Claude Opus 5.5 (`claude-opus-5-5`). Reasoning: default for the session.
- Task/spec hash: sha256 `25be7fc4987814afb96b70652643026e0fc26cd628d7cedad88f2eab018ced95` of `specs/R0/R0-005-temporal-foundation.md`.
- Changed files: `apps/worker/presence_worker/` (new), `apps/worker/README.md`, `compose.yaml`, `Makefile`, `pyproject.toml`, `uv.lock`, `.env.example`, `.gitignore`, docs listed below.
- Migrations: none. The development server keeps history in memory.
- Rollback: revert the branch; `docker compose rm -sf temporal`. No business data.

## Versions (checked against official sources on 2026-11-25)
Sources: PyPI JSON API, GitHub releases of `temporalio/temporal`, `temporalio/cli` and `temporalio/sdk-python`, Docker Hub.

| Item | Pinned | Rule applied |
|---|---|---|
| `temporalio` (Python SDK) | 1.36.1 | 1.37.0 released 2026-11-24, under one day old: cooldown (ADR-0034). abi3 wheels work on Python 3.15.2. |
| Temporal CLI image (dev server) | `temporalio/temporal:1.10.1`, digest `sha256:b228dadf…41225` | newest CLI release (2026-11-13). |
| Temporal server (production) | not deployed here | newest stable is v1.32.2 (2026-11-02); R0-009 deploys it with PostgreSQL. |

## Dependencies (review)
`uv audit` reports no known vulnerabilities across 25 packages on 2026-11-25. No duplication: there is no other workflow engine or protobuf library in the repository.

| Dependency | Licence | Maintenance | Why needed / duplication |
|---|---|---|---|
| temporalio 1.36.1 | MIT | official Temporal SDK; frequent releases (latest 2026-11-24) | workflow engine client and worker (ADR-0005, ADR-0033) |
| nexus-rpc 1.5.0 (transitive) | MIT | Temporal project | required by the SDK |
| protobuf 7.36.2 (transitive) | BSD-3-Clause | Google | wire format used by the SDK |
| types-protobuf (transitive) | Apache-2.0 | typeshed | type stubs |
| typing-extensions 4.16.0 (transitive) | PSF-2.0 | Python core developers | typing backports |
| Temporal CLI container (not a package) | MIT | Temporal project | development and CI server only |

## Tests
- `make check` passes: format, lint, mypy strict (now includes `apps/worker`), Django and web tests, and 12 worker unit tests: one effect per idempotency key, checkpointed stage not recomputed, tenants do not share effect records, tenant B cannot read tenant A's artifact reference, an unreadable checkpoint fails without retry, `revalidate()` refuses unknown actions, oversized payload rejected, unsafe IDs (including `.`, `..` and a non-UUID tenant) rejected, workflow module does not import activities, **replay of four committed histories** (`tests/histories/reference_v1_{approve,reject,timeout,cancel}.json`), a check that each history entered the timed wait (`EVENT_TYPE_TIMER_STARTED`; approve also has the timer cancelled, timeout has it fired), and a check that the histories carry only the fixed test identities.
- `make test-integration` passes (9 worker integration tests against the compose server, about 45 s): approve with the signal sent after the wait has started (history under 64 KiB while the draft is above it, history replays), duplicate start returns the same run then a rejection, human-wait timeout, cancel during the human wait (each of these four replays its history and records it with `PRESENCE_RECORD_HISTORY=1`), a workflow whose ID names another tenant fails with `TenantMismatch`, cancel during the activity (activity sees the cancel and cleans up), retry keeps the same tenant context (attempts 1 and 2 on the same worker both see the workflow's tenant; the context comes from the input, so a different worker would see the same), oversized start rejected, worker killed and restarted.
- **Recovery test for R0-010** (`test_killed_worker_resumes_without_repeating_checkpoint`): a worker process (`python -m presence_worker`) completed `prepare_draft`, then was killed with SIGKILL while the workflow waited for a human decision. A new worker process started, the decision was signalled, and the workflow completed. History shows `prepare_draft` and `apply_effect` each scheduled exactly once. Result: pass, 2026-11-25; again on 2026-12-01 after the review repair.
- Review repair, 2026-12-01: `make check`, `make test-integration`, `make scan-secrets` and `tools/gate_selftest.sh` pass (ports 15452 and 15453; `make services-down` afterwards). Replay mutation check: removing the wait's timeout, adding a timer on the timeout path, on the reject path, or before the effect each makes the replay test fail. `tools/ci_run.py` was not rerun after the repair.
- Earlier: `python3 tools/ci_run.py`, `make scan-secrets` and `tools/gate_selftest.sh`: pass, apart from the protected-paths stage, which needs the owner's label. The first run of this task hit a worktree gap: `make scan-staged` scanned 0 commits and exited 0, so the pre-commit hook ran on every commit but checked nothing. The R0-002 fix (f208a1c, mounting the shared `.git` directory) was merged into this branch, and the self-test now rejects a seeded credential here too.

## Security checks
- Temporal binds only to `127.0.0.1` (`PRESENCE_TEMPORAL_PORT`, default 17233); the web UI is off.
- Payloads above 64 KiB are rejected by the shared codec; the integration test checks that a larger draft stays out of history.
- Signals carry no authority: the decision is recorded and `revalidate()` runs before the effect (ADR-0003).
- `TenantContext.tenant_id` is a `UUID`, matching R0-003's `tenant_context(UUID)`; profile and trace IDs match `[A-Za-z0-9._-]`, 1 to 64 characters, with no leading dot, so `.` and `..` are rejected.
- Artifact blobs are stored per tenant (`blobs/<tenant_id>/<sha256>`); `put_artifact` and `read_artifact` take the `TenantContext`, so a reference from another tenant finds nothing.
- The workflow fails (`TenantMismatch`) unless its ID was built for the input tenant. `start_*` helpers are the trust boundary and must build the context from the authenticated session; `Decision.decided_by` is unverified until R1-003; Temporal caller authentication (mTLS or namespace authorization) is for R0-009.
- No secret in source, history or fixtures. After the R0-002 fix, `make scan-secrets` flagged two `generic-api-key` matches in commit b8cc918, lines 22 and 132 of `tests/histories/reference_v1.json`. Both are base64 Temporal payloads that decode to a synthetic `request_key` (a uuid4 hex the integration test generated), not a credential. c6e7c94 had already re-recorded the history with a short, low-entropy key. Because b8cc918 stays in branch history, `.gitleaksignore` lists exactly those two fingerprints with the reason. The gitleaks rules are unchanged, and `.gitleaksignore` is now in `.github/protected-paths`.
- The SDK time-skipping server is not used because it downloads an unpinned binary (ADR-0037).

## Acceptance criteria
| Criterion | Evidence |
|---|---|
| workflow/activity packages separated | `workflows.py` calls activities by name; unit test checks it imports no activity code |
| deterministic workflow test | replay unit test on four committed histories covering the timed human wait; integration tests replay fresh histories |
| idempotent activity example | `apply_effect` with key `{workflow_id}/apply`; unit test |
| cancellation | two integration tests (during wait, during activity) |
| checkpoint/artifact-reference pattern | `prepare_draft` stores the draft by sha256 and returns `ArtifactRef`; unit and restart tests |
| versioning/deployment policy documented | `docs/architecture/workflows-and-temporal.md` |
| large payload not stored in history | codec limit, unit and integration tests |
| worker killed mid-workflow resumes (R0-010) | recovery test above |
| tenant context matches after retry | integration retry test |

## Cost/resource budget
Development server baseline on 2026-11-25, idle after the test run: about 134 MiB memory (`docker stats`), image 180 MB, no volume (history in memory). Production with PostgreSQL will need more; R0-009 should measure there.

## Reviewer
Independent review on 2026-11-25: [independent-review.md](independent-review.md), changes requested (M1–M3, m1–m6, n1–n2). Repaired on 2026-12-01:

| Finding | Fix |
|---|---|
| M1 replay misses the wait | four histories (approve after the wait started, reject, timeout, cancel during the wait); unit test asserts `TIMER_STARTED` in each |
| M2 async activities vs R0-003 | tenant-scoped activities are plain `def` on a `ThreadPoolExecutor` (`build_worker`); `tenant_id` is a `UUID` |
| M3 shared artifact store | blobs keyed by tenant; `put_artifact`/`read_artifact` take `ctx`; cross-tenant read test |
| m1 ADR clash | renumbered to ADR-0037 |
| m2 `.` and `..` | tenant is a UUID; other IDs reject a leading dot; tests added |
| m3 tenant not bound | workflow checks its ID against the input tenant; trust boundary, `decided_by` and R0-009 auth documented |
| m4 marker and retries | atomic marker write; `prepare_draft` retry policy with `maximum_attempts=5`; unreadable marker is non-retryable |
| m5 heartbeats | follow-up (below); rule added to the guide |
| m6 `revalidate()` fails open | allowlist of `reference.apply` only; anything else is refused, non-retryable |
| n1 hostname in history | test client and worker use fixed identities; unit test checks |
| n2 retry wording | wording fixed |

The owner should review the pull request; it touches protected paths (`compose.yaml`, `Makefile`, `.github/protected-paths`, `.gitleaksignore`), which need the owner's label.

## Cost/tokens/cache
Not measured; the desktop session does not expose usage. No paid service used.

## Shortcuts (marked `shortcut:` in code)
- `tenant_scope()` only logs the tenant. R0-003 is merged (2026-12-01), but wiring `presence_core.tenancy` into the worker is not small: the worker has no Django setup, no activity touches the database yet (the artifact store is files), and the server-free unit tests would then need PostgreSQL. Follow-up for the first activity that uses tenant tables: call `django.setup()` in `presence_worker.__main__`, and in `tenant_scope()` call `reset_tenant_setting()` (requested by the R0-003 reviewer) and wrap the `yield` in `with tenant_context(ctx.tenant_id):`. Activities are already synchronous and on a thread pool, and `tenant_id` is a `UUID`, so the interface does not change.
- `revalidate()` allows only `reference.apply` until the Action Broker (R1-003).
- Artifacts and effect records are local files under `var/`; object store and PostgreSQL in R0-009/R1.
- Worker logs are plain text with the correlation fields; JSON logs and OpenTelemetry in R0-006.
- Outbox: design only (in the workflows doc); R0-003's row-level security now exists, and the table is built by the first task that needs it.

## Known limitations
- Metrics from the spec's Observability section (queue backlog, failures and retries, workflow duration) and spans are not built; R0-006 owns telemetry.
- Follow-up (review m5): the real activities do not heartbeat and set no `heartbeat_timeout`, and the cancel-during-activity test uses a heartbeating stand-in. Add both when an activity can run long (for example a real model call in `prepare_draft`).
- `temporalio` 1.37.0 was skipped for the cooldown; upgrade in a later change.
- Integration tests use real one- or two-second timeouts and take about 45 s.
- Fixed: `make scan-staged` silently passed inside Git worktrees. The R0-002 fix f208a1c is merged here (see Tests).

## Docs updated
`docs/architecture/workflows-and-temporal.md`, new `docs/architecture/how-to-write-a-workflow.md`, `apps/worker/README.md`, `docs/DECISION_REGISTER.md`, `CHANGELOG.md`, ADR-0037; compiled exports rebuilt with `tools/build_docs.py`.
