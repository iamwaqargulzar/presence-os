# PresenceBench
Private qualification framework for coding/runtime execution profiles. Design: [docs/ai/presencebench.md](../../docs/ai/presencebench.md).

R0 builds the harness, metadata model and a small audited seed suite. Later releases expand real product tasks, historical bugs and security red-team cases.

## Run the seed task

With the database up (`make services-up`) and migrated:

```bash
uv run python apps/core/manage.py presencebench --task seed-001-slugify --profile fake-deterministic --operator <operator-id>
```

The fake profile answers with the task's reference solution, so this checks the whole pipeline and spends nothing. The run is stored in `presence_core_evaluationrun` and printed as JSON; `--no-save` only prints. A real profile needs a real adapter and must first be moved out of `CANDIDATE` only if it should route; benchmarking works on any status except `RETIRED` and `REJECTED`.

## Add a task

Copy `tasks/seed-001-slugify/`, write the prompt, verifier and reference solution, fill the `audit` block in `task.json`, and pin the verifier:

```bash
sha256sum benchmarks/presencebench/tasks/<id>/verifier/verify.py
```

A changed verifier is a new task version.
