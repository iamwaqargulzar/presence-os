# PresenceBench

Current as of 2026-12-22.

Private qualification framework for coding/runtime execution profiles. Design: [docs/ai/presencebench.md](../../docs/ai/presencebench.md).

R0 builds the harness, metadata model and a small audited seed suite. Later releases expand real product tasks, historical bugs and security red-team cases.

## Run the seed task

With the database up (`make services-up`) and migrated:

```bash
uv run python apps/core/manage.py presencebench --task seed-001-slugify --profile fake-deterministic --operator "<operator-id>"
```

The fake profile answers with the task's reference solution, so this checks the whole pipeline and spends nothing. The run is stored in `presence_core_evaluationrun` and printed as JSON; `--no-save` only prints. Benchmarks allow any status except `RETIRED` and `REJECTED`. Routing requires `QUALIFIED`, `CANARY` or `ACTIVE`. Only the fake adapter ships here. A live trial also needs a configured provider adapter and development credentials.

## Sandbox for generated code

**PR #18 only** (open on 2026-12-22). On `main`, run only the trusted fake seed. PR #18 requires a launcher before the model call unless the command explicitly opts in to host execution with the `fake` profile adapter and an actual `FakeAdapter`.

After #18, use a reviewed launcher that isolates Python and accepts the verifier and solution paths as its last two arguments. Replace the placeholders before running.

```bash
uv run python apps/core/manage.py presencebench --task seed-001-slugify --profile "<profile-id>" --operator "<operator-id>" \
  --sandbox-cmd "<launcher> <flags> python3 -I"
```

A nonempty `--sandbox-cmd` takes precedence over the Django setting `PRESENCE_BENCH_SANDBOX_COMMAND` (argument list), then the environment variable of the same name (command string).

- The runner tests the launcher with a small known-good check before it calls the model gateway. The check proves that the launcher runs code, not that it isolates code.
- The verifier runs from a read-only copy of the bytes checked against its pinned SHA-256. Verifier stdout is limited to 64 KiB. A timeout or too much output kills the process group.
- A production launcher must also isolate the PID namespace and clean up its containers.

Details and limits: [docs/ai/presencebench.md](../../docs/ai/presencebench.md#running-generated-code-safely-pr-18-2026-12-22).

## Add a task

Copy `tasks/seed-001-slugify/`, write the prompt, verifier and reference solution, fill the `audit` block in `task.json`, and pin the verifier:

```bash
sha256sum benchmarks/presencebench/tasks/"<id>"/verifier/verify.py
```

A changed verifier is a new task version.
