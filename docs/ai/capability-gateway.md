# AI Capability Gateway


> **Presence OS engineering source of truth**
>
> Baseline date: **2026-08-08** (Asia/Karachi project context).
> Product architecture is intentionally model-, provider-, harness-, and ingress-neutral.
> Vendor capabilities, model names, prices, quotas, laws, and platform policies are time-sensitive reference facts and MUST be revalidated before implementation or purchase.
> When a focused document conflicts with an older discussion, the focused document plus the Decision Register and ADRs control.


## Stable interface

Application code requests capabilities through an AI Capability Gateway rather than calling model vendors directly.

Representative operations:
- reason()
- generate_text()
- code()
- image()
- video()
- embed()
- rerank()
- vision()
- stt()
- tts()
- realtime_voice()

## Provider routing modes

- LOCAL_FIRST
- CLOUD_FIRST
- CLOUD_ONLY
- LOCAL_ONLY
- SMART / AUTO

Tenant privacy/policy may forbid cloud use.

## Routing inputs

- required capability;
- quality threshold;
- latency;
- cost;
- tenant/provider policy;
- data sensitivity;
- current availability/rate limits;
- model qualification;
- context size;
- language;
- media requirements.

Local inference is an optimization and privacy option, not a hard dependency.

## Implementation (R0-007, 2026-12-01)

Code: `apps/core/presence_core/ai/gateway.py`. Registries and routing data: [registry](model-harness-registry.md#implementation-r0-007-2026-12-01).

- `Gateway.call(profile, operation, inputs, ctx, ...)` rechecks every hard filter before it calls an adapter: profile status, credential class, locality, tenant provider policy (`allowed_providers`) and capability. Any failure raises `ResolutionDenied` with the reasons; nothing is called (fails closed, E-006).
- Trust boundary (fixed after the independent review, 2026-12-01):
  - `RunContext.started_by` is a label for logs and audit; it authorizes nothing.
  - An `OPERATOR_SUBSCRIPTION` profile needs `ctx.approval_id` and `ctx.task_id` naming a recorded, unexpired `RunApproval` row for that task, matching `execution_profile_id`, and unbound to any devctl run (`run_id__isnull=True`, `registry.approval_recorded(ctx, profile_id)`, PR #24). The runtime role may only read that table, so runtime code cannot create an approval. Nothing writes it until the R1 operator console exists, so subscription profiles do not resolve outside tests until then.
  - A run with a `tenant_id` must pass the tenant's provider policy as a collection of provider names (bare `str`/`bytes` values are denied in PR #24); without one it fails closed with `provider_policy_missing`. Only a platform run (no tenant) may omit the policy. Cross-tenant `correlation()` mismatches fail closed (PR #24).
  - Callers may narrow the allowed statuses but never widen them past `QUALIFIED`, `CANARY` and `ACTIVE` plus `CANDIDATE` for benchmarks; `RETIRED` and `REJECTED` are never callable.
- `resolve(registry, task_class, ctx, ...)` picks the first profile in the task class's route that passes the same filters. An unmapped task class fails closed. Only `QUALIFIED`, `CANARY` and `ACTIVE` profiles route.
- Routing modes are declared in `RoutingMode` (invalid values fail closed in PR #24). The default is `CLOUD_ONLY`. `LOCAL_FIRST` and `LOCAL_ONLY` raise `local_inference_unavailable` while the inference host is off (E-062); the run pauses with that reason.
- Adapters plug in by configuration: `PRESENCE_AI_ADAPTERS` in settings maps a key to a class in `presence_core/ai/adapters/`; `ExecutionProfile.adapter` names the key. Only the deterministic fake adapter exists. No real adapter yet: the first is Anthropic (ADR-0033), after the R0-008 secrets broker.
- Import boundary: ruff rule TID251 bans vendor AI SDK imports (`anthropic`, `openai`, `google.genai`, ...) everywhere except `presence_core/ai/adapters/`. `make lint` enforces it.
- Output carries the `GENERATED` trust label and never authorizes anything.
- Each call writes one `gateway_call` log line on `presence.ai`: operation, execution profile, provider, model, latency, outcome and usage with provenance grades, correlated with task and tenant. Prompts and outputs are never logged. Usage is logged as a list of `{measure, value, grade}`, because the log redactor blanks any key containing "token".
- Usage values that a provider or harness does not report are `null` with grade `X`, never zero. Provider prompt-cache and harness-cache counts are separate fields.
