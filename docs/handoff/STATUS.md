# Project Status

Last updated: 2026-12-02. Overwrite this file at every handoff; keep it short. Protocol: [README.md](README.md).

## Phase
R0 Engineering Foundation. Each R0 task is built in its own worktree and draft PR. R0-007 is merged into `main`. R0-011 is built on `feat/R0-011-openhands-prime-controller` (draft PR against `main`). Other R0 tasks are under way in parallel sessions; check each PR before trusting this file about them.

## Current task
R0-011 [development controller and worker adapters](../../specs/R0/R0-011-openhands-prime-controller.md) is built and tested with the fake harness. OpenHands is not deployed ([ADR-0040](../adrs/ADR-0040-in-repo-development-controller.md)). The independent review's findings (B1, M1, M2, m1–m3, n1, n2) are fixed on the branch. One definition-of-done item is open: one real low-risk run end to end. Report: [evidence/R0/R0-011/report.md](../../evidence/R0/R0-011/report.md).

Until the first real run succeeds, R0 tasks are still built directly in a session the operator starts or approves. The sandbox (R0-012) does not exist yet.

## Next step
Review the R0-011 draft PR. Then follow "Before the first real run" in the [development controller runbook](../operations/development-controller.md) (update the Claude Code pin, check Prime's RPC output) and run one low-risk task through `manage.py devctl`.

## How to work on the code
Machine setup and gate commands: [developer bootstrap](../runbooks/developer-bootstrap.md). Run `make check` before every commit; the pre-commit hook runs the secret scan and needs Docker.

## Blockers
None for R0.

## Owner decisions waiting
- Accept or reverse ADR-0040 (Proposed: in-repo controller instead of OpenHands); then spec R0-011 revision 4 and `AGENTS.md:115` to match.
- Move the controller's protected list (`CONTROLLER_PROTECTED` in `devctl/controller.py`) into `.github/protected-paths`.
- Registrable domain for hosted client sites and previews (needed before anything tenant-generated goes online).
- Cloud storage target for the offsite backup copy (needed before the first client's production data).
- 24 questions for R2 and R3, listed in [ASSUMPTIONS_AND_OPEN_QUESTIONS.md](../ASSUMPTIONS_AND_OPEN_QUESTIONS.md) under "For the owner". None blocks R0 or R1.

## Known gaps
- The licence-check gate in [gates.md](../delivery/gates.md) has no owning R0 task. Proposal: a small follow-up task.
- `uv audit` is experimental in uv 0.13.10.
- Versions for later tools (Temporal, Redis, PostgreSQL 18 minor, Caddy, cloudflared) are still unchecked; each first-use task verifies them.
- R2 and R3 contracts are revision 1 with no second review; recheck before each release starts.

## Latest handoff
[log/2026-12-02-r0-011-development-controller.md](log/2026-12-02-r0-011-development-controller.md)
