# Session Handoff — 2026-12-01 — R0-007 AI capability, execution profiles and PresenceBench

- Date: 2026-12-01
- Phase / release: R0
- Task contract(s): [`specs/R0/R0-007-ai-presencebench.md`](../../../specs/R0/R0-007-ai-presencebench.md)
- Starting commit: `2d0b5d1` (head of `feat/R0-006-audit-observability`); base merged again at `f941fe1`
- Ending commit: head of branch `feat/R0-007-ai-presencebench`
- Worker / model: Claude Code (desktop app), Claude Opus 5.5; launched by another session while the owner was away

## Done
- R0-007 built. Report: [evidence/R0/R0-007/report.md](../../../evidence/R0/R0-007/report.md). It contains:
  - a provider-neutral gateway with a fake adapter, and resolution that fails closed;
  - the model, harness, controller, execution-profile and task-class-route registries, seeded from `registry_seed.json`;
  - the HarnessAdapter and DevelopmentController Protocols;
  - graded usage telemetry;
  - the PresenceBench seed task, with its run stored in `evidence/R0/R0-007/seed-run.json`.
- R0-003's fix keeps the owner role out of runtime processes. So registry writes now run only in a `post_migrate` sync, and a registry change is a data-file edit followed by `make migrate`.
- Migration 0003 grants the runtime role `SELECT` on the registries and `SELECT, INSERT` on evaluation runs, explicitly.
- Every gate passed locally: `make check`, `make test-integration`, `make scan-secrets`, `tools/gate_selftest.sh` and `build_docs` (`links: ok`).

## Decided
- No ADR. The assumptions are in [ASSUMPTIONS_AND_OPEN_QUESTIONS.md](../../ASSUMPTIONS_AND_OPEN_QUESTIONS.md) under "Assumed while building R0-007". They include:
  - Claude Code is primary and Prime second, per ADR-0033, against the spec's older wording;
  - registry writes run in migrate only.

## Not finished
- Acceptance criterion: the seed task run once on the frontier profile and once on the low-cost profile. It needs the Anthropic and DeepSeek adapters (after the R0-008 secrets broker) and two operator-started runs.
- The verifier and generated code run without a sandbox (R0-012). Do not verify real worker output before then.

## Repair after the independent review (same day)
The review on PR #9 requested changes; it is saved in `evidence/R0/R0-007/independent-review.md`. Both majors and all minors are fixed, and the base branch (which now includes `main`) is merged again. The report's "Fixed after the independent review" section lists the changes. The interface change matters for R0-011 and R1-012:
- `RunContext(started_by, task_id=None, tenant_id=None, approval_id=None)`. `started_by` is a label only. `approved_by` and `operator_authorized` are gone.
- `OPERATOR_SUBSCRIPTION` profiles need a recorded, unexpired `RunApproval` row for the task. The runtime role only reads that table; the R1 operator console must write it as a recorded operator action.
- A tenant run must pass `allowed_providers`; without it the run fails closed.
- Follow-up n2: automating the reverse-migration test needs an owner-approved Makefile change.

## Not checked
- CI on the draft PR was not watched to completion by this session.

## Next step
Owner: review the draft PR (base `feat/R0-006-audit-observability`). R0-011 and R1-012 build on `load_registry`, `profile_contract`, `Gateway`, the Protocols in `ai/interfaces.py` and `RunUsage`.

## Owner decisions waiting
See [STATUS.md](../STATUS.md).
