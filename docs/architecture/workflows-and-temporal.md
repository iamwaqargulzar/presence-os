# Durable Workflows and Temporal

Current as of 2026-11-25. Concrete conventions added by R0-005 ([ADR-0037](../adrs/ADR-0037-temporal-foundation.md)); how-to: [How to write a workflow](how-to-write-a-workflow.md).

## Principle

Agents do bounded work. Temporal (or the durable workflow layer) owns long waits, retries, schedules and recoverability.

Use workflows for:
- approvals/waits;
- scheduled publication;
- domain verification;
- multi-stage research;
- onboarding;
- campaigns;
- long-running connection repair;
- deployment;
- offboarding;
- human-in-the-loop tasks.

## Workflow design

- Activity/tool calls must be idempotent.
- Checkpoint meaningful expensive stages.
- Retry from the failed stage, not from the beginning.
- Store large model/tool/research/media payloads in object storage/Postgres; workflow history carries artifact references.
- Use deterministic workflow code.
- Give long-lived workflows explicit versioning/upgrade policy.
- Support cancellation/revocation.
- Revalidate authorization and entitlements before delayed side effects.

## Conventions (R0-005)

| Topic | Rule |
|---|---|
| Code | `apps/worker/presence_worker`: `workflows.py` (deterministic, never imports activities), `activities.py`, `contracts.py`, `client.py`. |
| Task queue | `presence-default` until a workload needs its own queue. |
| Workflow ID | `{kind}/{tenant_id}/{business_key}`; repeated start returns the existing run; a finished ID cannot be reused. |
| Context | Every input carries `TenantContext` (tenant UUID, profile, trace ID). Activities take the tenant from their input, never from the worker, so a retry on another worker keeps the same tenant. The workflow fails unless its ID was built for that tenant. Start helpers are the trust boundary: they build the context from the authenticated server-side session, never from request data. Temporal has no caller authentication yet; mTLS or namespace authorization comes with R0-009. |
| Activities | Tenant-scoped activities are plain `def` and run on the worker's thread pool (`activity_executor`), so the synchronous tenant transaction from R0-003's `tenant_context()` can wrap them. |
| Logs | Each activity logs workflow ID, run ID, activity, attempt, tenant, profile and trace ID. |
| Payloads | One payload at most 64 KiB, enforced by the shared data converter. Larger data goes to the artifact store; history carries `ArtifactRef` (sha256, size). The store is keyed by tenant, and `read_artifact(ctx, ref)` finds only that tenant's blobs. |
| Idempotency | A side effect uses a key derived from the workflow ID (for example `{workflow_id}/apply`) and records it once. |
| Checkpoints | An expensive stage stores its result and a marker keyed by tenant and workflow ID, written atomically; a retry returns the stored reference, and an unreadable marker fails without retrying. |
| Human waits | `wait_condition` with a timeout; the first decision wins; a signal carries no authority (ADR-0003), and `decided_by` is unverified until the Action Broker (R1-003) checks it; authority is rechecked before the side effect, and `revalidate()` refuses any action not on its allowlist. |
| Cancellation | Workflows let cancellation propagate; activities that must clean up use `WAIT_CANCELLATION_COMPLETED`. An activity that can run long heartbeats and sets a `heartbeat_timeout`; its cancel test then uses the real activity, not a stand-in. |
| Local service | `compose.yaml` runs the Temporal development server on `127.0.0.1` only. Production: newest stable server with its own PostgreSQL database (ADR-0033, R0-009). |

## Versioning and worker deployment

A running workflow is replayed by whatever worker picks it up, so workflow code must stay compatible with histories already recorded.

1. A change that does not alter the order or kind of commands (activities, timers, signals awaited) may ship directly.
2. A change that alters them must use `workflow.patched("<change-id>")` around the new path, or ship as a new workflow type (`Reference` → `ReferenceV2`) while the old type drains. Remove a patch only after no run that started before it remains.
3. Every workflow has recorded histories in `apps/worker/presence_worker/tests/histories/`, one per path through each wait (the reference has approve, reject, timeout and cancel, each entering the timed wait). The replay test must pass before a worker is deployed (E-081). A new incompatible version adds a new history file; old files stay until their runs are gone.
4. Deploy: start new workers, check they poll, then stop old workers with a graceful shutdown. Roll back by redeploying the previous worker image; histories created by the new version must still replay on it, which rule 2 guarantees.
5. Temporal Worker Versioning (build IDs) is a capability to adopt when deployments need it, not a reason to deploy Kubernetes early. Rollout automation is out of scope for R0.

## Outbox design (not built yet)

Business code that must both change tenant data and start a workflow or publish an event writes an `outbox` row in the same database transaction. Columns: `id`, `tenant_id` (RLS, R0-003), `kind`, `payload` (small JSON, references only), `idempotency_key` (unique per tenant), `created_at`, `dispatched_at`. A dispatcher reads undispatched rows with `FOR UPDATE SKIP LOCKED`, starts the workflow using the idempotency key as business key (so a repeated dispatch returns the same run) and sets `dispatched_at`. The table is built by the first task that needs it, after R0-003, because it must be under row-level security.

## Eventing

Start with transaction outbox + internal event handling where needed. Do not introduce Kafka until event volume/independent consumers justify it.
