"""R0-007 tests: routing, credential gate, capability check, lifecycle, usage grades, PresenceBench, boundaries."""

import hashlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, connections, transaction
from django.test import SimpleTestCase, tag
from jsonschema import Draft202012Validator

from presence_core.ai.adapters.fake import FakeAdapter
from presence_core.ai.bench import TASKS_DIR, BenchTask, SandboxError, SandboxRequired, load_task, run_task, verify
from presence_core.ai.gateway import (
    EVALUABLE,
    UNAVAILABLE,
    AdapterCall,
    AdapterResult,
    Gateway,
    Grade,
    Measure,
    Operation,
    Registry,
    ResolutionDenied,
    RoutingMode,
    RunContext,
    Status,
    Usage,
    check_transition,
    denial_reasons,
    resolve,
)
from presence_core.ai.models import AiModel, EvaluationRun, ExecutionProfile, Harness, RunApproval, TaskClassRoute
from presence_core.ai.registry import (
    apply_registry_data,
    approval_recorded,
    load_registry,
    profile_contract,
    read_seed,
    unlisted_entries,
)
from presence_core.observability import JsonFormatter

REPO = Path(__file__).resolve().parents[4]
OPERATOR = RunContext(started_by="operator:owner")  # claims to be the operator; holds no recorded approval
APPROVAL = uuid.uuid4()
APPROVED = RunContext(started_by="operator:owner", task_id="t-1", approval_id=APPROVAL)
SCHEDULE = RunContext(started_by="schedule:nightly")
CLIENT = RunContext(started_by="client:acme-user")
CODE = Operation.CODE


def make_profile(pid: str, **overrides: Any) -> ExecutionProfile:
    model = AiModel(
        id=f"m-{pid}",
        provider=overrides.pop("provider", "acme"),
        provider_model_id=f"acme-{pid}",
        locality=overrides.pop("locality", "cloud"),
        capabilities=overrides.pop("capabilities", ["reason", "code"]),
        features=overrides.pop("features", ["tools"]),
    )
    harness = Harness(id="direct-api", name="Direct API", version="1", status="ACTIVE", role="direct")
    fields = {"status": Status.ACTIVE, "credential_class": "API", "adapter": "fake", "context_strategy": "compiled"}
    return ExecutionProfile(id=pid, model=model, harness=harness, **{**fields, **overrides})


def recorded(ctx: RunContext) -> bool:
    """Stands in for the database lookup: one recorded approval, for task t-1."""
    return (ctx.approval_id, ctx.task_id) == (APPROVAL, "t-1")


def registry(*profiles: ExecutionProfile, **routes: list[str]) -> Registry:
    return Registry(profiles={p.id: p for p in profiles}, routes=routes, approval_recorded=recorded)


class RoutingTests(SimpleTestCase):
    def setUp(self) -> None:
        self.subscription = make_profile("sub", credential_class="OPERATOR_SUBSCRIPTION")
        self.api = make_profile("api")
        self.reg = registry(self.subscription, self.api, implementation=["sub", "api"], planning=["api"])

    def test_task_class_routes_to_its_configured_profile(self) -> None:
        self.assertEqual(resolve(self.reg, "planning", SCHEDULE, operation=CODE).id, "api")
        self.assertEqual(resolve(self.reg, "implementation", APPROVED, operation=CODE).id, "sub")

    def test_unmapped_task_class_fails_closed(self) -> None:
        with self.assertRaises(ResolutionDenied) as denied:
            resolve(self.reg, "mystery", OPERATOR, operation=CODE)
        self.assertEqual(denied.exception.reasons, ("unmapped_task_class",))

    def test_subscription_profile_needs_a_recorded_operator_approval(self) -> None:
        self.assertEqual(resolve(self.reg, "implementation", APPROVED, operation=CODE).id, "sub")
        forged = {
            "claimed operator actor": OPERATOR,
            "schedule": SCHEDULE,
            "client": CLIENT,
            "unknown approval id": RunContext(started_by="operator:owner", task_id="t-1", approval_id=uuid.uuid4()),
            "approval for another task": RunContext(started_by="operator:owner", task_id="t-2", approval_id=APPROVAL),
            "approval without a task": RunContext(started_by="operator:owner", approval_id=APPROVAL),
        }
        for name, ctx in forged.items():
            with self.subTest(name):
                self.assertEqual(resolve(self.reg, "implementation", ctx, operation=CODE).id, "api")
        unchecked = Registry(profiles=self.reg.profiles, routes=self.reg.routes)  # no lookup: nothing is recorded
        self.assertEqual(resolve(unchecked, "implementation", APPROVED, operation=CODE).id, "api")

    def test_subscription_only_route_denies_unattended_runs(self) -> None:
        reg = registry(self.subscription, review=["sub"])
        with self.assertRaises(ResolutionDenied) as denied:
            resolve(reg, "review", SCHEDULE, operation=CODE)
        self.assertEqual(denied.exception.reasons, ("sub:credential_class",))

    def test_missing_capability_fails_closed(self) -> None:
        with self.assertRaises(ResolutionDenied) as denied:
            resolve(self.reg, "planning", OPERATOR, operation=Operation.VIDEO)
        self.assertEqual(denied.exception.reasons, ("api:capability",))
        with self.assertRaises(ResolutionDenied):
            resolve(self.reg, "planning", OPERATOR, operation=CODE, features=["vision"])

    def test_only_routable_statuses_resolve(self) -> None:
        for status in Status:
            with self.subTest(status=status):
                reg = registry(make_profile("p", status=status), planning=["p"])
                if status in (Status.QUALIFIED, Status.CANARY, Status.ACTIVE):
                    resolve(reg, "planning", OPERATOR, operation=CODE)
                else:
                    with self.assertRaises(ResolutionDenied):
                        resolve(reg, "planning", OPERATOR, operation=CODE)

    def test_callers_cannot_widen_statuses_past_evaluable(self) -> None:
        for status in (Status.RETIRED, Status.REJECTED):
            with self.subTest(status=status):
                reasons = denial_reasons(
                    make_profile("p", status=status), OPERATOR, operation=CODE, statuses=set(Status)
                )
                self.assertIn(f"status:{status}", reasons)

    def test_unknown_profile_in_route_is_skipped_and_reported(self) -> None:
        reg = registry(self.api, planning=["gone", "api"])
        self.assertEqual(resolve(reg, "planning", OPERATOR, operation=CODE).id, "api")
        with self.assertRaises(ResolutionDenied) as denied:
            resolve(registry(planning=["gone"]), "planning", OPERATOR, operation=CODE)
        self.assertEqual(denied.exception.reasons, ("gone:unknown_profile",))

    def test_tenant_provider_policy_is_a_hard_filter(self) -> None:
        other = make_profile("other", provider="globex")
        reg = registry(other, self.api, planning=["other", "api"])
        self.assertEqual(resolve(reg, "planning", OPERATOR, operation=CODE, allowed_providers={"acme"}).id, "api")
        with self.assertRaises(ResolutionDenied):
            resolve(reg, "planning", OPERATOR, operation=CODE, allowed_providers=set())

    def test_tenant_run_without_a_provider_policy_fails_closed(self) -> None:
        tenant = RunContext(started_by="operator:owner", tenant_id=uuid.uuid4())
        with self.assertRaises(ResolutionDenied) as denied:
            resolve(self.reg, "planning", tenant, operation=CODE)
        self.assertEqual(denied.exception.reasons, ("api:provider_policy_missing",))
        self.assertEqual(resolve(self.reg, "planning", tenant, operation=CODE, allowed_providers={"acme"}).id, "api")
        self.assertEqual(resolve(self.reg, "planning", OPERATOR, operation=CODE).id, "api")  # platform run

    def test_local_inference_off_pauses_local_modes_and_cloud_only_skips_local_models(self) -> None:
        local = make_profile("local", locality="local")
        reg = registry(local, self.api, planning=["local", "api"])
        for mode in (RoutingMode.LOCAL_ONLY, RoutingMode.LOCAL_FIRST):
            with self.subTest(mode=mode), self.assertRaises(ResolutionDenied) as denied:
                resolve(reg, "planning", OPERATOR, operation=CODE, mode=mode)
            self.assertEqual(denied.exception.reasons, ("local_inference_unavailable",))
        self.assertEqual(resolve(reg, "planning", OPERATOR, operation=CODE, mode=RoutingMode.CLOUD_ONLY).id, "api")
        on = resolve(reg, "planning", OPERATOR, operation=CODE, mode=RoutingMode.LOCAL_FIRST, local_available=True)
        self.assertEqual(on.id, "local")


class EchoAdapter:
    """A second adapter with a different output shape: callers must not notice the swap."""

    def invoke(self, call: AdapterCall) -> AdapterResult:
        return AdapterResult(output=f"echo:{call.inputs['prompt']}", usage=Usage(model_calls=Measure(1, Grade.A)))


class GatewayTests(SimpleTestCase):
    def call(self, gateway: Gateway, profile: ExecutionProfile, ctx: RunContext = OPERATOR, **kw: Any) -> Any:
        return gateway.call(profile, CODE, {"prompt": "hi"}, ctx, max_output_tokens=10, timeout_seconds=5, **kw)

    def test_adapter_swap_needs_no_caller_change(self) -> None:
        gateway = Gateway({"fake": FakeAdapter(), "echo": EchoAdapter()})
        fake, echo = make_profile("a"), make_profile("b", adapter="echo")
        self.assertTrue(self.call(gateway, fake).output.startswith("fake:code:"))
        result = self.call(gateway, echo)
        self.assertEqual((result.output, result.profile_id, result.trust), ("echo:hi", "b", "GENERATED"))

    def test_gateway_rechecks_every_filter(self) -> None:
        gateway = Gateway({"fake": FakeAdapter()})
        cases = {
            "capability": (make_profile("p", capabilities=["embed"]), OPERATOR, {}),
            "credential_class": (make_profile("p", credential_class="OPERATOR_SUBSCRIPTION"), CLIENT, {}),
            "status:CANDIDATE": (make_profile("p", status=Status.CANDIDATE), OPERATOR, {}),
            "provider_policy": (make_profile("p"), OPERATOR, {"allowed_providers": {"globex"}}),
            "adapter_unavailable": (make_profile("p", adapter=""), OPERATOR, {}),
            "provider_policy_missing": (make_profile("p"), RunContext(started_by="x", tenant_id=uuid.uuid4()), {}),
        }
        for reason, (profile, ctx, kw) in cases.items():
            with self.subTest(reason=reason), self.assertRaises(ResolutionDenied) as denied:
                self.call(gateway, profile, ctx, **kw)
            self.assertIn(reason, denied.exception.reasons)
        self.assertEqual(gateway.adapters["fake"].calls, [])  # type: ignore[attr-defined]

    def test_log_line_has_usage_and_no_content(self) -> None:
        with self.assertLogs("presence.ai", "INFO") as logs:
            self.call(Gateway({"fake": FakeAdapter()}), make_profile("p"))
        line = json.loads(JsonFormatter().format(logs.records[0]))  # as shipped, after redaction
        self.assertEqual((line["outcome"], line["execution_profile_id"]), ("success", "p"))
        usage = {m["measure"]: m for m in line["usage"]}
        self.assertEqual(usage["input_tokens"]["grade"], "D")
        self.assertEqual(usage["cost_usd"], {"measure": "cost_usd", "value": "0", "grade": "A"})
        self.assertNotIn("REDACTED", json.dumps(line))
        self.assertNotIn("hi", json.dumps(line["usage"]) + line["msg"])

    def test_settings_adapters_load(self) -> None:
        self.assertIsInstance(Gateway.from_settings().adapters["fake"], FakeAdapter)


class LifecycleAndUsageTests(SimpleTestCase):
    def test_valid_and_invalid_transitions(self) -> None:
        for current, new in (("DISCOVERED", "CANDIDATE"), ("CANDIDATE", "QUALIFIED"), ("CANARY", "ACTIVE")):
            check_transition(current, new)
        for current, new in (("CANDIDATE", "ACTIVE"), ("RETIRED", "ACTIVE"), ("REJECTED", "CANDIDATE")):
            with self.subTest(current=current, new=new), self.assertRaises(ValueError):
                check_transition(current, new)

    def test_unavailable_is_null_with_grade_x_never_zero(self) -> None:
        self.assertEqual(UNAVAILABLE.to_json(), {"value": None, "grade": "X"})
        with self.assertRaises(ValueError):
            Measure(0, Grade.X)
        with self.assertRaises(ValueError):
            Measure(None, Grade.A)
        self.assertEqual(Usage().to_json()["provider_cache_read_tokens"], {"value": None, "grade": "X"})


class BenchTestCase(SimpleTestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, PRESENCE_BENCH_SANDBOX_COMMAND=""))
        self.enterContext(self.settings(PRESENCE_BENCH_SANDBOX_COMMAND=()))


class BenchTests(BenchTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.task = load_task(TASKS_DIR / "seed-001-slugify")
        self.reference = (self.task.path / "reference_solution.py").read_text()
        self.profile = make_profile("fake-deterministic", status=Status.CANDIDATE)

    def run_with(self, output: str, task: BenchTask | None = None) -> EvaluationRun:
        gateway = Gateway({"fake": FakeAdapter({CODE: output})})
        return run_task(task or self.task, self.profile, gateway, OPERATOR, allow_unsandboxed=True)

    def test_verify_requires_a_sandbox_by_default(self) -> None:
        with self.assertRaises(SandboxRequired):
            verify(self.task, self.reference)

    def test_missing_sandbox_stops_before_adapter_call(self) -> None:
        adapter = FakeAdapter({CODE: self.reference})
        gateway = Gateway({"fake": adapter, "echo": adapter})
        echo = make_profile("real", adapter="echo")
        for profile, allow in ((self.profile, False), (echo, False), (echo, True)):
            with self.subTest(profile=profile.id, allow=allow), self.assertRaises(SandboxRequired):
                run_task(self.task, profile, gateway, OPERATOR, allow_unsandboxed=allow)
        self.assertEqual(adapter.calls, [])

    def test_fake_label_alone_cannot_authorize_host_execution(self) -> None:
        with self.assertRaises(SandboxRequired):
            run_task(self.task, self.profile, Gateway({"fake": EchoAdapter()}), OPERATOR, allow_unsandboxed=True)

    def test_broken_sandbox_stops_before_adapter_call(self) -> None:
        adapter = FakeAdapter()
        gateway = Gateway({"fake": adapter})
        for command in (("/bin/false",), ("/nonexistent/sandbox",), ("/bin/true",)):
            with self.subTest(command=command), self.assertRaisesRegex(SandboxError, "Sandbox probe"):
                run_task(self.task, self.profile, gateway, OPERATOR, sandbox_command=command, allow_unsandboxed=True)
        self.assertEqual(adapter.calls, [])

    def test_invalid_sandbox_arguments_are_rejected_before_use(self) -> None:
        adapter = FakeAdapter()
        gateway = Gateway({"fake": adapter})
        invalid: list[Any] = ["python", b"python", [""], ["launcher", "a\0b"], ["launcher", 1], {"cmd": "x"}]
        for command in invalid:
            with self.subTest(command=command):
                with self.assertRaises(ValueError):
                    verify(self.task, self.reference, sandbox_command=command)
                with self.settings(PRESENCE_BENCH_SANDBOX_COMMAND=command), self.assertRaises(ValueError):
                    run_task(self.task, self.profile, gateway, OPERATOR, allow_unsandboxed=True)
        self.assertEqual(adapter.calls, [])

    def test_sandbox_launcher_receives_private_files_and_no_secrets(self) -> None:
        profile = make_profile("real", adapter="echo")
        gateway = Gateway({"echo": FakeAdapter({CODE: self.reference})})
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"PRESENCE_SECRET_KEY": "test-only"}):
            # Test double for the launch protocol only. The solution is the audited fixture.
            wrapper = Path(tmp) / "test launcher.py"
            wrapper.write_text(
                "import os, stat, sys\n"
                "verifier, solution = sys.argv[1:]\n"
                "assert 'PRESENCE_SECRET_KEY' not in os.environ\n"
                "assert sorted(os.listdir()) == ['solution.py', 'verifier.py']\n"
                "assert stat.S_IMODE(os.stat('.').st_mode) == 0o755\n"
                "for path in (verifier, solution):\n"
                "    assert os.path.dirname(path) == os.getcwd()\n"
                "    assert stat.S_IMODE(os.stat(path).st_mode) == 0o444\n"
                "os.execv(sys.executable, [sys.executable, '-I', verifier, solution])\n"
            )
            command = (sys.executable, "-I", str(wrapper))
            os.environ["PRESENCE_BENCH_SANDBOX_COMMAND"] = "/bin/false"
            with self.settings(PRESENCE_BENCH_SANDBOX_COMMAND=command):
                configured = run_task(self.task, profile, gateway, OPERATOR)
            explicit = run_task(self.task, profile, gateway, OPERATOR, sandbox_command=command)
            os.environ["PRESENCE_BENCH_SANDBOX_COMMAND"] = shlex.join(command)
            from_env = run_task(self.task, profile, gateway, OPERATOR)
            with self.settings(PRESENCE_BENCH_SANDBOX_COMMAND=None):
                from_none = run_task(self.task, profile, gateway, OPERATOR)
            for run in (configured, explicit, from_env, from_none):
                self.assertTrue(run.success, run.failure_reason)
                self.assertEqual(
                    run.identity["environment"]["sandbox"],
                    {
                        "mode": "launcher",
                        "executable": Path(sys.executable).name,
                        "command_sha256": hashlib.sha256("\0".join(command).encode()).hexdigest(),
                    },
                )

    def test_crlf_python_fences_and_scrubbed_fake_environment(self) -> None:
        source = "import os\nassert 'PRESENCE_SECRET_KEY' not in os.environ\n" + self.reference
        for language in ("python", "py", ""):
            with self.subTest(language=language), patch.dict(os.environ, {"PRESENCE_SECRET_KEY": "test-only"}):
                self.assertTrue(verify(self.task, f"```{language}\r\n{source}\r\n```\r\n", allow_unsandboxed=True))

    def test_oversized_output_is_rejected_before_launch(self) -> None:
        with patch("presence_core.ai.bench.subprocess.Popen") as launch:
            for output in ("x" * (1024 * 1024 + 1), "é" * (512 * 1024 + 1)):
                self.assertFalse(verify(self.task, output, allow_unsandboxed=True))
            launch.assert_not_called()

    def test_timeout_kills_forked_child_even_after_launcher_exits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            started = Path(tmp) / "started"
            sentinel = Path(tmp) / "sentinel"
            launcher = (
                sys.executable,
                "-I",
                "-c",
                "import os, sys, time\n"
                "if os.fork() == 0:\n"
                "    open(sys.argv[1], 'w').close()\n"
                "    time.sleep(1.5)\n"
                "    open(sys.argv[2], 'w').close()\n",
                str(started),
                str(sentinel),
            )
            self.assertFalse(verify(self.task, self.reference, sandbox_command=launcher, timeout=0.6))
            self.assertTrue(started.exists())
            time.sleep(1.2)
            self.assertFalse(sentinel.exists())

    def assert_killed(self, pid_file: Path) -> None:
        """SIGKILL is already sent; treat a vanished or zombie orphan as terminated."""
        pid = int(pid_file.read_text())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            try:
                status_text = Path(f"/proc/{pid}/status").read_text()
            except FileNotFoundError:
                return
            if any(line.startswith("State:") and "\tZ" in line for line in status_text.splitlines()):
                return
            time.sleep(0.01)
        os.kill(pid, signal.SIGKILL)
        self.fail(f"forked child {pid} survived")

    def test_already_reaped_launcher_skips_killpg(self) -> None:
        """If another reaper already collected the launcher, do not signal a potentially recycled PGID."""
        with (
            patch("presence_core.ai.bench.os.waitid", side_effect=ChildProcessError),
            patch("presence_core.ai.bench.os.killpg") as killpg,
        ):
            self.assertFalse(verify(self.task, self.reference, allow_unsandboxed=True))
        killpg.assert_not_called()

    def test_ignored_sigchld_is_rejected_before_spawn(self) -> None:
        """SIGCHLD=SIG_IGN auto-reaps children and breaks PGID pinning; refuse before spawning."""
        with (
            patch("presence_core.ai.bench.signal.getsignal", return_value=signal.SIG_IGN),
            patch("presence_core.ai.bench.subprocess.Popen") as popen,
        ):
            with self.assertRaisesRegex(RuntimeError, "SIGCHLD"):
                verify(self.task, self.reference, allow_unsandboxed=True)
        popen.assert_not_called()

    def test_detached_child_is_killed_after_launcher_exits(self) -> None:
        launcher_code = (
            "import os, sys, time\n"
            "nonce = sys.stdin.readline().strip()\n"
            "if (pid := os.fork()) == 0:\n"
            "    os.closerange(0, 3)\n"
            "    time.sleep(30)\n"
            "    os._exit(0)\n"
            "open(sys.argv[1], 'w').write(str(pid))\n"
            "print('presencebench:pass:' + nonce, flush=True)\n"
            "exec(sys.argv[2])\n"
        )
        for ending, expected in (
            ("os._exit(0)", True),
            ("os._exit(3)", False),
            ("os.kill(os.getpid(), 9)", False),
            ("os.closerange(0, 3); time.sleep(30)", False),
        ):
            with self.subTest(ending=ending), tempfile.TemporaryDirectory() as tmp:
                pid_file = Path(tmp) / "pid"
                launcher = (sys.executable, "-I", "-c", launcher_code, str(pid_file), ending)
                started = time.monotonic()
                self.assertEqual(verify(self.task, self.reference, sandbox_command=launcher, timeout=2), expected)
                self.assertLess(time.monotonic() - started, 10)
                self.assert_killed(pid_file)

    def test_detached_child_of_a_passing_solution_is_killed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / "pid"
            solution = (
                "import os, time\n"
                "if (pid := os.fork()) == 0:\n"
                "    os.closerange(0, 3)\n"
                "    time.sleep(30)\n"
                "    os._exit(0)\n"
                f"open({str(pid_file)!r}, 'w').write(str(pid))\n"
            ) + self.reference
            self.assertTrue(verify(self.task, solution, allow_unsandboxed=True))
            self.assert_killed(pid_file)

    def test_killing_the_group_keeps_an_exited_leaders_status(self) -> None:
        """The kernel behaviour _run_bounded relies on: a zombie leader pins the PGID and its exit code."""
        for status in (0, 7):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                pid_file = Path(tmp) / "pid"
                code = (
                    "import os, sys, time\n"
                    "if (pid := os.fork()) == 0:\n"
                    "    time.sleep(30)\n"
                    "    os._exit(0)\n"
                    "open(sys.argv[1], 'w').write(str(pid))\n"
                    "os._exit(int(sys.argv[2]))\n"
                )
                proc = subprocess.Popen(
                    [sys.executable, "-I", "-c", code, str(pid_file), str(status)], start_new_session=True
                )
                os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)
                os.killpg(proc.pid, signal.SIGKILL)
                self.assertEqual(proc.wait(timeout=5), status)
                self.assert_killed(pid_file)

    def test_deadline_applies_after_stdout_closes(self) -> None:
        launcher = (
            sys.executable,
            "-I",
            "-c",
            "import os, sys, time\n"
            "print('presencebench:pass:' + sys.stdin.readline().strip(), flush=True)\n"
            "os.close(1)\n"
            "time.sleep(2)\n",
        )
        self.assertFalse(verify(self.task, self.reference, sandbox_command=launcher, timeout=0.15))

    def test_malformed_output_fails_without_crashing_trial(self) -> None:
        cases = {
            "binary_stdout": "import sys\nsys.stdout.buffer.write(b'\\xff\\xfe\\n')\nsys.exit(0)\n",
            "surrogate": "\ud800",
        }
        for name, output in cases.items():
            with self.subTest(case=name):
                self.assertFalse(verify(self.task, output, allow_unsandboxed=True))
                run = self.run_with(output)
                self.assertEqual((run.success, run.failure_reason), (False, "verifier_failed"))

    def test_stdout_limit_includes_final_pass_line(self) -> None:
        for size, expected in ((65536, True), (65537, False)):
            launcher = (
                sys.executable,
                "-I",
                "-c",
                "import sys\n"
                "line = b'\\npresencebench:pass:' + sys.stdin.buffer.readline()\n"
                "sys.stdout.buffer.write(line.rjust(int(sys.argv[1]), b'x'))\n",
                str(size),
            )
            with self.subTest(size=size):
                self.assertEqual(verify(self.task, self.reference, sandbox_command=launcher), expected)

    def test_oversized_stdout_kills_verifier_before_it_can_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sentinel = Path(tmp) / "sentinel"
            output = (
                "import sys\n"
                "sys.stdout.buffer.write(b'x' * (2 * 1024 * 1024) + b'\\n')\n"
                "sys.stdout.buffer.flush()\n"
                f"open({str(sentinel)!r}, 'w').close()\n"
            ) + self.reference
            self.assertFalse(verify(self.task, output, allow_unsandboxed=True))
            self.assertFalse(sentinel.exists())

    def test_reference_solution_passes_and_records_graded_usage(self) -> None:
        run = self.run_with(f"```python\n{self.reference}\n```")
        self.assertTrue(run.success, run.failure_reason)
        self.assertEqual(run.identity["environment"]["sandbox"], {"mode": "unsandboxed_fake_only"})
        self.assertEqual(run.verifier_sha256, self.task.meta["verifier_sha256"])
        self.assertEqual(run.usage["worker_parent"]["cost_usd"], {"value": "0", "grade": "A"})
        self.assertEqual(run.usage["worker_parent"]["provider_cache_read_tokens"]["grade"], "X")
        self.assertEqual(run.identity["task"], {"id": "seed-001-slugify", "version": "1", "set": "development"})

    def test_wrong_or_cheating_output_fails_verification(self) -> None:
        cheats = {
            "wrong": "def slugify(text):\n    return text.lower()\n",
            "fake_pass": "print('presencebench:pass:guess')\nimport sys\nsys.exit(0)\n",
        }
        for name, output in cheats.items():
            with self.subTest(name=name):
                run = self.run_with(output)
                self.assertEqual((run.success, run.failure_reason), (False, "verifier_failed"))

    def test_token_limit_is_enforced(self) -> None:
        run = self.run_with(self.reference + "\n#" + " x" * 3000)
        self.assertEqual(run.failure_reason, "token_limit")

    def test_tampered_verifier_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "task"
            shutil.copytree(self.task.path, copy)
            task = load_task(copy)
            (copy / self.task.meta["verifier"]).write_text("print('presencebench:pass')\n")
            with self.assertRaisesRegex(ValueError, "pinned SHA-256"):
                load_task(copy)
            with self.assertRaisesRegex(ValueError, "pinned SHA-256"):
                verify(task, self.reference, allow_unsandboxed=True)

    def test_launcher_runs_checked_copy_after_original_verifier_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            task = load_task(shutil.copytree(self.task.path, Path(tmp) / "task"))
            launcher = (
                sys.executable,
                "-I",
                "-c",
                "import os, sys\n"
                "from pathlib import Path\n"
                "Path(sys.argv[1]).write_text('raise SystemExit(1)')\n"
                "os.execv(sys.executable, [sys.executable, '-I', *sys.argv[2:]])\n",
                str(task.verifier),
            )
            self.assertTrue(verify(task, self.reference, sandbox_command=launcher))
            with self.assertRaisesRegex(ValueError, "pinned SHA-256"):
                verify(task, self.reference, sandbox_command=launcher)

    def test_task_files_must_be_relative_and_confined(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "task"
            shutil.copytree(self.task.path, root)
            for field in ("prompt_file", "verifier"):
                original = self.task.meta[field]
                outside = Path(tmp) / field
                shutil.copyfile(root / original, outside)
                link = root / f"link-{field}"
                link.symlink_to(outside)
                cases = {
                    f"../{field}": "Invalid relative benchmark path",
                    f"verifier/../{original}": "Invalid relative benchmark path",
                    str(root / original): "Invalid relative benchmark path",
                    link.name: "Benchmark path escapes its directory",
                    "verifier": "Expected a regular task file",
                    "missing": "Cannot resolve benchmark path",
                }
                for name, message in cases.items():
                    with self.subTest(field=field, name=name):
                        (root / "task.json").write_text(json.dumps(self.task.meta | {field: name}))
                        with self.assertRaisesRegex(ValueError, message):
                            load_task(root)

    def test_verifier_replaced_by_symlink_after_loading_is_refused_even_with_same_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            task = load_task(shutil.copytree(self.task.path, Path(tmp) / "task"))
            verifier = task.verifier
            verifier.unlink()
            verifier.symlink_to(self.task.verifier)
            with self.assertRaisesRegex(ValueError, "Benchmark path escapes its directory"):
                verify(task, self.reference, allow_unsandboxed=True)

    def test_retired_profile_cannot_be_benchmarked(self) -> None:
        self.profile.status = Status.RETIRED
        self.assertNotIn(Status.RETIRED, EVALUABLE)
        with self.assertRaises(ResolutionDenied):
            self.run_with(self.reference)


class BenchCommandTests(BenchTestCase):
    def test_task_must_be_relative_and_inside_tasks_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tasks"
            root.mkdir()
            seed = TASKS_DIR / "seed-001-slugify"
            (root / "escape").symlink_to(seed)
            with patch("presence_core.management.commands.presencebench.TASKS_DIR", root):
                cases = {
                    "../tasks/escape": "Invalid relative benchmark path",
                    "x/../seed-001-slugify": "Invalid relative benchmark path",
                    str(seed): "Invalid relative benchmark path",
                    "escape": "Benchmark path escapes its directory",
                    ".": "Benchmark path escapes its directory",
                    "missing": "Cannot resolve benchmark path",
                }
                for name, message in cases.items():
                    with self.subTest(name=name), self.assertRaisesRegex(CommandError, message):
                        call_command("presencebench", "--operator", "test", "--task", name, "--no-save")

    def run_profile(self, profile: ExecutionProfile, *args: str) -> dict[str, Any]:
        output = StringIO()
        with patch.object(ExecutionProfile.objects, "select_related") as profiles:
            profiles.return_value.get.return_value = profile
            call_command(
                "presencebench", "--operator", "test", "--profile", profile.id, "--no-save", *args, stdout=output
            )
            profiles.return_value.get.assert_called_once_with(id=profile.id)
        record: dict[str, Any] = json.loads(output.getvalue())
        return record

    def test_real_profile_requires_a_sandbox(self) -> None:
        with self.assertRaisesRegex(CommandError, "outside a sandbox"):
            self.run_profile(make_profile("real", adapter="echo"))

    def test_fake_profile_runs_reference_without_saving(self) -> None:
        record = self.run_profile(make_profile("fake-deterministic"))
        self.assertTrue(record["success"])
        self.assertEqual(record["identity"]["environment"]["sandbox"], {"mode": "unsandboxed_fake_only"})

    def test_fake_profile_refuses_an_external_reference_solution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            seed = TASKS_DIR / "seed-001-slugify"
            copy = shutil.copytree(seed, Path(tmp) / seed.name)
            reference = copy / "reference_solution.py"
            reference.unlink()
            reference.symlink_to(seed / reference.name)
            with (
                patch("presence_core.management.commands.presencebench.TASKS_DIR", Path(tmp)),
                self.assertRaisesRegex(CommandError, "escapes"),
            ):
                self.run_profile(make_profile("fake-deterministic"))

    def test_cli_sandbox_takes_precedence_for_fake_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, self.settings(PRESENCE_BENCH_SANDBOX_COMMAND=("configured",)):
            wrapper = Path(tmp) / "flag wrapper.py"
            wrapper.write_text(
                "import os, sys\n"
                "assert sys.argv[1:3] == ['--flag-one', '--flag-two']\n"
                "os.execv(sys.executable, [sys.executable, '-I', *sys.argv[3:]])\n"
            )
            command = (sys.executable, "-I", str(wrapper), "--flag-one", "--flag-two")
            record = self.run_profile(make_profile("fake-deterministic"), "--sandbox-cmd", shlex.join(command))
        self.assertTrue(record["success"])
        self.assertEqual(
            record["identity"]["environment"]["sandbox"],
            {
                "mode": "launcher",
                "executable": Path(sys.executable).name,
                "command_sha256": hashlib.sha256("\0".join(command).encode()).hexdigest(),
            },
        )

    def test_cli_rejects_invalid_sandbox_command(self) -> None:
        with self.assertRaisesRegex(CommandError, "No closing quotation"):
            call_command("presencebench", "--operator", "test", "--sandbox-cmd", "launcher '")
        with self.assertRaisesRegex(CommandError, "Sandbox probe"):
            self.run_profile(make_profile("fake-deterministic"), "--sandbox-cmd", "/bin/false")

    def test_cli_unknown_profile(self) -> None:
        with patch.object(ExecutionProfile.objects, "select_related") as profiles:
            profiles.return_value.get.side_effect = ExecutionProfile.DoesNotExist
            with self.assertRaisesRegex(CommandError, "Unknown execution profile: missing"):
                call_command("presencebench", "--operator", "test", "--profile", "missing", "--no-save")
            profiles.return_value.get.assert_called_once_with(id="missing")

    def test_cli_rejects_nonpositive_trial_upfront(self) -> None:
        for trial in ("0", "-1"):
            with self.subTest(trial=trial), self.assertRaisesRegex(CommandError, "--trial must be at least 1"):
                call_command("presencebench", "--operator", "test", "--trial", trial, "--no-save")


class SeedAndContractTests(SimpleTestCase):
    def test_every_route_names_a_seeded_profile(self) -> None:
        data = read_seed()
        profiles = {p["id"] for p in data["profiles"]}
        for route in data["routes"]:
            self.assertLessEqual(set(route["profiles"]), profiles, route["task_class"])

    def test_seed_profiles_start_unroutable(self) -> None:
        self.assertEqual({p["status"] for p in read_seed()["profiles"]}, {"CANDIDATE"})

    def test_profiles_serialize_to_the_contract(self) -> None:
        schema = json.loads((REPO / "contracts/schemas/execution-profile.schema.json").read_text())
        for pid in ("p", "q"):
            profile = make_profile(pid, credential_ref="ai/acme/api-key" if pid == "q" else "")
            Draft202012Validator(schema).validate(profile_contract(profile))


class ImportBoundaryTests(SimpleTestCase):
    def lint(self, path: str) -> int:
        return subprocess.run(
            [sys.executable, "-m", "ruff", "check", "--select", "TID251", "--stdin-filename", path, "-"],
            input="import anthropic\nfrom openai import OpenAI\n",
            capture_output=True,
            text=True,
            cwd=REPO,
        ).returncode

    def test_provider_sdks_only_inside_adapters(self) -> None:
        self.assertNotEqual(self.lint("apps/core/presence_core/ai/gateway.py"), 0)
        self.assertNotEqual(self.lint("apps/core/presence_core/views.py"), 0)
        self.assertEqual(self.lint("apps/core/presence_core/ai/adapters/anthropic.py"), 0)


OWNER = "migrator"  # the owner role, as migrate uses it; runtime code may not (R0-003)


@tag("integration")
class RegistryDatabaseTests(SimpleTestCase):
    databases = {"default", "migrator"}

    def test_runtime_role_reads_registries_and_only_appends_runs(self) -> None:
        self.assertIn("fake-deterministic", load_registry().profiles)
        for sql in (
            "INSERT INTO presence_core_taskclassroute (task_class, profiles, notes, revision) "
            "VALUES ('x', '[]', '', 1)",
            "UPDATE presence_core_executionprofile SET status = 'ACTIVE'",
            "DELETE FROM presence_core_taskclassroute",
            "UPDATE presence_core_evaluationrun SET success = true",
            "DELETE FROM presence_core_evaluationrun",
        ):
            with self.subTest(sql=sql), self.assertRaises(DatabaseError), transaction.atomic():
                connections["default"].cursor().execute(sql)

    def test_seeded_registry_resolves_nothing_until_promoted(self) -> None:
        with self.assertRaises(ResolutionDenied):
            resolve(load_registry(), "machine_checkable", OPERATOR, operation=CODE)

    def test_route_and_status_change_are_data_only_versioned_and_audited(self) -> None:
        route = TaskClassRoute.objects.using(OWNER).get(task_class="machine_checkable")
        original = list(route.profiles)
        start = ExecutionProfile.objects.using(OWNER).get(id="fake-deterministic").revision
        try:
            with self.assertRaises(ValueError):  # CANDIDATE may not jump to ACTIVE
                apply_registry_data({"profiles": [{"id": "fake-deterministic", "status": "ACTIVE"}]}, OWNER)
            changed = apply_registry_data({"profiles": [{"id": "fake-deterministic", "status": "QUALIFIED"}]}, OWNER)
            self.assertEqual(changed, ["profiles:fake-deterministic"])
            self.assertEqual(load_registry().profiles["fake-deterministic"].revision, start + 1)
            with self.assertRaises(ResolutionDenied):  # qualified, but no route names it yet
                resolve(load_registry(), "machine_checkable", OPERATOR, operation=CODE)
            route_data = {"routes": [{"task_class": "machine_checkable", "profiles": ["fake-deterministic"]}]}
            self.assertEqual(apply_registry_data(route_data, OWNER), ["routes:machine_checkable"])
            resolved = resolve(load_registry(), "machine_checkable", OPERATOR, operation=CODE)
            self.assertEqual(resolved.id, "fake-deterministic")
            with connections[OWNER].cursor() as cursor:
                cursor.execute(
                    "SELECT actor, detail FROM audit.platform_event WHERE action = 'ai.profile_status' "
                    "AND target = 'execution_profile:fake-deterministic' ORDER BY occurred_at DESC LIMIT 1",
                )
                actor, detail = cursor.fetchone()
            self.assertEqual(actor, "service:migrate")
            self.assertEqual(
                detail if isinstance(detail, dict) else json.loads(detail),
                {"from": "CANDIDATE", "to": "QUALIFIED", "revision": start + 1},
            )
        finally:
            apply_registry_data({"routes": [{"task_class": "machine_checkable", "profiles": original}]}, OWNER)
            ExecutionProfile.objects.using(OWNER).filter(id="fake-deterministic").update(
                status="CANDIDATE", revision=start
            )

    def test_route_to_unknown_profile_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "unknown profiles"):
            apply_registry_data({"routes": [{"task_class": "planning", "profiles": ["nope"]}]}, OWNER)

    def test_resync_of_unchanged_seed_changes_nothing(self) -> None:
        self.assertEqual(apply_registry_data(read_seed(), OWNER), [])

    def test_bench_run_is_stored_by_the_runtime_role(self) -> None:
        task = load_task(TASKS_DIR / "seed-001-slugify")
        reference = (task.path / "reference_solution.py").read_text()
        profile = load_registry().profiles["fake-deterministic"]
        run = run_task(
            task, profile, Gateway({"fake": FakeAdapter({CODE: reference})}), OPERATOR, allow_unsandboxed=True
        )
        run.save()
        try:
            stored = EvaluationRun.objects.get(id=run.id)
            self.assertTrue(stored.success)
            self.assertEqual(stored.usage["worker_parent"]["cost_usd"]["value"], str(Decimal(0)))
        finally:
            EvaluationRun.objects.using(OWNER).filter(id=run.id).delete()

    def test_seed_cannot_set_revisions_start_profiles_routable_or_swap_their_model(self) -> None:
        new = {k: v for k, v in read_seed()["profiles"][0].items()} | {"id": "new-profile", "status": "ACTIVE"}
        bad = {
            "revisions are assigned": {"routes": [{"task_class": "planning", "profiles": [], "revision": 9}]},
            "must start as": {"profiles": [new]},
            "changes model or harness": {"profiles": [{"id": "fake-deterministic", "harness_id": "codex"}]},
        }
        for message, data in bad.items():
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                apply_registry_data(data, OWNER)
        self.assertFalse(ExecutionProfile.objects.using(OWNER).filter(id="new-profile").exists())

    def test_entries_missing_from_the_seed_are_reported(self) -> None:
        self.assertEqual(unlisted_entries(read_seed(), OWNER), [])
        seed = read_seed() | {"routes": []}
        self.assertIn("routes:planning", unlisted_entries(seed, OWNER))

    def test_only_a_recorded_unexpired_approval_for_the_same_task_counts(self) -> None:
        now = datetime.now(UTC)
        live = RunApproval.objects.using(OWNER).create(
            task_id="t-1", approved_by="operator:owner", approved_at=now, expires_at=now + timedelta(hours=1)
        )
        old = RunApproval.objects.using(OWNER).create(
            task_id="t-1", approved_by="operator:owner", approved_at=now, expires_at=now - timedelta(seconds=1)
        )
        try:
            ctx = RunContext(started_by="operator:owner", task_id="t-1", approval_id=live.id)
            self.assertTrue(approval_recorded(ctx))
            for name, forged in {
                "other task": RunContext(started_by="operator:owner", task_id="t-2", approval_id=live.id),
                "expired": RunContext(started_by="operator:owner", task_id="t-1", approval_id=old.id),
                "made up": RunContext(started_by="operator:owner", task_id="t-1", approval_id=uuid.uuid4()),
            }.items():
                with self.subTest(name):
                    self.assertFalse(approval_recorded(forged))
            sub = registry(make_profile("sub", credential_class="OPERATOR_SUBSCRIPTION"), implementation=["sub"])
            db_reg = Registry(profiles=sub.profiles, routes=sub.routes, approval_recorded=approval_recorded)
            self.assertEqual(resolve(db_reg, "implementation", ctx, operation=CODE).id, "sub")
            with self.assertRaises(ResolutionDenied):
                resolve(
                    db_reg,
                    "implementation",
                    RunContext(started_by="operator:owner", task_id="t-1", approval_id=uuid.uuid4()),
                    operation=CODE,
                )
        finally:
            RunApproval.objects.using(OWNER).filter(id__in=[live.id, old.id]).delete()

    def test_runtime_role_cannot_record_or_change_approvals(self) -> None:
        for sql in (
            "INSERT INTO presence_core_runapproval (id, task_id, approved_by, approved_at, expires_at) "
            "VALUES (gen_random_uuid(), 't', 'operator:owner', now(), now() + interval '1 hour')",
            "UPDATE presence_core_runapproval SET expires_at = now() + interval '1 day'",
            "DELETE FROM presence_core_runapproval",
        ):
            with self.subTest(sql=sql), self.assertRaises(DatabaseError), transaction.atomic():
                connections["default"].cursor().execute(sql)
