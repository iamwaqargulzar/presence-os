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
import threading
import time
import uuid
from contextlib import nullcontext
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
from presence_core.devctl import adapters, fake_harness, git, sandbox
from presence_core.devctl import controller as dc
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
    handshake_mismatches,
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
        proc.pid, proc.returncode = 999999, None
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


class ProcessControlTests(SimpleTestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.spec = RunSpec(
            run_id=str(uuid.uuid4()),
            task_contract="test",
            workspace=self.root,
            session_dir=self.root / "session",
            harness_version="1",
            provider_model_id="fixture",
            reasoning={},
            credential_class=CredentialClass.API,
        )
        self.ready = {
            "type": "ready",
            "version": "1",
            "model": "fixture",
            "cwd": str(self.root),
            "session_dir": str(self.spec.session_dir),
            "session_id": "s",
            "children": [],
        }

    def worker(self, claude: bool = False) -> adapters.ProcessWorkerAdapter:
        worker = adapters.ClaudeCodeWorkerAdapter([]) if claude else PrimeWorkerAdapter([])
        worker.run = adapters._Run(self.spec, mock.Mock(), "s", status=WorkerStatus.RUNNING)
        return worker

    def child(self, code: str) -> PrimeWorkerAdapter:
        worker = PrimeWorkerAdapter([sys.executable, "-c", "import os, sys, time\n" + code])
        self.addCleanup(worker.terminate)
        return worker

    def test_scan_binary_stat_and_exclude_zombies(self) -> None:
        entry = self.root / "999999"
        entry.mkdir()
        (entry / "environ").write_bytes(f"{RUN_MARKER}=fixture\0".encode())
        with mock.patch.object(Path, "iterdir", return_value=[entry]):
            for state in (b"S", b"Z"):
                (entry / "stat").write_bytes(b"999999 (x)\xff\n) " + state + b" 2 834")
                self.assertEqual(_run_pids("fixture", None), [999999] if state == b"S" else [])
                self.assertEqual(marked_runs(), {"fixture"} if state == b"S" else set())

    def test_recovery_never_signals_unverified_or_reserved_groups(self) -> None:
        with (
            mock.patch.object(adapters, "_run_pids", return_value=[]) as scan,
            mock.patch.object(os, "killpg") as group,
            mock.patch.object(os, "kill") as single,
            mock.patch.object(os, "getpgid", return_value=222) as getpgid,
        ):
            for pgid in (-1, 0, 1, os.getpgrp()):
                getpgid.return_value = pgid
                scan.side_effect = [[777], []]
                self.assertTrue(kill_run_processes("fixture", pgid))
                single.assert_called_once_with(777, signal.SIGTERM)
                single.reset_mock()
                group.assert_not_called()
            getpgid.return_value = 222
            scan.side_effect = None
            self.assertTrue(kill_run_processes("fixture", 999999))
            single.assert_not_called()
            scan.side_effect = [[777], []]  # a marked escapee in a different group
            self.assertTrue(kill_run_processes("fixture", 999999))
            single.assert_called_once_with(777, signal.SIGTERM)
            group.assert_not_called()
            scan.side_effect = [[777], []]
            self.assertTrue(kill_run_processes("fixture", 222))
            group.assert_called_once_with(222, signal.SIGTERM)

    def test_stop_tree_kills_unmarked_child_after_leader_exits(self) -> None:
        pidfile = self.root / "child.pid"
        child = (
            "import os, signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "with open('child.pid', 'w') as f: f.write(str(os.getpid()))\n"
            f"print({json.dumps(self.ready)!r}, flush=True)\n"
            "time.sleep(15)"
        )
        worker = self.child(
            f"if os.fork(): os._exit(0)\nos.execl('/usr/bin/env', 'env', '-i', sys.executable, '-c', {child!r})"
        )
        worker.resume(self.spec, "s")
        run = worker._require()
        pid = int(pidfile.read_text())
        try:
            deadline = time.monotonic() + 3
            while alive(run.proc.pid) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(alive(run.proc.pid))
            self.assertTrue(alive(pid))
            self.assertEqual(os.getpgid(pid), run.proc.pid)
            self.assertNotIn(pid, _run_pids(self.spec.run_id, None))
            list(worker.stream_events(wait=0.05))
            self.assertIsNone(run.proc.returncode)
            with mock.patch.object(os, "killpg", wraps=os.killpg) as group:
                self.assertTrue(worker.stop_tree(grace=0.3))
                self.assertEqual(
                    group.call_args_list,
                    [mock.call(run.proc.pid, signal.SIGTERM), mock.call(run.proc.pid, signal.SIGKILL)],
                )
            self.assertFalse(alive(pid))
            self.assertEqual(run.proc.returncode, 0)
        finally:
            if alive(pid) and os.getpgid(pid) == run.proc.pid:
                os.kill(pid, signal.SIGKILL)

    def test_stop_tree_collects_final_usage_from_term_handler(self) -> None:
        worker = self.child(
            "import signal\n"
            "def finish(*args):\n"
            """    print('{"type":"message_end","usage":{"output":7}}', flush=True)\n"""
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, finish)\n"
            f"print({json.dumps(self.ready)!r}, flush=True)\n"
            "time.sleep(10)"
        )
        worker.resume(self.spec, "s")
        self.assertTrue(worker.stop_tree())
        list(worker.drain_final_events())
        self.assertEqual(worker.get_usage()["parent"].output_tokens.value, 7)
        self.assertEqual(worker._require().reader_error, "")

    def test_full_queue_at_eof_preserves_all_messages(self) -> None:
        worker = self.worker()
        run = worker._require()
        size = adapters.MAX_QUEUE_ITEMS
        run.proc.stdout = io.BytesIO(b'{"type":"turn_end"}\n' * (size - 1) + b'{"type":"agent_end"}\n')
        raw = io.StringIO()
        reader = threading.Thread(target=worker._read, args=(run, raw), daemon=True)
        self.addCleanup(run.stop_event.set)
        reader.start()
        deadline = time.monotonic() + 3
        while not raw.closed and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertTrue(raw.closed and run.lines.full())
        reader.join(0.1)
        self.assertTrue(reader.is_alive())  # EOF must wait for space
        events = list(worker.stream_events(wait=1))
        reader.join(1)
        self.assertFalse(reader.is_alive())
        events.extend(worker.drain_final_events())
        self.assertEqual(
            [event.type for event in events],
            [EventType.TURN_FINISHED] * (size - 1) + [EventType.RUN_FINISHED, EventType.WORKER_IDLE],
        )
        self.assertEqual((run.status, run.reader_error), (WorkerStatus.FINISHED, ""))
        self.assertTrue(run.lines.empty())

    def test_unexpected_reader_failure_is_not_clean_eof(self) -> None:
        worker = self.worker()
        run = worker._require()
        run.status = WorkerStatus.FINISHED
        run.proc.stdout = io.BytesIO(b'{"type":"turn_end"}\n')
        with mock.patch.object(adapters, "redact", side_effect=RuntimeError):
            worker._read(run, io.StringIO())
        self.assertEqual([e.type for e in worker.stream_events()], [EventType.WORKER_FAILED])
        self.assertEqual(run.reason, "stream:unexpected_reader_error")

    def test_claude_plain_content_and_nullable_usage(self) -> None:
        worker = self.worker(True)
        run = worker._require()
        for content in ("hello", None):
            self.assertEqual(worker.normalize({"type": "user", "message": {"content": content}}, run), [])
        usage = {
            "input_tokens": 0,
            "output_tokens": 3,
            "cache_read_input_tokens": None,
            "cache_creation_input_tokens": None,
        }
        worker.normalize({"type": "assistant", "message": {"id": "a", "usage": usage}}, run)
        worker.normalize({"type": "assistant", "message": {"id": "b", "usage": {"output_tokens": 4}}}, run)
        self.assertEqual(run.status, WorkerStatus.RUNNING)
        values = worker.get_usage()["parent"].to_json()
        self.assertEqual(values["input_tokens"], {"value": 0, "grade": "B"})
        self.assertEqual(values["output_tokens"], {"value": 7, "grade": "B"})
        for key in ("provider_cache_read_tokens", "provider_cache_write_tokens"):
            self.assertEqual(values[key], {"value": None, "grade": "X"})

    def test_prime_limit_survives_error_and_missing_usage(self) -> None:
        worker = self.worker()
        run = worker._require()
        worker.normalize({"type": "message_end", "usage": {"input": None}}, run)
        usage = worker.get_usage()["parent"].to_json()
        for key in ("input_tokens", "output_tokens", "provider_cache_read_tokens", "provider_cache_write_tokens"):
            self.assertEqual(usage[key], {"value": None, "grade": "X"})
        worker.normalize({"type": "limit", "reason": "quota"}, run)
        self.assertEqual(worker.normalize({"type": "error"}, run), [])
        self.assertEqual((run.status, run.reason), (WorkerStatus.LIMIT_REACHED, "limit:quota"))

    def test_repeated_jwt_prefix_redaction_is_bounded(self) -> None:
        text = "eyJ" * 30000
        start = time.perf_counter()
        self.assertEqual(redact(text), (text, 0))
        self.assertLess(time.perf_counter() - start, 1.0)
        self.assertEqual(redact("eyJabcde.abcde.abcde"), ("[REDACTED]", 1))

    def test_redaction_preserves_colliding_keys_and_checks_bytes(self) -> None:
        clean, hits = redact(
            {b"api_key": "hidden", "[REDACTED]#2": "kept", "sk-" + "a" * 32: "one", "sk-" + "b" * 32: "two"}
        )
        self.assertEqual(hits, 3)
        self.assertEqual(
            clean, {"api_key": "[REDACTED]", "[REDACTED]#2": "kept", "[REDACTED]": "one", "[REDACTED]#3": "two"}
        )

    def test_live_child_closing_stdout_does_not_block(self) -> None:
        worker = self.child(f"print({json.dumps(self.ready)!r}, flush=True)\nos.close(1)\ntime.sleep(3)")
        worker.resume(self.spec, "s")
        run = worker._require()
        self.assertIsNotNone(run.reader_thread)
        if run.reader_thread:
            run.reader_thread.join(1)
        start = time.monotonic()
        events = list(worker.stream_events(wait=0))
        self.assertLess(time.monotonic() - start, 1)
        self.assertIsNone(run.proc.poll())
        self.assertEqual(events[-1].type, EventType.WORKER_FAILED)
        self.assertEqual((run.status, run.reason), (WorkerStatus.FAILED, "eof_while_running"))

    def test_blocked_and_broken_opening_clean_up_process_and_reader(self) -> None:
        for broken in (False, True):
            worker = self.child("time.sleep(5)")
            with (
                self.subTest(broken=broken),
                mock.patch.object(adapters, "HANDSHAKE_SECONDS", 0.2),
                mock.patch.object(worker, "_read", wraps=worker._read) as read,
                mock.patch.object(os, "write", side_effect=BrokenPipeError) if broken else nullcontext(),
                self.assertRaises(HandshakeError) as caught,
            ):
                worker.start(dataclasses.replace(self.spec, task_contract="x" * (2 * adapters.MAX_LINE_BYTES)))
            self.assertEqual(str(caught.exception), "input_closed" if broken else "input_timeout")
            run = worker._require()
            self.assertTrue(read.call_args.args[1].closed)
            self.assertIsNotNone(run.proc.poll())
            self.assertTrue(run.proc.stdin and run.proc.stdin.closed)
            self.assertTrue(run.proc.stdout and run.proc.stdout.closed)
            self.assertTrue(run.reader_thread and not run.reader_thread.is_alive())

    def test_failed_reader_start_and_opening_exception_reap_child(self) -> None:
        for method in ("reader", "opening"):
            worker = self.child("time.sleep(5)")
            target = threading.Thread if method == "reader" else worker
            with (
                self.subTest(method=method),
                mock.patch.object(target, "start" if method == "reader" else "opening", side_effect=RuntimeError),
                self.assertRaises(RuntimeError),
            ):
                worker.start(self.spec)
            run = worker._require()
            self.assertIsNotNone(run.proc.poll())
            self.assertTrue(run.proc.stdout and run.proc.stdout.closed)
            self.assertTrue(run.proc.stdin and run.proc.stdin.closed)

    def test_pre_handshake_flood_cannot_extend_deadline(self) -> None:
        worker = self.child('while True: print(\'{"type":"noise"}\', flush=True)')
        with (
            mock.patch.object(adapters, "HANDSHAKE_SECONDS", 1.0),
            mock.patch.object(worker, "observed", wraps=worker.observed) as observed,
            self.assertRaises(HandshakeError) as failure,
        ):
            worker.start(self.spec)
        self.assertTrue(observed.called)
        self.assertIn("no_handshake", failure.exception.mismatches)
        self.assertIsNotNone(worker._require().proc.poll())

    def test_reader_handles_fragmented_utf8_redacts_keys_and_stops_with_open_writer(self) -> None:
        worker = self.worker()
        run = worker._require()
        read_fd, write_fd = os.pipe()
        canary = "Bearer " + "x" * 32
        path = self.root / "events.jsonl"
        run.proc.stdout = os.fdopen(read_fd, "rb")
        raw = path.open("a", encoding="utf-8")
        reader = threading.Thread(target=worker._read, args=(run, raw), daemon=True)
        run.reader_thread = reader
        with os.fdopen(write_fd, "wb", buffering=0) as writer:
            reader.start()
            record = json.dumps({"type": "turn_start", canary: "é"}, ensure_ascii=False).encode()
            split = record.index(b"\xc3") + 1
            writer.write(record[:split])
            writer.write(record[split:] + b"\n{")
            self.assertEqual(next(worker.stream_events(wait=1)).type, EventType.TURN_STARTED)
            with mock.patch.object(adapters, "kill_run_processes", return_value=True):
                self.assertTrue(worker.stop_tree())
            self.assertFalse(reader.is_alive())
            self.assertTrue(raw.closed and run.proc.stdout.closed)
            self.assertEqual(run.reader_error, "incomplete_drain")
            self.assertNotIn(canary, path.read_text())
            self.assertIn("é", json.loads(path.read_text()).values())

    def test_malformed_handshake_stops_real_child(self) -> None:
        change: dict[str, Any]
        for change in ({"children": None}, {"type": []}, {"cwd": "\0"}, {"version": []}):
            with self.subTest(change=change):
                worker = self.child(f"print({json.dumps(self.ready | change)!r},flush=True)\ntime.sleep(5)")
                with self.assertRaises(HandshakeError):
                    worker.resume(self.spec, "s")
                self.assertEqual(worker.get_state(), WorkerStatus.FAILED)
                self.assertIsNotNone(worker._require().proc.poll())

    def test_final_drain_rejects_hidden_tail(self) -> None:
        worker = self.worker()
        run = worker._require()
        run.status = WorkerStatus.FINISHED
        for kind in ("turn_end", "turn_end", "error"):
            run.lines.put_nowait({"type": kind})
        with mock.patch.object(adapters, "MAX_DRAIN_BATCH", 2):
            events = list(worker.drain_final_events())
        self.assertEqual(events[-1].type, EventType.WORKER_FAILED)
        self.assertEqual(run.status, WorkerStatus.FAILED)

    def test_binary_reader_fails_closed(self) -> None:
        cases = (
            (b"\xff\n", "invalid_utf8"),
            (b"x" * (adapters.MAX_LINE_BYTES + 1), "line_too_large"),
            (b'{"x":' + b"[" * 64 + b"]" * 64 + b"}", "invalid_json"),
            (b'{"cost":NaN}', "invalid_json"),
            (b'{"cost":Infinity}', "invalid_json"),
            (b'{"cost":-Infinity}', "invalid_json"),
            (b"[]", "invalid_json"),
            (b"{", "invalid_json"),
        )
        for data, reason in cases:
            with self.subTest(reason=reason):
                worker = self.worker()
                run = worker._require()
                run.proc.stdout = io.BytesIO(data)
                raw = io.StringIO()
                worker._read(run, raw)
                self.assertTrue(raw.closed and run.proc.stdout.closed)
                events = list(worker.stream_events())
                self.assertEqual([e.type for e in events], [EventType.WORKER_FAILED])
                self.assertEqual((run.status, run.reason), (WorkerStatus.FAILED, f"stream:{reason}"))

    def test_raw_failures_and_resume_cap_are_terminal(self) -> None:
        for failure in ("write", "flush", "cap", "redact"):
            worker = self.worker()
            run = worker._require()
            run.proc.stdout = io.BytesIO(b'{"type":"agent_end"}\n')
            raw = mock.Mock(wraps=io.StringIO())
            raw.tell.return_value = adapters.MAX_RAW_BYTES if failure == "cap" else 0
            if failure in ("write", "flush"):
                getattr(raw, failure).side_effect = OSError
            with (
                self.subTest(failure=failure),
                (
                    mock.patch.object(adapters, "redact", side_effect=RecursionError)
                    if failure == "redact"
                    else nullcontext()
                ),
            ):
                worker._read(run, raw)
            raw.close.assert_called_once_with()
            if failure == "cap":
                raw.write.assert_not_called()
            self.assertEqual([e.type for e in worker.stream_events()], [EventType.WORKER_FAILED])
            self.assertEqual(run.status, WorkerStatus.FAILED)

    def test_full_queue_stop_delivers_sentinel_and_joins(self) -> None:
        worker = self.child(
            f"print({json.dumps(self.ready)!r}, flush=True)\n" + 'while True: print(\'{"type":"turn_start"}\')'
        )
        worker.resume(self.spec, "s")
        run = worker._require()
        end = time.monotonic() + 2
        while not run.lines.full() and time.monotonic() < end:
            time.sleep(0.005)
        self.assertEqual(run.lines.qsize(), adapters.MAX_QUEUE_ITEMS)
        self.assertTrue(worker.stop_tree())
        self.assertTrue(run.reader_thread and not run.reader_thread.is_alive())
        events = list(worker.stream_events()) + list(worker.stream_events())
        self.assertEqual(events[-1].type, EventType.WORKER_FAILED)
        self.assertTrue(run.lines.empty())

    def test_drain_caps_messages_events_and_elapsed_time(self) -> None:
        worker = self.worker()
        run = worker._require()
        for _ in range(8):
            run.lines.put_nowait({"type": "turn_start"})
        with mock.patch.object(adapters, "MAX_DRAIN_BATCH", 3):
            self.assertEqual(len(list(worker.stream_events())), 3)
            self.assertEqual(run.lines.qsize(), 5)
        with mock.patch.object(time, "monotonic", side_effect=[1, 1.01, 1.02, 1.06]):
            self.assertEqual(len(list(worker.stream_events(wait=0.05))), 1)
        self.assertEqual(run.lines.qsize(), 4)

    def test_sticky_terminal_status_and_root_completion(self) -> None:
        cases = (
            (True, {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}}, WorkerStatus.LIMIT_REACHED),
            (True, {"type": "result", "subtype": "error_max_budget_usd"}, WorkerStatus.LIMIT_REACHED),
            (False, {"type": "limit"}, WorkerStatus.LIMIT_REACHED),
            (False, {"type": "error"}, WorkerStatus.FAILED),
        )
        for claude, msg, expected in cases:
            with self.subTest(msg=msg):
                worker = self.worker(claude)
                run = worker._require()
                worker.normalize(msg, run)
                success = {"type": "result", "subtype": "success"} if claude else {"type": "agent_end"}
                self.assertEqual(worker.normalize(success, run), [])
                self.assertEqual(run.status, expected)
                if msg.get("subtype") == "error_max_budget_usd":
                    self.assertEqual(run.reason, "limit:error_max_budget_usd")
                run.status = WorkerStatus.STOPPED
                self.assertEqual(worker.normalize(success, run), [])
                self.assertEqual(run.status, WorkerStatus.STOPPED)
        worker = self.worker()
        run = worker._require()
        self.assertEqual(worker.normalize({"type": "agent_end", "child": "other"}, run), [])
        self.assertEqual(run.status, WorkerStatus.RUNNING)

    def assert_protocol_failure(self, claude: bool, msg: dict[str, Any], reason: str = "") -> None:
        worker = self.worker(claude)
        run = worker._require()
        events = worker.normalize(msg, run)
        self.assertEqual([e.type for e in events], [EventType.WORKER_FAILED])
        self.assertEqual(run.status, WorkerStatus.FAILED)
        self.assertTrue(run.reason.startswith("protocol_error:" + reason))

    def test_invalid_accounting_and_depth(self) -> None:
        value: object
        for value in (-1, True, 10**12 + 1, "1", 1.5):
            self.assert_protocol_failure(False, {"type": "message_end", "usage": {"input": value}}, "invalid_usage")
            self.assert_protocol_failure(
                True, {"type": "assistant", "message": {"id": "m", "usage": {"output_tokens": value}}}, "invalid_usage"
            )
        for value in (-1, True, "1", None, float("nan"), float("inf"), -float("inf")):
            self.assert_protocol_failure(False, {"type": "message_end", "usage": {"cost": value}}, "invalid_cost")
            self.assert_protocol_failure(
                True, {"type": "result", "subtype": "success", "total_cost_usd": value}, "invalid_cost"
            )
        for value in (-1, True, 0, "1", 1.0, 101, None):
            self.assert_protocol_failure(False, {"type": "child_start", "id": "c", "depth": value}, "invalid_depth")
        worker = self.worker()
        run = worker._require()
        for depth in (3, 1):
            worker.normalize({"type": "child_start", "id": "c", "depth": depth}, run)
        self.assertEqual(run.status, WorkerStatus.FAILED)
        self.assertEqual(run.usage["child:c"].depth, 3)

    def test_actor_scoped_dedup_and_limits(self) -> None:
        worker = self.worker(True)
        run = worker._require()
        for actor, mid in ((None, "a"), ("c", "a"), (None, "b"), (None, "a"), ("c", "a")):
            worker.normalize(
                {
                    "type": "assistant",
                    "parent_tool_use_id": actor,
                    "message": {"id": mid, "usage": {"input_tokens": 1}},
                },
                run,
            )
        self.assertEqual(run.usage["parent"].input_tokens, 2)
        self.assertEqual(run.usage["child:c"].input_tokens, 1)
        with mock.patch.object(adapters, "MAX_MESSAGE_IDS", 2):
            worker.normalize({"type": "assistant", "message": {"id": "c"}}, run)
        self.assertEqual(run.reason, "protocol_error:too_many_messages")
        with mock.patch.object(adapters, "MAX_ACTORS", 1):
            self.assert_protocol_failure(False, {"type": "message_end", "child": "c"}, "too_many_actors")

    def test_malformed_nested_fields_are_protocol_failures(self) -> None:
        msg: dict[str, Any]
        for msg in (
            {"type": "rate_limit_event", "rate_limit_info": []},
            {"type": "assistant", "message": "str"},
            {"type": "assistant", "message": {"id": "m", "content": [1]}},
            {"type": "user", "message": {"content": {}}},
            {"type": "user", "message": {"content": 7}},
            {"type": "assistant", "message": {"id": "m", "usage": []}},
            {"type": []},
        ):
            self.assert_protocol_failure(True, msg)
        for msg in ({"type": []}, {"type": "message_end", "usage": "str"}, {"type": "agent_end", "child": False}):
            self.assert_protocol_failure(False, msg)

    def test_handshake_requires_children_and_credential_evidence(self) -> None:
        worker = self.worker()
        observed = worker.observed(self.ready)
        self.assertEqual(handshake_mismatches(self.spec, observed or {}, worker.checked), [])
        for children in ({}, {"children": None}, {"children": False}, {"children": "none"}):
            msg = {k: v for k, v in self.ready.items() if k != "children"} | children
            with self.assertRaises(HandshakeError):
                worker.observed(msg)
            fields = {k: v for k, v in (observed or {}).items() if k != "children"} | children
            self.assertIn("invalid_children", handshake_mismatches(self.spec, fields, worker.checked))
        worker = self.worker(True)
        for source in (
            {},
            {"apiKeySource": None},
            {"apiKeySource": False},
            {"apiKeySource": ""},
            {"apiKeySource": "none"},
        ):
            self.assertTrue(worker.check_credential(self.spec, source))
        self.assertFalse(worker.check_credential(self.spec, {"apiKeySource": "env"}))

    def test_redact_keys_and_sanitize_persisted_identifiers(self) -> None:
        canary = "sk-" + "x" * 32
        clean, hits = redact({"nested": {canary: "value"}})
        self.assertEqual(hits, 1)
        self.assertNotIn(canary, json.dumps(clean))
        for ident in (canary, "Bearer " + "x" * 32, "a" * 201):
            for claude in (True, False):
                worker = self.worker(claude)
                run = worker._require()
                msg = (
                    {"type": "assistant", "message": {"id": "a"}, "parent_tool_use_id": ident}
                    if claude
                    else {"type": "message_end", "child": ident}
                )
                events = worker.normalize(msg, run)
                self.assertRegex(events[-1].actor, r"^child:sha256:[0-9a-f]{12}$")
                self.assertEqual(list(worker.get_usage()), ["parent", events[-1].actor])
                failure = {"type": "result", "subtype": ident} if claude else {"type": "error", "reason": ident}
                event = worker.normalize(failure, run)[0]
                self.assertNotIn(ident, run.reason)
                self.assertEqual(run.reason, event.data["reason"])
                self.assertLessEqual(len(run.reason), 80)
            worker = self.worker()
            run = worker._require()
            limit = worker.normalize({"type": "limit", "reason": ident}, run)[0]
            self.assertNotIn(ident, run.reason)
            self.assertEqual(limit.data["reason"], run.reason)
            self.assertLessEqual(len(run.reason), 80)

    def test_launch_retries_teardown_before_starting_a_replacement(self) -> None:
        ctl = dc.Controller(
            dc.Config(repo=self.root, work_root=self.root, harness_commands={"prime-agent": []}, gate_policies={})
        )
        for pgid, reason, sandbox_ok, tree_ok in (
            (98765, "", True, True),
            (98765, "", False, True),
            (98765, "", True, False),
            (None, "cancel_teardown_failed", True, True),
            (None, "controller_lost;tree_survived", False, True),
            (None, "", False, True),
            (None, "", True, False),
        ):
            run = DevelopmentRun(
                state=State.WORKSPACE_READY,
                state_reason=reason,
                process_group_id=pgid,
                worker_host=ctl.host,
                pins={"harness": "prime-agent"},
            )
            if not reason and pgid is None:
                run.result["teardown_pending"] = True  # requeue replaced the reason
            with (
                self.subTest(pgid=pgid, reason=reason, sandbox=sandbox_ok, tree=tree_ok),
                mock.patch.object(ctl, "_stop_sandbox", return_value=sandbox_ok) as stop,
                mock.patch.object(dc, "kill_run_processes", return_value=tree_ok) as kill,
                mock.patch.object(git, "worker_diff", return_value=(b"", [])),
                mock.patch.object(ctl, "_spec", return_value=self.spec),
                mock.patch.object(ctl, "verify_sandbox", return_value=None),
                mock.patch.dict(adapters.ADAPTERS, {"prime-agent": mock.Mock()}) as registry,
                mock.patch.object(ctl, "_move") as move,
            ):
                ctl.launch_worker(run)
                stop.assert_called_once_with(run)
                kill.assert_called_once_with(str(run.id), pgid)
                factory = registry["prime-agent"]
                if sandbox_ok and tree_ok:
                    factory.return_value.start.assert_called_once_with(self.spec)
                    self.assertIsNone(run.process_group_id)
                    self.assertEqual(move.call_args.args[1], State.WORKER_RUNNING)
                    self.assertEqual(move.call_args.kwargs["process_group_id"], factory.return_value.pgid)
                    self.assertNotIn("teardown_pending", move.call_args.kwargs["result"])
                else:
                    factory.assert_not_called()
                    self.assertEqual(move.call_args.args, (run, State.ORPHANED, "teardown_pending"))
                    self.assertTrue(move.call_args.kwargs["result"]["teardown_pending"])
                    self.assertEqual(run.process_group_id, pgid)
                    self.assertNotIn("process_group_id", move.call_args.kwargs)

    def test_failed_cancel_step_and_settle_return_stored_orphan_without_repeated_audits(self) -> None:
        ctl = dc.Controller(dc.Config(repo=self.root, work_root=self.root, harness_commands={}, gate_policies={}))
        run = DevelopmentRun(state=State.WORKER_RUNNING, cancel_requested=True, process_group_id=98765)

        def transition(row: DevelopmentRun, state: State, reason: str, **fields: Any) -> None:
            row.state, row.state_reason = state, reason
            row.result = fields["result"]

        with (
            mock.patch.object(DevelopmentRun.objects, "get", return_value=run),
            mock.patch.object(ctl, "_stop_sandbox", return_value=False) as stop,
            mock.patch.object(dc, "kill_run_processes", return_value=True),
            mock.patch.object(ctl, "_move", side_effect=transition) as move,
            mock.patch.object(dc, "_audit") as audit,
            mock.patch.object(DevelopmentRun.objects, "filter") as rows,
        ):
            self.assertEqual(ctl.run_until_settled(run.id, timeout=0.5), State.ORPHANED)
            self.assertEqual(stop.call_count, 1)
            self.assertEqual(ctl.step(run.id), State.ORPHANED)
            self.assertEqual(stop.call_count, 2)
            move.assert_called_once()
            rows.assert_not_called()
            audit.assert_not_called()

    def test_cross_host_cancel_requires_no_outstanding_group(self) -> None:
        ctl = dc.Controller(dc.Config(repo=self.root, work_root=self.root, harness_commands={}, gate_policies={}))
        for state, pgid, pending, expected in (
            (State.BUDGET_EXHAUSTED, None, False, State.CANCELLED),
            (State.BUDGET_EXHAUSTED, None, True, State.BUDGET_EXHAUSTED),
            (State.WORKER_RUNNING, 98765, False, State.ORPHANED),
        ):
            run = DevelopmentRun(
                state=state,
                worker_host="other-" + ctl.host,
                process_group_id=pgid,
                result={"teardown_pending": True} if pending else {},
            )
            with (
                self.subTest(state=state, pgid=pgid, pending=pending),
                mock.patch.object(DevelopmentRun.objects, "get", return_value=run),
                mock.patch.object(dc, "kill_run_processes", return_value=True) as kill,
                mock.patch.object(ctl, "_move") as move,
                mock.patch.object(ctl, "_cleanup") as cleanup,
                mock.patch.object(transaction, "atomic"),
                mock.patch.object(DevelopmentRun.objects, "filter") as rows,
                mock.patch.object(dc, "_audit") as audit,
            ):
                ctl.cancel_run(run.id)
                if expected == State.CANCELLED:
                    self.assertEqual(move.call_args.args[1], State.CANCELLED)
                    cleanup.assert_called_once_with(run)
                elif expected == State.ORPHANED:
                    self.assertEqual(move.call_args.args[1], State.ORPHANED)
                    cleanup.assert_not_called()
                    kill.assert_not_called()
                else:
                    move.assert_not_called()
                    self.assertEqual(
                        rows.return_value.update.call_args.kwargs["state_reason"], "cancel_teardown_failed"
                    )
                    audit.assert_called_once()
                    cleanup.assert_not_called()
                    kill.assert_not_called()

    def test_cancel_requires_both_stops_before_cleanup(self) -> None:
        ctl = dc.Controller(dc.Config(repo=self.root, work_root=self.root, harness_commands={}, gate_policies={}))
        for sandbox_ok, tree_ok, local in ((False, True, True), (True, False, True), (False, False, False)):
            run = DevelopmentRun(
                id=uuid.uuid4(), state=State.WORKER_RUNNING, process_group_id=98765, worker_host=ctl.host
            )
            worker = mock.Mock()
            worker.stop_tree.return_value = tree_ok
            if local:
                ctl.workers[run.id] = worker
            with (
                self.subTest(sandbox=sandbox_ok, tree=tree_ok, local=local),
                mock.patch.object(DevelopmentRun.objects, "get", return_value=run),
                mock.patch.object(ctl, "_stop_sandbox", return_value=sandbox_ok) as stop,
                mock.patch.object(dc, "kill_run_processes", return_value=tree_ok) as kill,
                mock.patch.object(ctl, "_move") as move,
                mock.patch.object(ctl, "_cleanup") as cleanup,
            ):
                ctl.cancel_run(run.id)
                stop.assert_called_once_with(run)
                if local:
                    worker.stop_tree.assert_called_once_with()
                else:
                    kill.assert_called_once_with(str(run.id), 98765)
                move.assert_called_once_with(
                    run, State.ORPHANED, "cancel_teardown_failed", result={"teardown_pending": True}
                )
                self.assertEqual(run.process_group_id, 98765)
                cleanup.assert_not_called()
                run.state = State.ORPHANED
                with (
                    mock.patch.object(transaction, "atomic"),
                    mock.patch.object(DevelopmentRun.objects, "filter") as rows,
                    mock.patch.object(dc, "_audit"),
                ):
                    ctl.cancel_run(run.id)
                    update = rows.return_value.update.call_args.kwargs
                    self.assertEqual(update["state_reason"], "cancel_teardown_failed")
                    self.assertNotIn("process_group_id", update)
                cleanup.assert_not_called()
                stop.return_value = kill.return_value = worker.stop_tree.return_value = True
                ctl.cancel_run(run.id)
                move.assert_called_with(run, State.CANCELLED, "cancel_requested", process_group_id=None, result={})
                cleanup.assert_called_once_with(run)

    def test_finish_rechecks_final_messages_and_preserves_unstopped_group(self) -> None:
        ctl = dc.Controller(dc.Config(repo=self.root, work_root=self.root, harness_commands={}, gate_policies={}))
        run = DevelopmentRun(
            id=uuid.uuid4(),
            state=State.WORKER_RUNNING,
            process_group_id=98765,
            pins={"harness": "prime-agent"},
            limits=Limits().to_json(),
        )
        for msg, expected in (
            ({"type": "error"}, State.WORKER_FAILED),
            ({"type": "limit"}, State.BUDGET_EXHAUSTED),
            ({"type": "message_end", "usage": {"cost": 6}}, State.BUDGET_EXHAUSTED),
            ({"type": "turn_end"}, State.VERIFYING),
        ):
            worker = self.worker()
            worker._require().status = WorkerStatus.FINISHED
            worker._require().lines.put_nowait(msg)
            with (
                self.subTest(msg=msg),
                mock.patch.object(ctl, "_move") as move,
                mock.patch.object(ctl, "_event"),
                mock.patch.object(ctl, "_prior_totals", return_value=dict.fromkeys(Limits().to_json(), 0)),
                mock.patch.object(transaction, "atomic"),
                mock.patch.object(UsageRecord.objects, "create"),
                mock.patch.object(worker, "stop_tree", return_value=True) as stop,
            ):
                ctl._finish_worker(run, worker, State.VERIFYING, "worker_finished")
                self.assertEqual(move.call_args.args[1], expected)
                self.assertIsNone(move.call_args.kwargs["process_group_id"])
                stop.return_value = False
                with self.assertLogs("presence.devctl", level="ERROR"):
                    ctl._finish_worker(run, worker, expected, "test")
                self.assertEqual(move.call_args.args[1], State.ORPHANED)
                self.assertEqual(move.call_args.kwargs["process_group_id"], 98765)

    def test_failed_recovery_keeps_group_and_does_not_requeue(self) -> None:
        ctl = dc.Controller(dc.Config(repo=self.root, work_root=self.root, harness_commands={}, gate_policies={}))
        run = DevelopmentRun(id=uuid.uuid4(), state=State.WORKER_RUNNING, process_group_id=98765, worker_host=ctl.host)
        with (
            mock.patch.object(DevelopmentRun.objects, "get", return_value=run),
            mock.patch.object(dc, "kill_run_processes", return_value=False),
            mock.patch.object(ctl, "_move") as move,
        ):
            ctl.recover_orphaned_run(run.id)
            move.assert_called_once_with(
                run,
                State.ORPHANED,
                "controller_lost;tree_survived",
                process_group_id=98765,
                result={"teardown_pending": True},
            )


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
