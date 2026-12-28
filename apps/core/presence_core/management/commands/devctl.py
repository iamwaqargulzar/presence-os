"""Drive development runs on the Worker VM (R0-011, docs/operations/development-controller.md)."""

import getpass
import json
import os
import sys
from argparse import ArgumentParser
from typing import Any
from uuid import UUID

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connections

from presence_core.devctl import controller as dc
from presence_core.devctl.adapters import RUN_MARKER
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
        s.add_argument("--allowed-path", action="append", required=True, help="glob a changed file must match")
        a = sub.add_parser("approve", help="the owner, at a terminal, with the owner's database role (E-061)")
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
        sub.add_parser("cleanup", help="stop orphaned processes and sandboxes, remove stale worktrees (R0-012)")
        sub.add_parser("ready", help="list tasks whose dependencies are done")
        sh = sub.add_parser("show")
        sh.add_argument("run", type=UUID)

    def handle(self, *args: Any, **options: Any) -> None:
        action = options["action"]
        # The approval record is the only authority for a subscription run, so only the owner's role may write
        # one (the runtime role cannot), from a terminal, outside any worker. The controller must not hold that
        # role: a process that drives workers never has the credential that approves them.
        # shortcut: a TTY and the owner's password are presence, not identity; R0-004's operator sign-in plus a
        # dedicated approver role replace this.
        if action == "approve":
            if not sys.stdin.isatty() or RUN_MARKER in os.environ:
                raise CommandError("approve needs the owner at a terminal, outside any development run")
            if "migrator" not in connections.databases:
                # Asked for at the terminal, not read from the environment, so it never sits in /proc/<pid>/environ.
                password = getpass.getpass("Owner database password (presence_migrator): ")
                owner = {**connections.databases["default"], "USER": "presence_migrator", "PASSWORD": password}
                connections.databases["migrator"] = owner
        elif action in ("run", "tick", "cleanup") and "migrator" in settings.DATABASES:
            raise CommandError("the controller must not hold the owner's database role; unset it for run and tick")
        config = dc.Config.from_settings()
        ctl = dc.Controller(config)
        try:
            if action == "submit":
                run = dc.submit(
                    config,
                    task_id=options["task"],
                    execution_profile_id=options["profile"],
                    gate_policy_id=options["gate_policy"],
                    started_by=options["started_by"],
                    allowed_paths=options["allowed_path"],
                )
                self.stdout.write(str(run.id))
            elif action == "approve":
                self.stdout.write(str(dc.approve(options["run"], f"operator:{options['operator']}", "migrator").id))
            elif action == "cancel":
                self.stdout.write(str(dc.request_cancel(options["run"], f"operator:{options['operator']}").id))
            elif action == "requeue":
                run = dc.requeue(options["run"], f"operator:{options['operator']}", options["profile"])
                self.stdout.write(f"{run.id} {run.state}")
            elif action == "run":
                # This process is the worker's supervisor, so it stays for as long as the run's own limits allow.
                self.stdout.write(ctl.run_until_settled(options["run"], timeout=float("inf")))
            elif action == "tick":
                live = [s for s in State if TRANSITIONS[s]]
                failed = False
                for run_id in DevelopmentRun.objects.filter(state__in=live).values_list("id", flat=True):
                    try:
                        self.stdout.write(f"{run_id} {ctl.step(run_id)}")
                    except Exception:
                        failed = True
                        dc.logger.exception("devctl.tick_step_failed", extra={"fields": {"run_id": str(run_id)}})
                if failed:
                    raise CommandError("one or more development runs failed during tick; see logs")
            elif action == "cleanup":
                self.stdout.write(json.dumps(ctl.cleanup_orphans()))
            elif action == "ready":
                self.stdout.write("\n".join(ctl.ready_tasks()))
            elif action == "show":
                self.stdout.write(json.dumps(dc.run_report(DevelopmentRun.objects.get(id=options["run"])), indent=2))
        except dc.Refused as e:
            raise CommandError(e.reason) from e
        finally:
            ctl.shutdown()  # never leave a worker without a driver
