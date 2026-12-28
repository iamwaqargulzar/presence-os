"""PresenceBench runner skeleton (R0-007, docs/ai/presencebench.md, benchmarks/presencebench/README.md).

The worker sees only the task prompt. A trusted sandbox launcher must isolate generated code.
"""

import hashlib
import json
import os
import platform
import re
import secrets
import selectors
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from django.conf import settings

from presence_core.ai.adapters.fake import FakeAdapter
from presence_core.ai.gateway import EVALUABLE, Gateway, Operation, RunContext, RunUsage
from presence_core.ai.models import EvaluationRun, ExecutionProfile

TASKS_DIR = Path(__file__).resolve().parents[4] / "benchmarks" / "presencebench" / "tasks"
_FENCE = re.compile(r"^```(?:python|py)?[ \t]*\r?\n(.*?)\r?\n```$", re.DOTALL | re.IGNORECASE)
_MAX_OUTPUT_BYTES = 1024 * 1024
_MAX_STDOUT_BYTES = 64 * 1024
_SANDBOX_REQUIRED = "PresenceBench refuses to execute untrusted code outside a sandbox"


class SandboxRequired(RuntimeError):
    """The caller has no permitted way to execute this output."""


class SandboxError(RuntimeError):
    """The configured launcher could not run the sandbox probe."""


def confined_path(root: Path, name: str) -> Path:
    """Resolve an existing relative entry beneath a previously resolved root."""
    if not isinstance(name, str) or Path(name).is_absolute() or ".." in Path(name).parts:
        raise ValueError(f"Invalid relative benchmark path: {name!r}")
    try:
        target = (root / name).resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"Cannot resolve benchmark path: {name!r}") from exc
    if root not in target.parents:
        raise ValueError(f"Benchmark path escapes its directory: {name!r}")
    return target


def task_file(root: Path, name: str) -> Path:
    path = confined_path(root, name)
    if not path.is_file():
        raise ValueError(f"Expected a regular task file: {name!r}")
    return path


@dataclass(frozen=True)
class BenchTask:
    path: Path
    meta: dict[str, Any]
    prompt: str

    @property
    def verifier(self) -> Path:
        return task_file(self.path, self.meta["verifier"])

    def checked_verifier_bytes(self) -> bytes:
        verifier = self.verifier.read_bytes()
        if hashlib.sha256(verifier).hexdigest() != self.meta["verifier_sha256"]:
            raise ValueError(f"verifier of {self.meta['id']} does not match its pinned SHA-256; refusing to run")
        return verifier


def load_task(path: Path) -> BenchTask:
    path = path.resolve()
    meta = json.loads(task_file(path, "task.json").read_text())
    task = BenchTask(path, meta, task_file(path, meta["prompt_file"]).read_text())
    task.checked_verifier_bytes()
    return task


def _sandbox_args(command: Sequence[str]) -> tuple[str, ...]:
    if isinstance(command, (str, bytes)) or not isinstance(command, Sequence):
        raise ValueError("Sandbox command must be an argument sequence")
    args = tuple(command)
    if any(not isinstance(arg, str) or not arg or "\0" in arg for arg in args):
        raise ValueError("Sandbox arguments must be non-empty strings without NUL bytes")
    return args


def _configured_sandbox() -> tuple[str, ...]:
    command = getattr(settings, "PRESENCE_BENCH_SANDBOX_COMMAND", None)
    if command is not None and (args := _sandbox_args(command)):
        return args
    raw = os.environ.get("PRESENCE_BENCH_SANDBOX_COMMAND", "").strip()
    return _sandbox_args(shlex.split(raw)) if raw else ()


def _run_bounded(argv: list[str], cwd: str, timeout: float) -> bool:
    # Supported-platform precondition (matches CPython subprocess): SIGCHLD must not be auto-reaped
    # (neither SIG_IGN nor C-level SA_NOCLDWAIT) and no concurrent wildcard waiter may run in this process.
    if signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:
        raise RuntimeError("SIGCHLD must not be ignored while running PresenceBench verifiers")
    nonce = secrets.token_hex(16).encode("ascii")
    deadline = time.monotonic() + timeout
    proc = subprocess.Popen(  # noqa: S603 (trusted launcher argv and private copies)
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        cwd=cwd,
        env={},
    )
    already_reaped = False
    try:
        if proc.stdin is None or proc.stdout is None:
            raise RuntimeError("Missing verifier pipes")
        try:
            with proc.stdin:
                proc.stdin.write(nonce + b"\n")
        except OSError:
            return False

        buf = bytearray()
        with selectors.DefaultSelector() as selector:
            fd = proc.stdout.fileno()
            selector.register(fd, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    return False
                chunk = os.read(fd, 8192)
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > _MAX_STDOUT_BYTES:
                    return False

        # WNOWAIT leaves the exited launcher a zombie, so its PID/PGID cannot be reused before killpg below.
        while True:
            try:
                info = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
            except ChildProcessError:
                already_reaped = True
                return False
            if info is not None:
                break
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.005)
        if info.si_code != os.CLD_EXITED or info.si_status != 0:
            return False
        return buf.strip().splitlines()[-1:] == [b"presencebench:pass:" + nonce]
    finally:
        # Precondition: only this process can reap its direct child, SIGCHLD is not auto-reaped (SIG_IGN rejected
        # above; C-level SA_NOCLDWAIT is unsupported), and no concurrent wildcard waiter runs in this process;
        # the unreaped child therefore pins PGID proc.pid across killpg until proc.wait() below.
        if not already_reaped:
            try:
                os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
            except ChildProcessError:
                already_reaped = True
        if not already_reaped:
            # Always kill the group, even after a pass: descendants may outlive the launcher. Never reap before this.
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
        with suppress(subprocess.TimeoutExpired, ChildProcessError):
            proc.wait(timeout=5)
        if proc.stdin is not None:
            with suppress(OSError):
                proc.stdin.close()
        if proc.stdout is not None:
            proc.stdout.close()


def _run_verifier(launcher: tuple[str, ...], verifier: bytes, solution: bytes, timeout: float) -> bool:
    with tempfile.TemporaryDirectory() as tmp:
        argv = list(launcher)
        for name, data in (("verifier.py", verifier), ("solution.py", solution)):
            path = Path(tmp) / name
            path.write_bytes(data)
            path.chmod(0o444)
            argv.append(str(path))
        # Only the verifier and solution are staged, both read-only.
        os.chmod(tmp, 0o755)  # noqa: S103 (a different sandbox UID needs read and traversal access)
        return _run_bounded(argv, tmp, timeout)


def _probe_sandbox(launcher: tuple[str, ...], timeout: float = 10.0) -> None:
    verifier = b"""import importlib.util, sys
nonce = sys.stdin.readline().strip()
spec = importlib.util.spec_from_file_location("solution", sys.argv[1])
solution = importlib.util.module_from_spec(spec)
spec.loader.exec_module(solution)
if solution.probe() != 42:
    sys.exit(1)
print("presencebench:pass:" + nonce)
"""
    try:
        passed = _run_verifier(launcher, verifier, b"def probe(): return 42\n", timeout)
    except OSError as exc:
        raise SandboxError(f"Sandbox probe could not run: {exc}") from exc
    if not passed:
        raise SandboxError("Sandbox probe failed to return a valid pass result")


def verify(
    task: BenchTask,
    output: str,
    *,
    sandbox_command: Sequence[str] = (),
    allow_unsandboxed: bool = False,
    timeout: float = 30.0,
) -> bool:
    """Only opt into host execution for trusted test fixtures.

    The launcher's process group is killed after every run, pass or fail. A descendant that
    calls setsid() leaves that group, so production launchers must also provide PID namespace
    isolation and handle container teardown themselves (for example,
    `bwrap --unshare-pid --die-with-parent` or container cleanup).
    """
    launcher = _sandbox_args(sandbox_command)
    if not launcher:
        if not allow_unsandboxed:
            raise SandboxRequired(_SANDBOX_REQUIRED)
        launcher = (sys.executable, "-I")
    if len(output) > _MAX_OUTPUT_BYTES:
        return False
    try:
        if len(output.encode("utf-8")) > _MAX_OUTPUT_BYTES:
            return False
        source = m.group(1) if (m := _FENCE.match(output.strip())) else output
        solution = source.encode("utf-8")
    except UnicodeEncodeError:
        return False
    verifier_bytes = task.checked_verifier_bytes()
    return _run_verifier(launcher, verifier_bytes, solution, timeout)


def run_task(
    task: BenchTask,
    profile: ExecutionProfile,
    gateway: Gateway,
    ctx: RunContext,
    trial: int = 1,
    *,
    sandbox_command: Sequence[str] = (),
    allow_unsandboxed: bool = False,
) -> EvaluationRun:
    """One trial. Returns an unsaved EvaluationRun; the caller saves it as the platform role."""
    effective_sandbox = _sandbox_args(sandbox_command) or _configured_sandbox()
    if effective_sandbox:
        _probe_sandbox(effective_sandbox)
        sandbox = {
            "mode": "launcher",
            "executable": Path(effective_sandbox[0]).name,
            "command_sha256": hashlib.sha256("\0".join(effective_sandbox).encode()).hexdigest(),
        }
    elif allow_unsandboxed and profile.adapter == "fake" and isinstance(gateway.adapters.get("fake"), FakeAdapter):
        sandbox = {"mode": "unsandboxed_fake_only"}
    else:
        raise SandboxRequired(_SANDBOX_REQUIRED)
    limits = task.meta["limits"]
    started_at, started = datetime.now(UTC), time.monotonic()
    result = gateway.call(
        profile,
        Operation(task.meta["operation"]),
        {"system": task.meta["system_prompt"], "prompt": task.prompt},
        ctx,
        max_output_tokens=limits["max_output_tokens"],
        timeout_seconds=limits["max_seconds"],
        statuses=EVALUABLE,
    )
    wall = time.monotonic() - started
    usage = result.usage
    failure = ""
    if wall > limits["max_seconds"]:
        failure = "time_limit"
    elif usage.output_tokens.value is not None and usage.output_tokens.value > limits["max_output_tokens"]:
        failure = "token_limit"
    elif usage.cost_usd.value is not None and Decimal(usage.cost_usd.value) > Decimal(limits["max_cost_usd"]):
        failure = "cost_limit"
    elif not verify(
        task,
        str(result.output),
        sandbox_command=effective_sandbox,
        allow_unsandboxed=allow_unsandboxed and not effective_sandbox,
    ):
        failure = "verifier_failed"
    model, harness = profile.model, profile.harness
    return EvaluationRun(
        task_id=task.meta["id"],
        task_version=task.meta["version"],
        verifier_sha256=task.meta["verifier_sha256"],
        profile=profile,
        profile_revision=profile.revision,
        identity={
            "model": {"provider": model.provider, "id": model.provider_model_id, "version": model.version or None},
            "harness": {"id": harness.id, "version": harness.version},
            "reasoning": profile.reasoning,
            "system_prompt_sha256": hashlib.sha256(task.meta["system_prompt"].encode()).hexdigest(),
            "context_strategy": profile.context_strategy,
            "tools": [],
            "task": {"id": task.meta["id"], "version": task.meta["version"], "set": task.meta["set"]},
            "trial": trial,
            "environment": {
                "python": platform.python_version(),
                "platform": platform.system(),
                "sandbox": sandbox,
            },
        },
        trial=trial,
        success=not failure,
        failure_reason=failure,
        usage=RunUsage(worker_parent=usage).to_json(),
        wall_seconds=round(wall, 3),
        started_at=started_at,
        finished_at=datetime.now(UTC),
    )
