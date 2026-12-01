# Project Status

Last updated: 2026-12-01. Overwrite this file at every handoff; keep it short. Protocol: [README.md](README.md).

## Phase
R0 Engineering Foundation. Each R0 task is built in its own worktree and draft PR, stacked on the task it depends on. R0-007 is built and its independent-review fixes are in (draft PR #9 against `feat/R0-006-audit-observability`). Other R0 tasks are under way in parallel sessions; check each PR before trusting this file about them.

## Current task
R0-007 [AI capability, execution profiles and PresenceBench](../../specs/R0/R0-007-ai-presencebench.md) is done except for one criterion. The real frontier and low-cost seed runs wait for real adapters (after R0-008). Report: [evidence/R0/R0-007/report.md](../../evidence/R0/R0-007/report.md).

The development controller (R0-011) and sandbox (R0-012) do not exist yet. Until they do, R0 tasks are built directly in a session that the operator starts or approves.

## Next step
Review and merge the stacked R0 PRs in order: R0-002, R0-003, R0-006, then R0-007. Next tasks: R0-008 (secrets broker), then the real Anthropic adapter and the two seed runs; R0-011 builds on the R0-007 registries.

## How to work on the code
Machine setup and gate commands: [developer bootstrap](../runbooks/developer-bootstrap.md). Run `make check` before every commit; the pre-commit hook runs the secret scan and needs Docker.

## Blockers
None for R0.

## Owner decisions waiting
- Registrable domain for hosted client sites and previews (needed before anything tenant-generated goes online).
- Cloud storage target for the offsite backup copy (needed before the first client's production data).
- 24 questions for R2 and R3, listed in [ASSUMPTIONS_AND_OPEN_QUESTIONS.md](../ASSUMPTIONS_AND_OPEN_QUESTIONS.md) under "For the owner". None blocks R0 or R1.

## Known gaps
- The licence-check gate in [gates.md](../delivery/gates.md) has no owning R0 task. Proposal: a small follow-up task.
- `uv audit` is experimental in uv 0.13.10.
- Versions for later tools (Temporal, Redis, PostgreSQL 18 minor, Caddy, cloudflared) are still unchecked; each first-use task verifies them.
- R2 and R3 contracts are revision 1 with no second review; recheck before each release starts.

## Latest handoff
[log/2026-12-01-r0-007-ai-presencebench.md](log/2026-12-01-r0-007-ai-presencebench.md)
