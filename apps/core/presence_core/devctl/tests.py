"""R0-011 tests: lifecycle, leases, recovery, independent gates, worker conformance and the approval boundary.

Only the fake harness (fake_harness.py) runs here: never a real Claude Code, Prime or OpenHands process, and no
credentials. Each test builds a throwaway git repository with a broken calc.py for the worker to fix.
"""

import dataclasses
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest import mock

from django.core.management import CommandError, call_command
from django.db import DatabaseError, connections, transaction
from django.test import SimpleTestCase, tag
from django.utils import timezone
from jsonschema import Draft202012Validator, FormatChecker

from presence_core.ai.gateway import CredentialClass
from presence_core.ai.models import ExecutionProfile, Harness, RunApproval
from presence_core.devctl import controller as dc
from presence_core.devctl import fake_harness, git, sandbox
from presence_core.devctl.adapters import (
    ADAPTERS,
    RUN_MARKER,
    PrimeWorkerAdapter,
    _run_pids,
    kill_run_processes,
    marked_runs,
)
from presence_core.devctl.contracts import (
    TRANSITIONS,
    EventType,
    HandshakeError,
    InvalidTransition,
    Limits,
    RunSpec,
    State,
    WorkerStatus,
    check_transition,
)
from presence_core.devctl.models import DevelopmentEvent, DevelopmentRun, TaskLease, UsageRecord
from presence_core.devctl.taskgraph import depends_on, read_task_graph
from presence_core.observability import redact

OWNER = "migrator"
ROOT = Path(__file__).resolve().parents[4]
SCHEMA = json.loads((ROOT / "contracts/schemas/development-run.schema.json").read_text())
PROVENANCE_SCHEMA = json.loads((ROOT / "contracts/schemas/run-provenance.schema.json").read_text())
CLAUDE = "frontier-claude-code-subscription"
PRIME = "lowcost-prime-deepseek-api"
FIXTURE_ENV = {
    "GIT_AUTHOR_NAME": "Fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_NAME": "Fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
}
FILES = {
    ".github/protected-paths": "specs/*\n.github/*\n.claude/*\n.mcp.json\n",
    "AGENTS.md": "fixture\n",
    "docs/adrs/0001.md": "fixture\n",
    "specs/R9/R9-001-fixture.md": "# R9-001\n\n## Depends on\n- nothing\n\n## Goal\nFix calc.add.\n",
    "specs/R9/R9-002-next.md": "# R9-002\n\n## Depends on\n- R9-001 fixture\n\n## Goal\nLater.\n",
    "calc.py": "def add(a, b):\n    return a - b\n",
    "test_calc.py": "import calc\n\nassert calc.add(2, 3) == 5\n",
}


def make_repo(root: Path) -> Path:
    repo = root / "repo"
    for name, text in FILES.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    git.run(repo, "init", "-q", "-b", "main")
    git.run(repo, "add", "--all")
    git.run(repo, "commit", "-q", "-m", "fixture", env=FIXTURE_ENV)
    return repo


def fake(protocol: str) -> list[str]:
    return [sys.executable, fake_harness.__file__, "--protocol", protocol]


def alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def wait_for(path: Path, timeout: float = 20) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.read_text():
            return path.read_text()
        time.sleep(0.05)
    raise AssertionError(f"{path} never written")


class FixtureMixin(SimpleTestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="devctl-"))
        self.repo = make_repo(self.tmp)
        self.pidfile = self.tmp / "pids"
        self.config = dc.Config(
            repo=self.repo,
            work_root=self.tmp / "runs",
            harness_commands={"claude-code-agent-sdk": fake("claude"), "prime-agent": fake("prime")},
            gate_policies={"fixture": dc.GatePolicy(revision=1, commands=[[sys.executable, "test_calc.py"]])},
            worker_env={"FAKE_SCENARIO": "success", "FAKE_PIDFILE": str(self.pidfile)},
            commit_env=FIXTURE_ENV,
            allow_unsandboxed=True,  # the fake harness runs on the host; sandbox tests below opt back in
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def scenario(self, name: str, **changes: Any) -> dc.Config:
        return dataclasses.replace(self.config, worker_env={**self.config.worker_env, "FAKE_SCENARIO": name}, **changes)

    def spec(self, protocol: str, profile_model: str, reasoning: dict[str, Any], credential: str) -> RunSpec:
        workspace = self.tmp / "ws"
        if not workspace.exists():
            git.add_worktree(self.repo, workspace, "main")
        return RunSpec(
            run_id=str(uuid.uuid4()),
            task_contract="Fix calc.add.",
            workspace=workspace,
            session_dir=self.tmp / f"session-{uuid.uuid4().hex[:6]}",
            harness_version="2.1.331" if protocol == "claude" else "0.7.1",
            provider_model_id=profile_model,
            reasoning=reasoning,
            credential_class=credential,
            env={**self.config.worker_env},
        )


class ContractTests(SimpleTestCase):
    def test_every_state_has_a_rule_and_terminal_states_are_final(self) -> None:
        self.assertEqual(set(TRANSITIONS), set(State))
        check_transition(State.WORKER_RUNNING, State.VERIFYING)
        for bad in (
            (State.PLANNED, State.WORKER_RUNNING),
            (State.GATE_FAILED, State.READY),
            (State.READY, State.VERIFYING),
        ):
            with self.subTest(bad=bad), self.assertRaises(InvalidTransition):
                check_transition(*bad)

    def test_depends_on_reads_only_its_section(self) -> None:
        self.assertEqual(
            depends_on("## Depends on\n- R0-001 x\n- R0-006 y\n\n## Invariants\nR0-009\n"), ("R0-001", "R0-006")
        )
        self.assertEqual(depends_on("no section R0-001"), ())

    def test_profile_checks(self) -> None:
        def profile(version: str, credential: str, status: str = "CANDIDATE") -> ExecutionProfile:
            return ExecutionProfile(
                id="p", status=status, credential_class=credential, harness=Harness(id="prime-agent", version=version)
            )

        cases = [
            (profile("unpinned", CredentialClass.API), "operator:o", "harness_unpinned"),
            (profile("0.7.1", CredentialClass.OPERATOR_SUBSCRIPTION), "schedule:nightly", "unattended_subscription"),
            (profile("0.7.1", CredentialClass.API, "REJECTED"), "operator:o", "profile_status:REJECTED"),
        ]
        for p, started_by, reason in cases:
            with self.subTest(reason=reason), self.assertRaises(dc.Refused) as caught:
                dc._check_profile(p, started_by)
            self.assertEqual(caught.exception.reason, reason)
        dc._check_profile(profile("0.7.1", CredentialClass.API), "schedule:nightly")  # API runs may be unattended

    def test_operator_endpoints_refuse_everyone_without_operator_identity(self) -> None:
        run = uuid.uuid4()
        for method, url in (
            ("post", "/api/dev/runs"),
            ("get", f"/api/dev/runs/{run}"),
            ("post", f"/api/dev/runs/{run}/cancel"),
            ("post", f"/api/dev/runs/{run}/resume"),
        ):
            with self.subTest(url=url):
                self.assertEqual(getattr(self.client, method)(url).status_code, 403)


class SandboxTests(SimpleTestCase):
    """R0-012: profiles, policies, the credential sweep and the artifact scrub. No container is started here."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sandbox-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_records_load_by_exact_revision(self) -> None:
        profile = sandbox.load_profile(ROOT, "dev-worker@1")
        self.assertEqual((profile["runtime"], profile["docker_socket"]), ("runsc", False))
        self.assertEqual(Limits(**profile["limits"]).wall_seconds, 7200)
        self.assertEqual(sandbox.load_gate_policy(ROOT, "r0-default@2").revision, 2)
        for ref in ("dev-worker", "dev-worker@0", "../x@1", "dev-worker@9"):
            with self.subTest(ref=ref), self.assertRaises(sandbox.SandboxError):
                sandbox.load_profile(ROOT, ref)

    def test_sweep_finds_credentials_but_not_the_harness_login(self) -> None:
        files = [".env", ".env.example", ".ssh/id_ed25519", "deploy.pem", ".claude/.credentials.json", "ok.py"]
        for name in files:
            (self.tmp / name).parent.mkdir(parents=True, exist_ok=True)
            (self.tmp / name).write_text("x")
        env = {"PATH": "/usr/bin", "ANTHROPIC_API_KEY": "x", "NOTE": "token sk-" + "a" * 24}
        login = str(self.tmp / ".claude/.credentials.json")
        found = sandbox.credential_sweep(env, [self.tmp], login, sockets=())
        expected = ["env:ANTHROPIC_API_KEY", "env:NOTE", f"file:{self.tmp}/.env", f"file:{self.tmp}/.ssh/id_ed25519"]
        self.assertEqual(found, sorted([*expected, f"file:{self.tmp}/deploy.pem"]))
        self.assertIn(f"file:{login}", sandbox.credential_sweep({}, [self.tmp], None, sockets=()))  # no exemption

    def test_sweep_fails_closed_on_what_it_cannot_read(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root reads everything")
        locked = self.tmp / "locked"
        locked.mkdir()
        locked.chmod(0)
        try:
            self.assertEqual(sandbox.credential_sweep({}, [self.tmp], sockets=()), [f"unreadable:{locked}"])
        finally:
            locked.chmod(0o700)

    def test_scrub_removes_a_whole_private_key_block(self) -> None:
        body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC"
        (self.tmp / "transcript.txt").write_text(
            f"before\n-----BEGIN PRIVATE KEY-----\n{body}\n-----END PRIVATE KEY-----\nafter"
        )
        (self.tmp / "clean.txt").write_text("nothing here")
        self.assertEqual(sandbox.scrub_artifacts(self.tmp, redact), {"transcript.txt": 1})
        text = (self.tmp / "transcript.txt").read_text()
        self.assertNotIn(body, text)
        self.assertTrue(text.startswith("before") and text.endswith("after"))

    def test_scrub_fails_closed_when_unreadable_artifact_cannot_be_removed(self) -> None:
        from unittest.mock import patch

        target = self.tmp / "opaque.bin"
        target.write_bytes(b"\x80\x81\x82")
        with (
            patch.object(Path, "unlink", side_effect=PermissionError("denied")),
            self.assertRaises(sandbox.SandboxError),
        ):
            sandbox.scrub_artifacts(self.tmp, redact)


class WorkerConformanceTests(FixtureMixin):
    """The same checks against both adapters, through the fake harness only."""

    PROTOCOLS = {
        "claude": (fake("claude"), "claude-opus-5-5", {"effort": "high"}, CredentialClass.OPERATOR_SUBSCRIPTION),
        "prime": (fake("prime"), "deepseek-v4.1-flash", {"effort": "high"}, CredentialClass.API),
    }

    def adapter(self, protocol: str, scenario: str) -> tuple[Any, RunSpec]:
        command, model, reasoning, credential = self.PROTOCOLS[protocol]
        adapter = ADAPTERS["claude-code-agent-sdk" if protocol == "claude" else "prime-agent"](command)
        spec = self.spec(protocol, model, reasoning, credential)
        spec = dataclasses.replace(spec, env={**spec.env, "FAKE_SCENARIO": scenario})
        return adapter, spec

    def drain(self, adapter: Any, timeout: float = 20) -> list[Any]:
        events: list[Any] = []
        deadline = time.monotonic() + timeout
        while adapter.get_state() in (WorkerStatus.STARTING, WorkerStatus.RUNNING) and time.monotonic() < deadline:
            events += adapter.stream_events(wait=0.05)
        return events + list(adapter.stream_events())

    def test_success_reports_events_usage_and_changes(self) -> None:
        for protocol in self.PROTOCOLS:
            with self.subTest(protocol=protocol):
                adapter, spec = self.adapter(protocol, "success")
                session = adapter.start(spec)
                events = self.drain(adapter)
                types = [e.type for e in events]
                self.assertEqual(adapter.get_state(), WorkerStatus.FINISHED)
                self.assertEqual(types[0], EventType.RUN_STARTED)
                self.assertIn(EventType.RUN_FINISHED, types)
                self.assertIn(EventType.TOOL_STARTED, types)
                usage = adapter.get_usage()["parent"].to_json()
                self.assertEqual(usage["input_tokens"], {"value": 200, "grade": "B"})
                self.assertEqual(usage["harness_cache_tokens"]["grade"], "X")  # never invented
                self.assertEqual(adapter.get_measures()["parent"]["reasoning_tokens"]["grade"], "X")
                self.assertEqual(adapter.collect_changed_files(), ["calc.py"])
                self.assertTrue((spec.session_dir.parent / "events.jsonl").read_text())
                self.assertTrue(adapter.stop_tree())
                self.assertEqual(adapter.session_id, session)
                git.run(spec.workspace, "reset", "-q", "--hard")

    def test_events_log_refuses_planted_symlink_and_kill_tolerates_permission_error(self) -> None:
        from unittest.mock import MagicMock, patch

        adapter, spec = self.adapter("claude", "success")
        target = self.tmp / "outside.log"
        target.write_text("untouched", encoding="utf-8")
        events_link = spec.session_dir.parent / "events.jsonl"
        events_link.unlink(missing_ok=True)
        os.symlink(target, events_link)
        try:
            with self.assertRaises(OSError):
                adapter.start(spec)
            self.assertEqual(target.read_text(encoding="utf-8"), "untouched")
        finally:
            events_link.unlink(missing_ok=True)
        # Under sudo run-sandbox, killpg raises PermissionError; kill_run_processes must not crash (review N3).
        proc = MagicMock()
        proc.poll.return_value = 0
        with (
            patch("presence_core.devctl.adapters.os.killpg", side_effect=PermissionError("root sudo")),
            patch("presence_core.devctl.adapters._run_pids", return_value=[]),
        ):
            self.assertTrue(kill_run_processes("run-perm", 999999, grace=0.05, proc=proc))

    def test_handshake_fails_closed(self) -> None:
        cases = [("claude", s) for s in ("wrong_version", "wrong_model", "wrong_cwd")]
        cases += [("prime", s) for s in ("wrong_version", "wrong_model", "wrong_cwd", "stale_children")]
        for protocol, scenario in cases:
            with self.subTest(protocol=protocol, scenario=scenario):
                adapter, spec = self.adapter(protocol, scenario)
                with self.assertRaises(HandshakeError):
                    adapter.start(spec)
                self.assertEqual(adapter.get_state(), WorkerStatus.STOPPED)
                self.assertEqual(_run_pids(spec.run_id, adapter.pgid), [])

    def test_wrong_credential_source_fails_closed(self) -> None:
        adapter, spec = self.adapter("claude", "success")
        spec = dataclasses.replace(spec, env={**spec.env, "FAKE_API_KEY_SOURCE": "ANTHROPIC_API_KEY"})
        with self.assertRaises(HandshakeError) as caught:
            adapter.start(spec)  # a subscription profile must not silently run on an API key, or the reverse
        self.assertIn("credential_source", str(caught.exception))

    def test_stop_tree_kills_escaped_descendants(self) -> None:
        for protocol in self.PROTOCOLS:
            with self.subTest(protocol=protocol):
                self.pidfile.unlink(missing_ok=True)
                adapter, spec = self.adapter(protocol, "hang")
                adapter.start(spec)
                worker, grandchild = map(int, wait_for(self.pidfile).split())
                self.assertTrue(alive(grandchild))
                self.assertTrue(adapter.stop_tree(grace=2))
                self.assertFalse(alive(worker))
                self.assertFalse(alive(grandchild))  # left the process group, found by the run marker

    def test_limit_and_children_are_reported(self) -> None:
        for protocol in self.PROTOCOLS:
            with self.subTest(protocol=protocol, scenario="rate_limit"):
                adapter, spec = self.adapter(protocol, "rate_limit")
                adapter.start(spec)
                events = self.drain(adapter)
                self.assertEqual(adapter.get_state(), WorkerStatus.LIMIT_REACHED)
                self.assertIn(EventType.LIMIT_REACHED, [e.type for e in events])
                adapter.stop_tree()
            with self.subTest(protocol=protocol, scenario="children"):
                adapter, spec = self.adapter(protocol, "children")
                adapter.start(spec)
                events = self.drain(adapter)
                self.assertEqual(len(adapter.get_children()), 3)
                self.assertEqual([e.type for e in events].count(EventType.CHILD_CREATED), 3)
                adapter.stop_tree()

    def test_prime_argv_disables_self_refinement(self) -> None:
        _, spec = self.adapter("prime", "success")
        self.assertIn("--no-self-refine", PrimeWorkerAdapter(["prime-agent"]).argv(spec, "s", resume=False))


@tag("integration")
class ControllerTests(FixtureMixin):
    databases = {"default", "migrator"}

    def tearDown(self) -> None:
        runs = list(DevelopmentRun.objects.using(OWNER).filter(task_id__startswith="R9-"))
        for run in runs:
            kill_run_processes(str(run.id), run.process_group_id)
        ids = [r.id for r in runs]
        for model in (DevelopmentEvent, UsageRecord, TaskLease):
            model.objects.using(OWNER).filter(run_id__in=ids).delete()
        DevelopmentRun.objects.using(OWNER).filter(id__in=ids).delete()
        RunApproval.objects.using(OWNER).filter(task_id__startswith="R9-").delete()
        super().tearDown()

    def submit(
        self, profile: str = PRIME, task: str = "R9-001", config: dc.Config | None = None, **kw: Any
    ) -> DevelopmentRun:
        run = dc.submit(
            config or self.config,
            task_id=task,
            execution_profile_id=profile,
            gate_policy_id="fixture",
            started_by=kw.pop("started_by", "operator:owner"),
            allowed_paths=kw.pop("allowed_paths", ["*"]),
            **kw,
        )
        if profile == CLAUDE:
            dc.approve(run.id, "operator:owner", OWNER)  # the owner's role; the runtime role cannot (E-061)
        return run

    def settle(self, run: DevelopmentRun, config: dc.Config | None = None) -> DevelopmentRun:
        dc.Controller(config or self.config).run_until_settled(run.id, timeout=60)
        run.refresh_from_db()
        return run

    def transitions(self, run: DevelopmentRun) -> list[str]:
        with connections[OWNER].cursor() as cursor:
            cursor.execute(
                "SELECT detail->>'to' FROM audit.platform_event WHERE development_run_id = %s "
                "AND action = 'devctl.transition' ORDER BY occurred_at, id",
                [str(run.id)],
            )
            return [row[0] for row in cursor.fetchall()]

    def test_both_workers_reach_merge_candidate_with_independent_gates(self) -> None:
        for profile in (PRIME, CLAUDE):
            with self.subTest(profile=profile):
                run = self.settle(self.submit(profile))
                self.assertEqual(run.state, State.MERGE_CANDIDATE, run.state_reason)
                self.assertEqual(run.result["gates"][0]["exit_code"], 0)
                self.assertEqual(run.result["changed_files"], ["calc.py"])
                branch = run.result["candidate"]["branch"]
                self.assertEqual(git.show(self.repo, branch, "calc.py"), fake_harness.FIX.encode())
                self.assertEqual(
                    self.transitions(run),
                    [
                        "READY",
                        "LEASED",
                        "WORKSPACE_READY",
                        "WORKER_RUNNING",
                        "VERIFYING",
                        "REVIEWING",
                        "INTEGRATING",
                        "MERGE_CANDIDATE",
                    ],
                )
                usage = dc.aggregate_usage(run)
                self.assertEqual(len(usage["worker_parent"]), 1)
                self.assertEqual(usage["external"][0]["measures"]["wall_seconds"]["grade"], "C")
                controller_usage = usage["controller"][0]["usage"]
                self.assertEqual(controller_usage["model_calls"], {"value": 0, "grade": "A"})  # E-041
                self.assertFalse(TaskLease.objects.filter(run=run, released_at__isnull=True).exists())
                self.assertFalse((self.config.work_root / str(run.id) / "workspace").exists())
                self.assertEqual(run.pins["harness_version"], "2.1.331" if profile == CLAUDE else "0.7.1")
                self.assertTrue(run.spec_sha256 and run.start_commit and run.authority_revision["adrs_tree"])
                report = dc.run_report(run)
                Draft202012Validator(SCHEMA, format_checker=FormatChecker()).validate(report)
                self.assertEqual(report["usage"]["controller"][0]["usage"]["model_calls"]["value"], 0)
                types = list(DevelopmentEvent.objects.filter(run=run).values_list("type", flat=True))
                self.assertIn(EventType.RUN_FINISHED, types)
                record = Path(report["provenance_ref"])
                provenance = json.loads(record.read_text())
                Draft202012Validator(PROVENANCE_SCHEMA, format_checker=FormatChecker()).validate(provenance)
                self.assertEqual(provenance["final_state"], State.MERGE_CANDIDATE)
                self.assertEqual(provenance["sandbox_profile_id"], sandbox.UNSANDBOXED)
                self.assertTrue(provenance["diff_sha256"])
                self.assertEqual(run.result["provenance"]["sha256"], hashlib.sha256(record.read_bytes()).hexdigest())

    def test_subscription_run_never_starts_without_recorded_approval(self) -> None:
        submit: dict[str, Any] = {"task_id": "R9-001", "gate_policy_id": "fixture", "allowed_paths": ["*"]}
        with self.assertRaises(dc.Refused) as caught:
            dc.submit(self.config, execution_profile_id=CLAUDE, started_by="schedule:nightly", **submit)
        self.assertEqual(caught.exception.reason, "unattended_subscription")
        with self.assertRaises(dc.Refused) as caught:
            dc.submit(
                self.config, execution_profile_id=PRIME, started_by="operator:owner", **submit | {"allowed_paths": []}
            )
        self.assertEqual(caught.exception.reason, "no_allowed_paths")
        # Anyone can write "operator:x" on submit; without an approval record the run never reaches LEASED, and an
        # approval for another run or another profile does not count.
        run = dc.submit(self.config, execution_profile_id=CLAUDE, started_by="operator:x", **submit)
        other = dc.submit(self.config, execution_profile_id=CLAUDE, started_by="operator:x", **submit)
        dc.approve(other.id, "operator:owner", OWNER)
        RunApproval.objects.using(OWNER).create(
            task_id=run.task_id,
            run_id=run.id,
            execution_profile_id=PRIME,
            approved_by="operator:owner",
            expires_at=timezone.now() + timedelta(hours=1),
        )
        run = self.settle(run)
        self.assertEqual((run.state, run.state_reason), (State.READY, "awaiting_operator_approval"))
        self.assertNotIn(State.LEASED, self.transitions(run))
        # An approval that expired before launch blocks the run at WORKSPACE_READY instead of launching it.
        approval = dc.approve(run.id, "operator:owner", OWNER)
        ctl = dc.Controller(self.config)
        ctl.step(run.id)
        ctl.step(run.id)  # LEASED -> WORKSPACE_READY
        run.refresh_from_db()
        self.assertEqual(run.approval_id, approval.id)
        RunApproval.objects.using(OWNER).filter(run_id=run.id).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(ctl.step(run.id), State.BLOCKED)
        self.assertNotIn(State.WORKER_RUNNING, self.transitions(run))

    def test_approvals_come_only_from_the_owner_at_a_terminal(self) -> None:
        run = uuid.uuid4()
        tty = mock.Mock(isatty=lambda: True)
        cases = [
            ("not a terminal", io.StringIO(), {}),
            ("inside a run", tty, {RUN_MARKER: str(run)}),
        ]
        for name, stdin, env in cases:
            with self.subTest(name), mock.patch("sys.stdin", stdin), mock.patch.dict(os.environ, env):
                with self.assertRaisesRegex(CommandError, "terminal"):
                    call_command("devctl", "approve", str(run), "--operator", "owner")
        # The process that drives workers must not hold the owner's role (tests run with it configured).
        for action in (["tick"], ["run", str(run)]):
            with self.subTest(action=action), self.assertRaisesRegex(CommandError, "owner's database role"):
                call_command("devctl", *action)
        with self.assertRaises(DatabaseError), transaction.atomic():
            RunApproval.objects.create(task_id="R9-001", approved_by="operator:x", expires_at=timezone.now())

    def test_real_approve_command_passes_the_role_guard_and_needs_a_terminal(self) -> None:
        # Not call_command: `manage.py test` is exempt from R0-003's guard, so only a real process shows it.
        manage = Path(__file__).resolve().parents[2] / "manage.py"
        env = {k: v for k, v in os.environ.items() if k != RUN_MARKER}
        env["PRESENCE_DB_MIGRATOR_PASSWORD"] = env.get("PRESENCE_DB_MIGRATOR_PASSWORD") or "unused"
        argv = [sys.executable, str(manage), "devctl", "approve", str(uuid.uuid4()), "--operator", "owner"]
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, env=env, capture_output=True, text=True, timeout=60)  # noqa: S603
        self.assertNotEqual(done.returncode, 0)
        self.assertNotIn("ImproperlyConfigured", done.stderr)
        self.assertIn("approve needs the owner at a terminal", done.stderr)

    def test_worker_claims_are_not_trusted(self) -> None:
        cases: list[tuple[str, State, str, dict[str, Any]]] = [
            ("false_success", State.GATE_FAILED, "gate_failed", {}),
            ("tamper", State.GATE_FAILED, "protected_path_modified", {}),
            ("outside_paths", State.REVIEW_FAILED, "outside_allowed_paths:other.py", {"allowed_paths": ["calc.py"]}),
            ("wrong_model", State.WORKER_FAILED, "handshake:model:'some-other-model'", {}),
        ]
        for scenario, state, reason, kw in cases:
            with self.subTest(scenario=scenario):
                config = self.scenario(scenario)
                run = self.settle(self.submit(config=config, **kw), config)
                self.assertEqual((run.state, run.state_reason), (state, reason))
                self.assertFalse(TaskLease.objects.filter(run=run, released_at__isnull=True).exists())
        # The worker could edit the spec in its own workspace, but the contract at the base is untouched.
        self.assertEqual(
            git.show(self.repo, "main", "specs/R9/R9-001-fixture.md"), FILES["specs/R9/R9-001-fixture.md"].encode()
        )

    def test_limit_then_resume_same_session_or_reroute(self) -> None:
        config = self.scenario("rate_limit")
        run = self.settle(self.submit(CLAUDE, config=config), config)
        self.assertEqual(run.state, State.BUDGET_EXHAUSTED)
        self.assertTrue(run.state_reason.startswith("rate_limit:five_hour"))
        self.assertEqual(len(dc.aggregate_usage(run)["worker_parent"]), 1)
        session = run.worker_session_id
        dc.requeue(run.id, "operator:owner")
        run = self.settle(run, config)  # the fake finishes when resumed
        self.assertEqual((run.state, run.worker_session_id), (State.MERGE_CANDIDATE, session))

        run = self.settle(self.submit(CLAUDE, config=config), config)
        self.assertIsNotNone(run.approval_id)
        run = dc.requeue(run.id, "operator:owner", PRIME)  # reroute: a fresh Prime session in the same workspace
        self.assertIsNone(run.approval_id)  # an approval names one profile
        run = self.settle(run, self.config)
        self.assertEqual(run.state, State.MERGE_CANDIDATE, run.state_reason)
        self.assertEqual(run.pins["harness"], "prime-agent")
        self.assertNotEqual(run.worker_session_id, session)

    def test_reroute_to_a_subscription_profile_needs_a_fresh_approval(self) -> None:
        config = self.scenario("rate_limit")
        run = self.settle(self.submit(PRIME, config=config), config)
        self.assertEqual(run.state, State.BUDGET_EXHAUSTED)
        dc.requeue(run.id, "operator:owner", CLAUDE)
        run = self.settle(run, self.config)
        self.assertEqual(
            (run.state, run.state_reason, run.approval_id), (State.READY, "awaiting_operator_approval", None)
        )
        approval = dc.approve(run.id, "operator:owner", OWNER)
        run = self.settle(run, self.config)
        self.assertEqual((run.state, run.approval_id), (State.MERGE_CANDIDATE, approval.id))

    def test_resume_is_refused_after_the_worker_touched_harness_settings(self) -> None:
        config = self.scenario("settings_then_limit")
        run = self.settle(self.submit(CLAUDE, config=config), config)
        self.assertEqual(run.state, State.BUDGET_EXHAUSTED)
        dc.requeue(run.id, "operator:owner")
        run = self.settle(run, config)
        self.assertEqual((run.state, run.state_reason), (State.WORKER_FAILED, "resume_refused:protected_path_modified"))
        self.assertEqual(run.result["protected_touched"], [".claude/settings.json"])
        self.assertEqual(DevelopmentEvent.objects.filter(run=run, type=EventType.RUN_STARTED).count(), 1)

    def test_gates_get_a_fresh_home(self) -> None:
        check = "import os, sys; sys.exit(0 if os.path.basename(os.environ['HOME']).startswith('gate-home-') else 1)"
        policy = dc.GatePolicy(revision=1, commands=[[sys.executable, "-c", check]])
        config = dataclasses.replace(self.config, gate_policies={"fixture": policy})
        run = self.settle(self.submit(config=config), config)
        self.assertEqual(run.state, State.MERGE_CANDIDATE, run.state_reason)
        self.assertEqual(list(self.config.work_root.glob("*/gate-home-*")), [])

    def test_child_and_wall_limits_stop_the_worker(self) -> None:
        run = self.settle(self.submit(config=self.scenario("children")), self.scenario("children"))
        self.assertEqual((run.state, run.state_reason), (State.BUDGET_EXHAUSTED, "limit:children"))
        self.assertEqual(len(dc.aggregate_usage(run)["worker_child"]), 3)

        config = self.scenario("hang")
        run = self.settle(self.submit(config=config, limits=Limits(wall_seconds=1)), config)
        self.assertEqual((run.state, run.state_reason), (State.TIMED_OUT, "limit:wall_seconds"))
        for pid in map(int, wait_for(self.pidfile).split()):
            self.assertFalse(alive(pid))

    def test_cancel_stops_the_whole_tree(self) -> None:
        config = self.scenario("hang")
        run = self.submit(config=config)
        ctl = dc.Controller(config)
        while ctl.step(run.id) != State.WORKER_RUNNING:
            pass
        pids = list(map(int, wait_for(self.pidfile).split()))
        dc.request_cancel(run.id, "operator:owner")
        self.assertEqual(ctl.step(run.id), State.CANCELLED)
        for pid in pids:
            self.assertFalse(alive(pid))
        self.assertFalse(TaskLease.objects.filter(run=run, released_at__isnull=True).exists())

    def test_one_lease_per_task_and_recovery_resumes_without_duplicate(self) -> None:
        config = self.scenario("hang")
        first, second = self.submit(config=config), self.submit(config=config)
        lost = dc.Controller(config)
        while lost.step(first.id) != State.WORKER_RUNNING:
            pass
        old_pids = list(map(int, wait_for(self.pidfile).split()))
        self.assertEqual(dc.Controller(config).run_until_settled(second.id), State.READY)
        self.assertEqual(DevelopmentRun.objects.get(id=second.id).state_reason, "lease_held")

        other = dc.Controller(config)
        self.assertEqual(other.step(first.id), State.WORKER_RUNNING)  # live lease: never a second worker
        self.assertTrue(all(alive(p) for p in old_pids))
        TaskLease.objects.using(OWNER).filter(run_id=first.id).update(expires_at=timezone.now() - timedelta(seconds=1))
        session = DevelopmentRun.objects.get(id=first.id).worker_session_id
        run = self.settle(first, config)
        self.assertEqual((run.state, run.worker_session_id), (State.MERGE_CANDIDATE, session))
        self.assertFalse(any(alive(p) for p in old_pids))
        self.assertIn(State.ORPHANED, self.transitions(run))
        # Only the resume's start is stored (the lost controller never drained its worker), and nothing else started.
        self.assertEqual(DevelopmentEvent.objects.filter(run=run, type=EventType.RUN_STARTED).count(), 1)

    def test_dependencies_and_spec_pinning(self) -> None:
        later = self.submit(task="R9-002")
        self.assertEqual(self.settle(later).state_reason, "waiting:R9-001")
        self.assertEqual(dc.Controller(self.config).ready_tasks(), ["R9-001"])
        self.assertEqual(read_task_graph(self.repo, "main").tasks["R9-002"].depends_on, ("R9-001",))

        run = self.submit()
        spec = self.repo / "specs/R9/R9-001-fixture.md"
        spec.write_text(spec.read_text() + "\nChanged.\n")
        git.run(self.repo, "commit", "-q", "-am", "change spec", env=FIXTURE_ENV)
        run = self.settle(run)
        self.assertEqual((run.state, run.state_reason), (State.BLOCKED, "spec_changed"))

    def test_controller_llm_calls_raise_an_alert(self) -> None:
        run = self.submit()
        self.assertFalse(dc.controller_llm_alert(run, 0))
        with self.assertLogs("presence.devctl", "ERROR"):
            self.assertTrue(dc.controller_llm_alert(run, 2))
        with connections[OWNER].cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM audit.platform_event WHERE development_run_id = %s AND action = %s",
                [str(run.id), "devctl.controller_llm_alert"],
            )
            self.assertEqual(cursor.fetchone()[0], 1)

    def test_runtime_role_cannot_delete_run_records(self) -> None:
        run = self.submit()
        for table in ("developmentrun", "tasklease", "developmentevent", "usagerecord"):
            with self.subTest(table=table), self.assertRaises(DatabaseError), transaction.atomic():
                connections["default"].cursor().execute(f"DELETE FROM presence_core_{table}")
        self.assertTrue(DevelopmentRun.objects.filter(id=run.id).exists())

    def test_a_run_needs_a_verified_sandbox(self) -> None:
        strict = dataclasses.replace(self.config, allow_unsandboxed=False)
        with self.assertRaises(dc.Refused) as caught:
            self.submit(config=strict)
        self.assertEqual(caught.exception.reason, "no_sandbox_profile")
        # A run submitted without a sandbox cannot start under a controller that requires one.
        run = self.settle(self.submit(), strict)
        self.assertEqual((run.state, run.state_reason), (State.BLOCKED, "sandbox_unverified:no_sandbox_profile"))

        failing = [sys.executable, "-c", "import sys; print('{}'); sys.exit(3)"]
        bad_json = [sys.executable, "-c", "print('{}')"]
        incomplete = [
            sys.executable,
            "-c",
            'print(\'{"ok": true, "credential_class": "api", "checks": {"credential_sweep": {"ok": true}}}\')',
        ]
        wrong_class = [
            sys.executable,
            "-c",
            'print(\'{"ok": true, "credential_class": "subscription", "checks": {"credential_sweep": {"ok": true}}}\')',
        ]
        full_api_evidence = json.dumps(
            {
                "ok": True,
                "credential_class": "api",
                "checks": {
                    name: {"ok": True}
                    for name in (
                        "credential_sweep",
                        "gate_home_isolated",
                        "read_only_root",
                        "no_runtime_sockets",
                        "not_root",
                        "proxy_configured",
                        "unreachable:169.254.169.254:80",
                        "unreachable:10.77.10.30:5432",
                        "unreachable:10.77.10.20:8000",
                        "unreachable:10.77.20.1:22",
                        "unreachable:10.77.20.1:8006",
                        "unreachable:10.88.0.1:22",
                        "unreachable:10.88.1.1:22",
                        "unreachable:10.77.10.40:8080",
                        "unreachable:10.77.10.40:8188",
                        "egress_denied:example.com",
                    )
                },
            }
        )
        ok = [sys.executable, "-c", f"print({full_api_evidence!r})"]
        cases: list[tuple[list[str] | tuple[str, ...], dict[str, str], str]] = [
            (failing, {}, "sandbox_unverified:verify_exit:3"),
            (bad_json, {}, "sandbox_unverified:bad_evidence:contract"),
            (wrong_class, {}, "sandbox_unverified:bad_evidence:credential_class"),
            (incomplete, {}, "sandbox_unverified:bad_evidence:missing_checks"),
            (ok, {"ANTHROPIC_API_KEY": "x"}, "sandbox_unverified:credentials:env:ANTHROPIC_API_KEY"),
            ((), {}, "sandbox_unverified:no_verify_command"),
        ]
        for verify_cmd, env, reason in cases:
            with self.subTest(reason=reason):
                config = dataclasses.replace(
                    self.config,
                    sandbox_profile="dev-worker@1",
                    allow_unsandboxed=False,
                    worker_env={**self.config.worker_env, **env},
                    sandbox_verify=verify_cmd,
                )
                run = self.settle(self.submit(config=config), config)
                self.assertEqual(
                    (run.sandbox_profile_id, run.state, run.state_reason), ("dev-worker@1", State.BLOCKED, reason)
                )
                self.assertNotIn(State.WORKER_RUNNING, self.transitions(run))
        evidence = self.config.work_root / str(run.id) / "sandbox-evidence.json"
        self.assertFalse(evidence.exists())  # no verify command ran for the last case
        # A profile revision change after submission blocks the run; it never runs under unpinned rules.
        newer = dataclasses.replace(config, sandbox_profile="dev-worker@2", sandbox_verify=ok)
        run = self.settle(self.submit(config=dataclasses.replace(newer, sandbox_profile="dev-worker@1")), newer)
        self.assertEqual(run.state_reason, "sandbox_unverified:profile_changed")

    def test_failed_sandbox_stop_moves_run_to_orphaned_not_verifying(self) -> None:
        config = dataclasses.replace(self.config, sandbox_stop=[sys.executable, "-c", "import sys; sys.exit(1)"])
        run = self.settle(self.submit(config=config), config)
        self.assertEqual(run.state, State.ORPHANED)
        self.assertIn("tree_survived", run.state_reason)
        self.assertNotIn(State.VERIFYING, self.transitions(run))

    def test_handshake_failure_stops_sandbox_and_marks_orphaned_if_stop_fails(self) -> None:
        stopped_file = self.tmp / "handshake-stopped"
        stop_ok = [sys.executable, "-c", f"from pathlib import Path; Path({str(stopped_file)!r}).write_text('ok')"]
        cfg_ok = dataclasses.replace(self.scenario("wrong_model"), sandbox_stop=stop_ok)
        run_ok = self.settle(self.submit(config=cfg_ok), cfg_ok)
        self.assertEqual(run_ok.state, State.WORKER_FAILED)
        self.assertTrue(stopped_file.exists())

        cfg_fail = dataclasses.replace(
            self.scenario("wrong_model"), sandbox_stop=[sys.executable, "-c", "import sys; sys.exit(1)"]
        )
        run_fail = self.settle(self.submit(config=cfg_fail), cfg_fail)
        self.assertEqual(run_fail.state, State.ORPHANED)
        self.assertIn("tree_survived", run_fail.state_reason)

    def test_gate_timeout_stops_sandbox_even_when_kill_raises_permission_error(self) -> None:
        stopped_file = self.tmp / "gate-timeout-stopped"
        stop_cmd = [sys.executable, "-c", f"from pathlib import Path; Path({str(stopped_file)!r}).write_text('ok')"]
        slow_policy = dc.GatePolicy(
            revision=1, commands=[[sys.executable, "-c", "import time; time.sleep(0.5)"]], timeout_seconds=1
        )
        config = dataclasses.replace(self.config, gate_policies={"fixture": slow_policy}, sandbox_stop=stop_cmd)
        real_popen = subprocess.Popen

        def fake_popen(args: Any, *rest: Any, **kwargs: Any) -> Any:
            proc = real_popen(args, *rest, **kwargs)
            if not any("time.sleep" in str(a) for a in args):
                return proc

            class _UnkillableProc:
                returncode = 0

                def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
                    if timeout == 1:
                        raise subprocess.TimeoutExpired(cmd="gate", timeout=1)
                    proc.kill()
                    out, err = proc.communicate(timeout=timeout)
                    return bytes(out or b""), bytes(err or b"")

                def kill(self) -> None:
                    raise PermissionError("root-owned sudo child")

            return _UnkillableProc()

        with mock.patch("presence_core.devctl.controller.subprocess.Popen", fake_popen):
            run = self.settle(self.submit(config=config), config)
        self.assertEqual((run.state, run.state_reason), (State.TIMED_OUT, "gate_timeout"))
        self.assertTrue(stopped_file.exists())

    def test_gates_run_as_pinned_and_through_the_gate_user_prefix(self) -> None:
        run = self.submit()
        changed = dc.GatePolicy(revision=2, commands=[[sys.executable, "test_calc.py"]])
        config = dataclasses.replace(self.config, gate_policies={"fixture": changed})
        run = self.settle(run, config)
        self.assertEqual((run.state, run.state_reason), (State.GATE_FAILED, "gate_policy_revision_changed"))

        marker = self.tmp / "ran-as-gate-user"
        config = dataclasses.replace(self.config, gate_run_as=["sh", "-c", 'touch "$0"; exec "$@"', str(marker)])
        run = self.settle(self.submit(config=config), config)
        self.assertEqual(run.state, State.MERGE_CANDIDATE, run.state_reason)
        self.assertTrue(marker.exists())

    def test_tool_call_and_cost_limits_end_the_run(self) -> None:
        for limits, reason in ((Limits(tool_calls=0), "limit:tool_calls"), (Limits(usd="0.0001"), "limit:usd")):
            for profile in (PRIME, CLAUDE):
                with self.subTest(reason=reason, profile=profile):
                    run = self.settle(self.submit(profile, limits=limits))
                    self.assertEqual((run.state, run.state_reason), (State.BUDGET_EXHAUSTED, reason))
                    self.assertNotIn(State.VERIFYING, self.transitions(run))

    def test_copied_licence_text_fails_review(self) -> None:
        policy = dc.GatePolicy(revision=1, commands=[[sys.executable, "test_calc.py"]])
        config = self.scenario("success", gate_policies={"fixture": policy})
        run = self.submit(config=config)
        ctl = dc.Controller(config)
        while ctl.step(run.id) != State.VERIFYING:
            pass
        workspace = self.config.work_root / str(run.id) / "workspace"
        calc = workspace / "calc.py"
        calc.write_text("# SPDX-License-Identifier: GPL-3.0-only\n" + calc.read_text())
        run = self.settle(run, config)
        self.assertEqual((run.state, run.state_reason), (State.REVIEW_FAILED, "foreign_licence_notice"))

    def test_kill_drill_controller_sigkill(self) -> None:
        """The controller dies mid-run (SIGKILL); cleanup stops its worker tree and the run resumes once."""
        config = self.scenario("hang")
        run = self.submit(config=config)
        connections.close_all()  # the child must not share the parent's database sockets
        child = os.fork()
        if child == 0:
            try:
                dc.Controller(config).run_until_settled(run.id, timeout=60)
            finally:
                os._exit(0)
        try:
            pids = list(map(int, wait_for(self.pidfile).split()))
            deadline = time.monotonic() + 20
            while DevelopmentRun.objects.get(id=run.id).state != State.WORKER_RUNNING:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
        finally:
            os.kill(child, signal.SIGKILL)
            os.waitpid(child, 0)
        self.assertTrue(all(alive(p) for p in pids))  # the worker tree outlived its controller
        ctl = dc.Controller(config)
        self.assertEqual(ctl.cleanup_orphans()["recovered"], 0)  # the lease is still live: nothing is touched
        self.assertTrue(all(alive(p) for p in pids))
        TaskLease.objects.using(OWNER).filter(run_id=run.id).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(ctl.cleanup_orphans()["recovered"], 1)
        self.assertFalse(any(alive(p) for p in pids))
        run = self.settle(run, config)
        self.assertEqual(run.state, State.MERGE_CANDIDATE, run.state_reason)
        self.assertIn(State.ORPHANED, self.transitions(run))
        self.assertNotIn(str(run.id), marked_runs())

    def test_kill_drill_worker_sigkill_and_stale_artifacts(self) -> None:
        """The worker dies (SIGKILL); the run fails, its escaped child is stopped and nothing is left behind."""
        config = self.scenario("hang")
        run = self.submit(config=config)
        ctl = dc.Controller(config)
        while ctl.step(run.id) != State.WORKER_RUNNING:
            pass
        worker, grandchild = map(int, wait_for(self.pidfile).split())
        os.kill(worker, signal.SIGKILL)
        ctl.run_until_settled(run.id, timeout=60)
        run.refresh_from_db()
        self.assertEqual(run.state, State.WORKER_FAILED)
        self.assertFalse(alive(grandchild))
        self.assertTrue(Path(run.result["provenance"]["path"]).exists())
        # A finished run's leftover worktree and a run directory past retention are both removed.
        stale = self.config.work_root / str(uuid.uuid4())
        stale.mkdir(parents=True)
        past = (timezone.now() - timedelta(days=1)).isoformat()
        (stale / "provenance.json").write_text(json.dumps({"retain_until": past}))
        git.add_worktree(self.repo, self.config.work_root / str(run.id) / "workspace", "main")
        counts = ctl.cleanup_orphans()
        self.assertEqual(
            counts | {"worktrees": 0},
            {"recovered": 0, "processes": 0, "sandboxes": 0, "worktrees": 0, "expired": 1, "errors": 0},
        )
        self.assertEqual(counts["worktrees"], 1)
        self.assertFalse(stale.exists())
        self.assertFalse((self.config.work_root / str(run.id) / "workspace").exists())

    def test_database_enforces_the_state_machine_and_pinned_columns(self) -> None:
        run = self.submit()
        dc.Controller(self.config).step(run.id)  # PLANNED -> READY
        table = "presence_core_developmentrun"
        refused = [
            f"UPDATE {table} SET state = 'MERGE_CANDIDATE' WHERE id = %s",  # skips every gate
            f"UPDATE {table} SET state = 'LEASED', started_by = 'operator:x' WHERE id = %s",  # pinned column
            f"UPDATE {table} SET spec_sha256 = '' WHERE id = %s",
            f"UPDATE {table} SET allowed_paths = '[\"*\"]' WHERE id = %s",
        ]
        for sql in refused:
            with self.subTest(sql=sql), self.assertRaises(DatabaseError), transaction.atomic():
                connections["default"].cursor().execute(sql, [str(run.id)])
        # Even along a valid edge, MERGE_CANDIDATE needs every gate passed and a candidate commit.
        with connections[OWNER].cursor() as cursor:
            cursor.execute(f"ALTER TABLE {table} DISABLE TRIGGER presence_core_devrun_guard")
            cursor.execute(f"UPDATE {table} SET state = 'INTEGRATING' WHERE id = %s", [str(run.id)])
            cursor.execute(f"ALTER TABLE {table} ENABLE TRIGGER presence_core_devrun_guard")
        for result in (
            "{}",
            '{"gates": [{"exit_code": 1}], "candidate": {"commit": "abc"}}',
            '{"gates": [{"exit_code": 0}]}',
        ):
            with self.subTest(result=result), self.assertRaises(DatabaseError), transaction.atomic():
                connections["default"].cursor().execute(
                    f"UPDATE {table} SET state = 'MERGE_CANDIDATE', result = %s WHERE id = %s", [result, str(run.id)]
                )
        with transaction.atomic():
            connections["default"].cursor().execute(
                f"UPDATE {table} SET state = 'MERGE_CANDIDATE', result = %s WHERE id = %s",
                ['{"gates": [{"exit_code": 0}], "candidate": {"commit": "abc"}}', str(run.id)],
            )
