# Evaluations
Evaluation artifacts must be versioned. Secret holdout cases must not be exposed to implementation workers.

PresenceBench tasks live in [`benchmarks/presencebench/tasks/`](../benchmarks/presencebench/README.md) and their results in the `presence_core_evaluationrun` table (R0-007). Holdout and red-team sets have reserved structure only and no content yet; they must live outside any worker's checkout once the R0-012 sandbox exists.
