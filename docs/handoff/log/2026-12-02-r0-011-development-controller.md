# Session Handoff — 2026-12-02 — R0-011 development controller

- Date: 2026-12-02
- Phase / release: R0
- Task contract(s): `specs/R0/R0-011-openhands-prime-controller.md` (revision 3, sha256 `8085339b…0392`)
- Starting commit: `f586058`
- Ending commit: head of `feat/R0-011-openhands-prime-controller` (draft PR against `main`)
- Worker / model: Claude Code desktop app, Claude Opus 5.5; autonomous, owner away

## Done
- In-repo deterministic development controller `presence_core.devctl` with Claude Code and Prime Agent adapters, fake harness, migration 0005, `manage.py devctl`, endpoints (403 until R0-004). Report: [evidence/R0/R0-011/report.md](../../../evidence/R0/R0-011/report.md).
- Runbook [development-controller.md](../../operations/development-controller.md).
- All gates passed: `make check`, `make test-integration`, `make scan-secrets`, `tools/gate_selftest.sh`, `build_docs` links ok.

## Decided
- OpenHands is not deployed; the in-repo controller is the only path → [ADR-0040](../../adrs/ADR-0040-in-repo-development-controller.md), Decision Register.
- Run state in PostgreSQL; Temporal wrapper deferred → ADR-0040.
- Runtime role may insert `RunApproval` rows (column-limited, expiry ≤ 24 h) → ADR-0040, migration 0005.

## Not finished
- One real low-risk task run end to end through the controller (definition of done) — needs the owner to approve a real run.

## Not checked
- Prime RPC event names and handshake fields are assumed; never observed.
- Claude Code reasoning effort is not verified at startup.
- Seed pins Claude Code 2.1.331; this machine has 2.1.332, so a real run would be refused until the seed is updated.

## Next step
Review the R0-011 draft PR; then follow "Before the first real run" in `docs/operations/development-controller.md` and run one low-risk task.

## Owner decisions waiting
- Whether to accept ADR-0040 (Proposed; no OpenHands) or reverse it; then spec R0-011 revision 4 and `AGENTS.md:115`.

## Review repair (same day)
An independent review found an approval bypass (the runtime role could insert approvals), weak run integrity, and harness configuration a worker could change before a resume. Fixed: owner-only approvals from a terminal, bound to run and profile; column-limited UPDATE plus a state-machine trigger; controller-owned Claude Code settings and protected harness and gate configuration; fresh gate `HOME`; `--allowed-path` required; ADR-0040 set to Proposed. Details in the report's "Fixed after the independent review".
