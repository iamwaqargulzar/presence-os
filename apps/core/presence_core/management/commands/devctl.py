"""Drive development runs on the Worker VM (R0-011, docs/operations/development-controller.md)."""

import json
from argparse import ArgumentParser
from typing import Any
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from presence_core.devctl import controller as dc
from presence_core.devctl.contracts import TRANSITIONS, State
from presence_core.devctl.models import DevelopmentRun


class Command(BaseCommand):
    help = "Submit, approve, step and recover development runs. Deterministic: spends no LLM tokens."

    def add_arguments(self, parser: ArgumentParser) -> None:
        sub = parser.add_subparsers(dest="action", required=True)
        s = sub.add_parser("submit")
        s.add_argument("--task", required=True)
        s.add_argument("--profile", required=True)
        s.add_argument("--gate-policy", default="r0-default")
        s.add_argument("--started-by", required=True, help='"operator:<id>" or "schedule:<name>"')
        s.add_argument("--allowed-path", action="append", default=None)
        a = sub.add_parser("approve")
        a.add_argument("run", type=UUID)
        a.add_argument("--operator", required=True)
        c = sub.add_parser("cancel", help="ask the controller to stop a run and its process tree")
        c.add_argument("run", type=UUID)
        c.add_argument("--operator", required=True)
        q = sub.add_parser("requeue", help="resume a BUDGET_EXHAUSTED, BLOCKED or ORPHANED run")
        q.add_argument("run", type=UUID)
        q.add_argument("--operator", required=True)
        q.add_argument("--profile", help="reroute to another execution profile (starts a fresh session)")
        r = sub.add_parser("run", help="step one run until it settles")
        r.add_argument("run", type=UUID)
        sub.add_parser("tick", help="step every unsettled run once; recover runs whose controller is gone")
        sub.add_parser("ready", help="list tasks whose dependencies are done")
        sh = sub.add_parser("show")
        sh.add_argument("run", type=UUID)

    def handle(self, *args: Any, **options: Any) -> None:
        config = dc.Config.from_settings()
        ctl = dc.Controller(config)
        action = options["action"]
        try:
            if action == "submit":
                run = dc.submit(
                    config,
                    task_id=options["task"],
                    execution_profile_id=options["profile"],
                    gate_policy_id=options["gate_policy"],
                    started_by=options["started_by"],
                    allowed_paths=options["allowed_path"] or ["*"],
                )
                self.stdout.write(str(run.id))
            elif action == "approve":
                self.stdout.write(str(dc.approve(options["run"], f"operator:{options['operator']}").approval_id))
            elif action == "cancel":
                self.stdout.write(str(dc.request_cancel(options["run"], f"operator:{options['operator']}").id))
            elif action == "requeue":
                run = dc.requeue(options["run"], f"operator:{options['operator']}", options["profile"])
                self.stdout.write(f"{run.id} {run.state}")
            elif action == "run":
                self.stdout.write(ctl.run_until_settled(options["run"]))
            elif action == "tick":
                live = [s for s in State if TRANSITIONS[s]]
                for run_id in DevelopmentRun.objects.filter(state__in=live).values_list("id", flat=True):
                    self.stdout.write(f"{run_id} {ctl.step(run_id)}")
            elif action == "ready":
                self.stdout.write("\n".join(ctl.ready_tasks()))
            elif action == "show":
                self.stdout.write(json.dumps(dc.run_report(DevelopmentRun.objects.get(id=options["run"])), indent=2))
        except dc.Refused as e:
            raise CommandError(e.reason) from e
