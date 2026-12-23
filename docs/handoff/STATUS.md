# Project Status

Last updated: 2026-12-23. Overwrite this file at every handoff; keep it short. Protocol: [README.md](README.md).

## Phase
R0 Engineering Foundation. R0-001 to R0-009 and R0-011 are merged into `main` (PRs #2 to #10). A prerequisite Django `6.1.4` security patch is open in PR #13 (`security/django-6-1-4`). R0-012 code, host scripts, tests, ADRs 0041–0044, independent cross-model reviews, and evidence reports are complete on `feat/R0-012-dev-sandbox-supply-chain` (draft PR open). R0-010 is not started.

## Current task
R0-012 [autonomous development sandbox and supply-chain controls](../../specs/R0/R0-012-autonomous-dev-sandbox-supply-chain.md), revision 3 (ADR-0030 amendments control). All 7 CI stages pass locally and two independent cross-model reviews (Codex `gpt-6.3-astra` high + Claude Code `claude-opus-5-6` high) plus post-repair re-reviews are recorded in [evidence/R0/R0-012/independent-review.md](../../evidence/R0/R0-012/independent-review.md) and [evidence/R0/R0-012/report.md](../../evidence/R0/R0-012/report.md).

PR #14 also includes [R0-011 `devctl/adapters.py` independent adversarial audit](../../evidence/R0/R0-011/adapters-independent-review.md) (Codex `gpt-6.3-astra`) and [process-control repairs](../../evidence/R0/R0-011/adapter-repairs_2026-12-23.json) (re-reviewed by Claude Opus 5.6); all 7 local CI stages (`python3 tools/ci_run.py`, 108 core + 9 temporal tests) pass on the repaired branch.

Host and network artifacts (`infra/devsandbox/`) are written and offline-tested only; the operator applies them on Worker VM (`VM 140`) from [dev-sandbox.md](../runbooks/dev-sandbox.md).

The MERGE_CANDIDATE trigger checks only the shape of gate results, not where they came from (PR #10 finding N2; documented in [development-controller.md](../operations/development-controller.md)). R0-010 must re-run the gates on the candidate commit.

## Next step
1. Owner merges PR #13 (`security/django-6-1-4`), reviews the R0-012 draft PR and Proposed ADRs `ADR-0041` to `ADR-0044`, and runs the Worker VM build/install/verify/revoke drills in [dev-sandbox.md](../runbooks/dev-sandbox.md) (saving redacted outputs under `evidence/R0/R0-012/`).
2. After R0-012 merges, start a fresh session on `main` and execute R0-010, the [exit audit](../../specs/R0/R0-010-exit-audit.md).

## How to work on the code
Machine setup and gate commands: [developer bootstrap](../runbooks/developer-bootstrap.md). Run `make check && make supply-chain` before every commit; the pre-commit hook runs `gitleaks` and needs Docker. Keep all local work inside this repository folder (`uv 0.13.10`, Python `3.15.2`, `pnpm 12.23.0`, Node `26.13.1`).

## Blockers
None for code/CI. R0-012 DoD live drills require Worker VM (`VM 140`) with Docker `>= 25.0.5` + `runsc` and owner decisions on Proposed ADRs `ADR-0041` to `ADR-0044`.

## Owner decisions waiting
- **PR #13 (`security/django-6-1-4`) and R0-012 draft PR:** review protected-path changes and apply `owner-approved-protected-change` (owner-only).
- **ADR-0041 to ADR-0044 (Proposed, R0-012):** separate sandbox users + root launcher, API-key egress proxy (`br-presence-api`), harness login isolation & shell-read residual risk (`ADR-0043` vs R0-012 rev 3), and in-house Python stdlib proxy.
- **ADR-0040 (Proposed, R0-011):** in-repo controller replacing OpenHands. Accept or reverse; if accepted, update R0-011 to rev 4 and `AGENTS.md`.
- **One real end-to-end run** of the R0-011 controller (`devctl approve` at a terminal) and **Worker VM live sandbox drills** (`dev-sandbox.md`).
- **Worker VM resource headroom** (R0-009 L8), **registrable domain** for hosted client sites/previews, **offsite backup cloud storage target**, and **24 R2/R3 questions** in [ASSUMPTIONS_AND_OPEN_QUESTIONS.md](../ASSUMPTIONS_AND_OPEN_QUESTIONS.md).

## Known follow-ups (non-blocking)
- **R0-003 / R0-005:** workers must call `reset_tenant_setting()` and wrap DB work in `tenant_context()`; R0-005 m5 activity heartbeats.
- **R0-004:** identity audit shim not yet migrated to R0-006 audit table; `devctl/views.py` docstrings still say 403 while `Person.is_operator` is active.
- **R0-007 / R0-008 / R0-011:** R0-007 n2 (`Makefile`), R0-008 three low findings, R0-011 n2 (reverse migration not exercised in CI).
- **R0-012:** host-level 20 GB bind-mount disk quota and fresh verification-worktree dependency cache in gate container.
- **`uv audit`:** still behind `--preview-features audit-command`.

## Latest handoff
[log/2026-12-23-process-control-repairs.md](log/2026-12-23-process-control-repairs.md)
