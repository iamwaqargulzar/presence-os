# PresenceBench

PresenceBench is the private evaluation system for models, harnesses, reasoning modes and context strategies used to develop and later operate Presence OS.

## Why

Public leaderboards are useful candidate-discovery signals, not production qualification.

PresenceBench tests the actual workload:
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

## Qualification lifecycle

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

- Tasks live in `benchmarks/presencebench/tasks/<id>/`: `task.json` (identity, limits, audit notes, verifier SHA-256), `prompt.md` (all the worker sees), `verifier/` and a reference solution. How to run: [benchmarks/presencebench/README.md](../../benchmarks/presencebench/README.md).
- The runner refuses a task whose verifier does not match its pinned SHA-256. The verifier runs in a separate isolated Python process with an empty environment and a timeout; it must print a pass line with a fresh random nonce, so printed text alone cannot pass.
- Limit: the runtime role can insert an `EvaluationRun`, so a compromised runtime process could store a forged result. Promotion decisions must recheck the run (R0-010). `shortcut:` note in migration 0003.
- Each trial stores an `EvaluationRun`: evaluation identity (model, harness, reasoning, system-prompt hash, context strategy, tools, task version, trial, environment), success or failure reason (`time_limit`, `token_limit`, `cost_limit`, `verifier_failed`), usage with provenance grades, and wall time.
- Limit: the verifier sits in the repository, so a worker in the same checkout could read it. Hiding it needs the R0-012 sandbox. Generated code runs as the current user until then; only fake output is verified now.
