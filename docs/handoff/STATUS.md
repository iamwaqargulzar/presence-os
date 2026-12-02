# Project Status

Last updated: 2026-12-02. Overwrite this file at every handoff; keep it short. Protocol: [README.md](README.md).

## Phase
R0 Engineering Foundation. R0-001 to R0-009 and R0-011 are merged into `main` (PRs #2 to #10, overnight run of 2026-12-01 to 2026-12-02). Each passed an independent review, a re-review after repairs, and a green `gates` check. R0-010 and R0-012 are not started.

## Current task
R0-012 [autonomous development sandbox and supply-chain controls](../../specs/R0/R0-012-autonomous-dev-sandbox-supply-chain.md). Revision 3; its ADR-0030 amendments section overrides the rest. All its dependencies (R0-002, R0-008, R0-009, R0-011) are on `main`.

Do the repository side in a worker session. Write the host and network parts (gVisor or containers on the Worker VM, the egress allow list, no Docker socket or LAN reach, revoking and re-issuing the harness login) as scripts plus a runbook that the operator applies. A worker never applies them.

R0-011 left these for R0-012:
- Workers and gate commands run as the controller's Unix user. This is marked as a `shortcut:` in `devctl`. A worker could read the controller's database password from `/proc`. Fix it with a separate Unix user.
- The gate configuration paths in `CONTROLLER_PROTECTED` should move into `.github/protected-paths`.
- The MERGE_CANDIDATE trigger checks only the shape of the gate results, not where they came from (finding N2 on PR #10). R0-010 must re-run the gates on the candidate commit.

## Next step
Start a fresh session for R0-012 from this file. Then run R0-010, the [exit audit](../../specs/R0/R0-010-exit-audit.md), last.

## How to work on the code
Machine setup and gate commands: [developer bootstrap](../runbooks/developer-bootstrap.md). Run `make check` before every commit; the pre-commit hook runs the secret scan and needs Docker.

Recreate local dev databases: migration 0001 was edited in place during R0-003, and migrations now go up to 0006. Run `make services-down`, then `docker volume rm` of the pgdata volume.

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
[log/2026-12-02-r0-overnight-coordination.md](log/2026-12-02-r0-overnight-coordination.md)
