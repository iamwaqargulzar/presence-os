"""Run one PresenceBench task on one execution profile and store the result (benchmarks/presencebench/README.md)."""

import json
import shlex
from argparse import ArgumentParser
from typing import Any
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from presence_core.ai.adapters.fake import FakeAdapter
from presence_core.ai.bench import (
    TASKS_DIR,
    SandboxError,
    SandboxRequired,
    confined_path,
    load_task,
    run_task,
    task_file,
)
from presence_core.ai.gateway import Gateway, Operation, ResolutionDenied, RunContext
from presence_core.ai.models import EvaluationRun, ExecutionProfile


class Command(BaseCommand):
    help = "Run a PresenceBench task once and record success, cost, cache and time."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--task", default="seed-001-slugify")
        parser.add_argument("--profile", default="fake-deterministic")
        parser.add_argument("--operator", required=True, help="operator label for logs and the run record")
        parser.add_argument("--approval", type=UUID, help="recorded approval ID (subscription profiles)")
        parser.add_argument("--trial", type=int, default=1)
        parser.add_argument(
            "--sandbox-cmd",
            default="",
            help="Trusted launcher and flags as one quoted string. The verifier and solution paths are appended.",
        )
        parser.add_argument("--no-save", action="store_true")

    def handle(self, *args: Any, **options: Any) -> None:
        if options["trial"] < 1:
            raise CommandError("--trial must be at least 1")
        try:
            run = self._run(options)
        except ResolutionDenied as denied:
            raise CommandError(f"profile cannot run this task: {denied}") from denied
        except ExecutionProfile.DoesNotExist as exc:
            raise CommandError(f"Unknown execution profile: {options['profile']}") from exc
        except KeyError as exc:
            raise CommandError(f"Missing task metadata field: {exc}") from exc
        except (SandboxRequired, SandboxError, ValueError, OSError) as exc:
            raise CommandError(str(exc)) from exc
        if not options["no_save"]:
            run.save()  # the runtime role may append evaluation runs
        record = {f.name: getattr(run, f.attname) for f in run._meta.fields}
        self.stdout.write(json.dumps(record, default=str, indent=2))

    def _run(self, options: dict[str, Any]) -> EvaluationRun:
        sandbox_command = shlex.split(options["sandbox_cmd"])
        task = load_task(confined_path(TASKS_DIR.resolve(), options["task"]))
        profile = ExecutionProfile.objects.select_related("model", "harness").get(id=options["profile"])
        gateway = Gateway.from_settings()
        if profile.adapter == "fake":
            # The fake worker answers with the task's reference solution: an end-to-end check of the pipeline.
            reference = task_file(task.path, "reference_solution.py").read_text()
            adapters = {**gateway.adapters, "fake": FakeAdapter({Operation(task.meta["operation"]): reference})}
            gateway = Gateway(adapters, gateway.approval_recorded)
        ctx = RunContext(
            started_by=f"operator:{options['operator']}",
            task_id=f"presencebench:{task.meta['id']}",
            approval_id=options["approval"],
        )
        return run_task(
            task,
            profile,
            gateway,
            ctx,
            trial=options["trial"],
            sandbox_command=sandbox_command,
            allow_unsandboxed=profile.adapter == "fake",
        )
