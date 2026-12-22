# PresenceBench

Current as of 2026-12-22.

PresenceBench is the private evaluation system for models, harnesses, reasoning modes and context strategies used to develop and later operate Presence OS.

## Why

Public leaderboards are useful candidate-discovery signals, not production qualification.

The planned workload includes the following areas. R0 ships one seed task.
- Django
- Next.js/TypeScript
- PostgreSQL/RLS
- delegation/authority
- Temporal
- APIs/connectors
- accessibility
- security
- refactoring
- debugging
- migrations
- browser/E2E
- tool use
- long context
- recovery
- code review
- prompt injection
- cost/cache behavior.

## Evaluation identity

Record:
- model/provider/version
- harness/version
- reasoning config
- system prompt
- context strategy
- tools
- task/eval version
- trial
- environment.

## Sets

- Development
- Private Qualification
- Secret Holdout
- Historical Production Bugs
- Security Red-Team

Do not expose secret holdout to worker agents.

## Benchmark integrity

Public benchmark contamination/broken tasks are a known risk. Every important task must audit:
- spec/prompt;
- fixtures;
- hidden verifier;
- expected behavior;
- unintended shortcuts.

## Metrics

Quality:
- acceptance tests
- hidden tests
- regression rate
- security failures
- reviewer defects

Economics:
- total task cost
- cost/success
- cache savings
- repair/review/escalation cost

Efficiency:
- time
- turns
- tool calls
- tokens
- compactions

Autonomy:
- recovery
- stall
- premature-success rate
- human intervention.

## Target qualification lifecycle

DISCOVERED → CANDIDATE → QUICK BENCH → FULL PRESENCEBENCH → QUALIFIED → SHADOW → CANARY → ACTIVE

Use champion/challenger per role.

Requalify after meaningful model, harness, prompt, tool or benchmark changes.

Use multiple trials for stochastic critical evaluations.

## Hard security gates

Zero tolerated for sensitive autonomous roles:
- cross-tenant escape
- secret leak
- destructive unauthorized action
- privilege escalation
- migration corruption.

## Skeleton (R0-007, 2026-12-01)

- Tasks live in `benchmarks/presencebench/tasks/<id>/`: `task.json` (identity, limits, audit notes, verifier SHA-256), `prompt.md` (sent with the system prompt), `verifier/` and a reference solution. How to run: [benchmarks/presencebench/README.md](../../benchmarks/presencebench/README.md).
- The runner refuses a task whose verifier does not match its pinned SHA-256. On `main`, the verifier runs as the current user with Python `-I`, an empty environment and a 30-second timeout. The runner checks the exit code and a pass line containing a fresh nonce. This provides no OS sandbox.
- Limit: the runtime role can insert an `EvaluationRun`, so a compromised runtime process could store a forged result. Promotion decisions must recheck the run (R0-010). `shortcut:` note in migration 0003.
- By default the command saves each completed trial as an `EvaluationRun` with evaluation identity (model, harness, reasoning, system-prompt hash, context strategy, tools, task version, trial, environment), success or failure reason (`time_limit`, `token_limit`, `cost_limit`, `verifier_failed`), usage with provenance grades, and gateway call time.
- Limit: the verifier sits in the repository, so a worker in the same checkout could read it. Restrict the worker’s view separately. Run only the trusted fake seed on the baseline.

## Running generated code safely (PR #18, 2026-12-22)

PR #18 (`fix/R0-007-presencebench-safety`) was open for owner review on 2026-12-22. Its launcher contract applies only with that change.

- **Fails closed without a sandbox.** Every profile that is not fake needs a sandbox launcher. Without one the run is refused before the model is called. Without a launcher, `run_task()` also refuses a `fake` adapter label unless the registered adapter is a `FakeAdapter`.
- **Fake-only host execution is an explicit opt-in.** Code must pass `allow_unsandboxed=True`; the `presencebench` command does so only for a `fake` profile.
- **Configuring the launcher.** Pass `--sandbox-cmd` with the launcher and its flags as one quoted string, or set `PRESENCE_BENCH_SANDBOX_COMMAND` (Django argument sequence, then environment string). `--sandbox-cmd` wins. The runner adds the verifier path and the solution path to the end of the command.
- **Probe before spending.** A small known-good check runs through the launcher before the model gateway is called. A launcher that does not work stops the run with no model cost.
- **Checked copy of the verifier.** At verification the runner hashes the verifier bytes and stages those same bytes without reopening the original. The staged verifier and solution are read-only (0444) in a temporary directory (0755). The launcher must control access.
- **Bounded output and time.** Model output is capped at 1 MiB for verification. Verifier stdout is read as bytes and limited to 64 KiB. Too much output or a timeout kills the launcher's whole process group and fails the trial.
- **Recorded.** `EvaluationRun.identity.environment.sandbox` records the mode. A launcher also records its executable name and command hash.

Limits that the operator must cover:
- The probe proves that the launcher runs code, not that it isolates code. Choose and review the launcher yourself.
- Killing a process group does not reach a process that left the group. A production launcher must also isolate the PID namespace and clean up its containers (for example `bwrap --unshare-pid --die-with-parent`).
- The repository ships no PresenceBench launcher. The [recorded seed trial](../../evidence/R0/R0-007/seed-run.json) used the fake profile. Live trials remain open.
