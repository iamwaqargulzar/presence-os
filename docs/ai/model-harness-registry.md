# Model, Harness, Controller and Execution Profile Registry

> **Presence OS engineering source of truth**
>
> Baseline date: **2026-08-10**.

## Key abstractions

`ExecutionProfile = Model × Harness × ReasoningConfiguration × ContextStrategy`

For autonomous development:

`DevelopmentRunProfile = DevelopmentController × ExecutionProfile × SandboxProfile × GatePolicy`

Controller and harness are deliberately separate. OpenHands may be the project-control runtime while Prime is the worker harness.

## Current initial status

### Development controller
- **OpenHands-backed controller — CANARY/SELECTED** for R0. Validate overhead/recovery on real R0 tasks, not a new synthetic campaign.
- Direct Presence controller → Prime RPC remains fallback so OpenHands is not a single point of project progress.

### Worker harnesses
- **Prime Agent — ACTIVE_CHAMPION** for general implementation based on the 2026-08-08 controlled Presence benchmark (single-trial evidence, not a permanent monopoly).
- Codex — retained OpenAI-native/reference fallback.
- Oh My Pi — retained challenger/fallback; previous run invalid due operator instrumentation.
- OpenCode — retained challenger/fallback; previous run insufficient.
- ReasoniX — retained DeepSeek specialist/orchestrator candidate; strict single-agent run was disqualified due worker activity.

- **Claude Code through the Claude Agent SDK — CANDIDATE** (ADR-0030). Runs the official harness on the Worker VM with the operator's subscription, for operator-started or approved runs only. Whether it replaces Prime as primary worker is an open decision.

### Models
- A frontier profile for planning, architecture, security-sensitive work and review.
- A low-cost API profile (intended: DeepSeek) for high-volume, machine-checkable work. Exact model and price are data and must be revalidated.

### Credential class
Every ExecutionProfile is `OPERATOR_SUBSCRIPTION` or `API`. Unattended and scheduled runs resolve `API` profiles only.

No harness/model/controller is embedded into product business logic.

## HarnessAdapter contract

Conceptual operations:
- capabilities()
- start_run()
- resume_run()
- cancel_run()
- set_model()
- set_reasoning_level()
- set_workspace()
- set_task_contract()
- set_allowed_tools()
- set_environment()
- stream_events()
- get_usage()
- get_cache_usage()
- get_cost()
- get_changed_files()
- get_session_id()
- terminate_tree()

## DevelopmentController contract

- register_task_graph()
- ready_tasks()
- acquire_lease()
- create_workspace()
- launch_worker()
- monitor_worker()
- execute_gate_policy()
- request_review()
- integrate_candidate()
- recover_orphaned_run()
- cancel_run()
- aggregate_usage()

Deterministic methods above do not require an LLM.

## Telemetry provenance

Every usage field carries source/reliability where possible:
A provider exact; B provider usage persisted by harness; C harness calculation; D derived estimate; X unavailable.

Never merge provider prompt-cache usage with local harness caches.

## Reasoning level

Reasoning/thinking configuration remains a benchmarked routing dimension. Use progressive escalation; exact labels and support are provider-specific and versioned.

## Implementation (R0-007, 2026-12-01)

- Tables (platform-level, no `tenant_id`, public schema): `presence_core_aimodel`, `_harness`, `_developmentcontroller`, `_executionprofile`, `_taskclassroute`, `_evaluationrun`. Migration 0003 grants the runtime role `presence_app` `SELECT` on the registries and `SELECT, INSERT` on `_evaluationrun`; registry writes run only inside `migrate`. An integration test proves the runtime role cannot change the registries or rewrite a run.
- Data, not code: the registry is `apps/core/presence_core/ai/registry_seed.json`. A `post_migrate` handler (`registry.sync_registry`) applies it as the owner role after every `make migrate`; the runtime role only reads the registry tables and appends evaluation runs (R0-003 keeps the owner role out of runtime processes). Change any entry, route or profile status by editing that file and running `make migrate`. Each changed entry gets `revision + 1` and the change is audited (`ai.registry_apply`, actor `service:migrate`). A route naming an unknown profile is rejected.
- Lifecycle: a status edit must be a valid transition (`gateway.TRANSITIONS`) or the whole apply is rolled back; each status change is audited (`ai.profile_status`). The file is the single source, so there is no base-revision check: `migrate` is the only writer.
- Seed rules: the file may not set `revision`; a new profile must start `DISCOVERED` or `CANDIDATE`; an existing profile may not change its model or harness (that is a new profile ID). Entries the file no longer lists are logged as `registry_entry_not_in_seed`; retire them instead of deleting them.
- Every seed profile starts `CANDIDATE`, so nothing routes until the operator promotes a profile.
- Seed harness roles follow ADR-0033: Claude Code (Agent SDK) is the primary worker, `CANDIDATE` until qualified; Prime Agent is the qualified second worker (`ACTIVE`). Codex, Oh My Pi, OpenCode and ReasoniX are fallback, challenger or specialist entries. Harness versions are `unpinned` until R0-011 pins them.
- Controllers are a separate table: OpenHands `CANARY`, selected; the direct Presence controller `CANDIDATE`.
- Task-class routes: planning, architecture, security_sensitive and review → frontier profiles; implementation → Claude Code subscription, then Prime with the low-cost model; machine_checkable → low-cost profiles.
- Credentials are referenced by name (`credential_ref`), resolved later by the secrets broker, never stored or logged.
- Read interface for R0-011 and R1-012: `presence_core.ai.registry.load_registry()` returns a `Registry` snapshot; `profile_contract(profile)` gives the `execution-profile.schema.json` shape.
- `HarnessAdapter` and `DevelopmentController` are Protocols in `presence_core/ai/interfaces.py` (interfaces only; R0-011 implements them).
- Run usage (`RunUsage`) keeps controller, worker parent, worker children, reviewer and external resources apart; the names are harness-neutral.
