# Project Status

Last updated: 2026-12-08. Overwrite this file at every handoff; keep it short. Protocol: [README.md](README.md).

## Phase
R0 Engineering Foundation. R0-001 to R0-009 and R0-011 are merged into `main` (PRs #2 to #10, overnight run of 2026-12-01 to 2026-12-02). Each passed an independent review, a re-review after repairs, and a green `gates` check. R0-012 is half built on a pushed branch. R0-010 is not started.

## Current task
R0-012 [autonomous development sandbox and supply-chain controls](../../specs/R0/R0-012-autonomous-dev-sandbox-supply-chain.md), revision 3; its ADR-0030 amendments section overrides the rest. Work in progress is on branch `feat/R0-012-dev-sandbox-supply-chain` at commit `0ccd745`, pushed to GitHub on 2026-12-08. There is no PR yet. The worker session stopped at the usage limit on 2026-12-02. What is done and what is left: [log/2026-12-08-r0-012-partial.md](log/2026-12-08-r0-012-partial.md).

Until `tools/supply_chain_check.py` exists, gates run with the real settings fail on that branch, because gate policy `r0-default@2` calls it.

Host and network parts are written as scripts plus a runbook that the operator applies. A worker never applies them.

The MERGE_CANDIDATE trigger checks only the shape of the gate results, not where they came from (finding N2 on PR #10). R0-010 must re-run the gates on the candidate commit.

## Next step
Start a fresh session. Check out `feat/R0-012-dev-sandbox-supply-chain`, read the R0-012 log entry, and finish the "Left" list there. Then run R0-010, the [exit audit](../../specs/R0/R0-010-exit-audit.md), last.

## How to work on the code
Machine setup and gate commands: [developer bootstrap](../runbooks/developer-bootstrap.md). Run `make check` before every commit; the pre-commit hook runs the secret scan and needs Docker.

Recreate local dev databases: migration 0001 was edited in place during R0-003, and migrations now go up to 0006. Run `make services-down`, then `docker volume rm` of the pgdata volume. On a fresh machine, copy `.env.example` to `.env` and follow the bootstrap runbook. After restoring a copied folder, run `git worktree prune`: the old worktrees under `.claude/worktrees/` hold no unpushed work.

## Blockers
None for R0.

## Owner decisions waiting
- **ADR-0040 (Proposed, merged with R0-011):** an in-repo controller replaces OpenHands. Accept or reverse it. If you accept, update spec R0-011 to revision 4 and `AGENTS.md:115` to match.
- **One real end-to-end run** of the R0-011 controller (definition of done). See "Before the first real run" in the [runbook](../operations/development-controller.md). It needs your approval through `devctl approve` at a terminal.
- **Worker VM resource headroom** (R0-009 finding L8).
- **Registrable domain** for hosted client sites and previews.
- **Cloud storage target** for the offsite backup copy.
- **24 questions for R2 and R3** in [ASSUMPTIONS_AND_OPEN_QUESTIONS.md](../ASSUMPTIONS_AND_OPEN_QUESTIONS.md). None of them blocks R0 or R1.

## Known follow-ups (non-blocking)
- **R0-003:**
  - Workers must call `reset_tenant_setting()`.
  - The R0-005 worker's `tenant_scope` only logs. The first activity that uses the database must call `django.setup()` and `reset_tenant_setting()`, and wrap its work in `tenant_context()`.
  - R0-005 m5: activity heartbeats.
- **R0-004:** identity events go through its own audit shim, not R0-006's audit table.
- **R0-007:** n2 (Makefile).
- **R0-008:** three low findings, listed in its report.
- **R0-011:** n2. The reverse migration is not exercised in CI.
- **Licence-check gate:** it has no owning task.
- **`uv audit`:** it is experimental.

## Latest handoff
[log/2026-12-08-r0-012-partial.md](log/2026-12-08-r0-012-partial.md)
