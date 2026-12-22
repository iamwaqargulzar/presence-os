"""Worker harness adapters (R0-011): drive a pinned harness CLI as a child process over JSON lines.

No TUI scraping, no OAuth token handling, no header or entrypoint imitation: each adapter starts the official
executable with its documented machine-readable mode and reads its events. Process control is shared:
the worker runs in its own process group, and `stop_tree` kills that group plus any process that escaped it
but still carries the run marker in its environment (E-025, E-026). Observed vs documented behaviour:
docs/ai/prime-worker-adapter.md.
"""

import json
import logging
import os
import queue
import signal
import subprocess
import threading
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import IO, Any, ClassVar

from presence_core.ai.gateway import UNAVAILABLE, CredentialClass, Grade, Measure, Usage
from presence_core.devctl.contracts import (
    Event,
    EventType,
    HandshakeError,
    RunSpec,
    WorkerStatus,
    handshake_mismatches,
)
from presence_core.observability import redact

logger = logging.getLogger("presence.devctl")
RUN_MARKER = "PRESENCE_DEVCTL_RUN_ID"
# The only parent variables a worker inherits. Credentials reach it only through RunSpec.env (ADR-0027).
INHERITED_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "TMPDIR", "XDG_CONFIG_HOME")
HANDSHAKE_SECONDS = 60.0
EXIT_GRACE_SECONDS = 1.0


@dataclass
class ActorUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cost_usd: Decimal | None = None
    model_calls: int = 0
    tool_calls: int = 0
    compactions: int = 0
    retries: int = 0
    depth: int = 0

    def usage(self, cost_grade: Grade) -> Usage:
        b = Grade.B  # provider usage as persisted and reported by the harness
        return Usage(
            input_tokens=Measure(self.input_tokens, b),
            output_tokens=Measure(self.output_tokens, b),
            provider_cache_read_tokens=Measure(self.cache_read, b),
            provider_cache_write_tokens=Measure(self.cache_write, b),
            harness_cache_tokens=UNAVAILABLE,
            cost_usd=UNAVAILABLE if self.cost_usd is None else Measure(self.cost_usd, cost_grade),
            model_calls=Measure(self.model_calls, Grade.C),
            tool_calls=Measure(self.tool_calls, Grade.C),
        )

    def measures(self) -> dict[str, Any]:
        return {
            "reasoning_tokens": UNAVAILABLE.to_json(),  # neither harness reports it separately
            "compactions": Measure(self.compactions, Grade.C).to_json(),
            "retries": Measure(self.retries, Grade.C).to_json(),
            "depth": self.depth,
        }


@dataclass
class _Run:
    spec: RunSpec
    proc: subprocess.Popen[str]
    session_id: str
    lines: queue.Queue[dict[str, Any] | None] = field(default_factory=queue.Queue)
    status: WorkerStatus = WorkerStatus.STARTING
    reason: str = ""
    usage: dict[str, ActorUsage] = field(default_factory=lambda: {"parent": ActorUsage()})
    raw: IO[str] | None = None
    last_message_id: Any = None
    started: dict[str, Any] | None = None  # the handshake message, replayed first as RUN_STARTED
    exited_at: float | None = None  # when the harness was first seen dead with its stdout still open


class ProcessWorkerAdapter:
    """The HarnessAdapter contract (presence_core.ai.interfaces) for a harness driven over JSON lines."""

    harness_id: ClassVar[str]
    checked: ClassVar[tuple[str, ...]]  # handshake fields this harness reports
    reports_children_at_start: ClassVar[bool] = False

    def __init__(self, command: Sequence[str]) -> None:
        self.command = list(command)  # the pinned executable, e.g. ["claude"]; tests point it at the fake
        self.run: _Run | None = None

    # Per-harness protocol -------------------------------------------------------------------------------
    def argv(self, spec: RunSpec, session_id: str, resume: bool) -> list[str]:
        raise NotImplementedError

    def opening(self, spec: RunSpec) -> list[dict[str, Any]]:
        raise NotImplementedError

    def observed(self, msg: Mapping[str, Any]) -> dict[str, Any] | None:
        """The handshake fields if `msg` is the harness's startup message, else None."""
        raise NotImplementedError

    def normalize(self, msg: Mapping[str, Any], run: _Run) -> list[Event]:
        raise NotImplementedError

    def message(self, text: str, mode: str) -> dict[str, Any]:
        raise NotImplementedError

    def interrupt(self) -> dict[str, Any]:
        raise NotImplementedError

    def check_credential(self, spec: RunSpec, init: Mapping[str, Any]) -> list[str]:
        return []

    # Contract -------------------------------------------------------------------------------------------
    def capabilities(self) -> dict[str, Any]:
        return {
            "harness": self.harness_id,
            "handshake": list(self.checked),
            "reports_children_at_start": self.reports_children_at_start,
            "steer": True,
            "resume": True,
        }

    def start(self, spec: RunSpec) -> str:
        return self._launch(spec, str(uuid.uuid4()), resume=False)

    def resume(self, spec: RunSpec, session_id: str) -> str:
        """Continue the same harness session (never a fresh duplicate after a disconnect, E-027)."""
        return self._launch(spec, session_id, resume=True)

    def send(self, text: str, mode: str = "follow_up") -> None:
        if mode not in ("steer", "follow_up"):
            raise ValueError(mode)
        self._write(self.message(text, mode))

    def get_state(self) -> WorkerStatus:
        return self._require().status

    def stream_events(self, wait: float = 0.0) -> Iterator[Event]:
        """Drain what the worker has written so far, normalised. Raw lines are kept, redacted, by reference."""
        run = self._require()
        if run.started is not None:
            started, run.started = run.started, None
            yield from self.normalize(started, run)
        deadline = time.monotonic() + wait
        while True:
            try:
                msg = run.lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                # A descendant that escaped can hold stdout open after the harness itself died (R0-012 kill
                # drill). Give the reader a moment to deliver the last lines, then treat it as an exit.
                if run.status in (WorkerStatus.STARTING, WorkerStatus.RUNNING) and run.proc.poll() is not None:
                    run.exited_at = run.exited_at or time.monotonic()
                    if time.monotonic() - run.exited_at > EXIT_GRACE_SECONDS:
                        run.status, run.reason = WorkerStatus.FAILED, f"exit:{run.proc.returncode}"
                        yield Event(EventType.WORKER_FAILED, data={"reason": run.reason})
                return
            if msg is None:  # stdout closed: the process ended
                if run.status in (WorkerStatus.STARTING, WorkerStatus.RUNNING):
                    run.status, run.reason = WorkerStatus.FAILED, f"exit:{run.proc.wait()}"
                    yield Event(EventType.WORKER_FAILED, data={"reason": run.reason})
                return
            yield from self.normalize(msg, run)

    def get_usage(self) -> dict[str, Usage]:
        run = self._require()
        cost_grade = Grade.D if run.spec.credential_class == CredentialClass.OPERATOR_SUBSCRIPTION else Grade.C
        return {actor: u.usage(cost_grade) for actor, u in run.usage.items()}

    def get_measures(self) -> dict[str, dict[str, Any]]:
        return {actor: u.measures() for actor, u in self._require().usage.items()}

    def get_children(self) -> list[str]:
        return [a for a in self._require().usage if a != "parent"]

    def abort_current(self) -> None:
        self._write(self.interrupt())

    def stop_tree(self, grace: float = 3.0) -> bool:
        """Stop the worker, its process group and any marked escapee. True when nothing of the run survives."""
        run = self._require()
        if run.status in (WorkerStatus.STARTING, WorkerStatus.RUNNING):
            run.status, run.reason = WorkerStatus.STOPPED, run.reason or "stopped"
        stopped = kill_run_processes(run.spec.run_id, run.proc.pid, grace, proc=run.proc)
        if run.raw:
            run.raw.close()
            run.raw = None
        return stopped

    def collect_changed_files(self) -> list[str]:
        from presence_core.devctl import git

        return git.changed_files(self._require().spec.workspace)

    def collect_session_artifacts(self) -> Path:
        return self._require().spec.session_dir

    def terminate(self) -> None:
        if self.run is not None:
            self.stop_tree()

    @property
    def session_id(self) -> str:
        return self._require().session_id

    @property
    def pgid(self) -> int:
        return self._require().proc.pid

    # Internals ------------------------------------------------------------------------------------------
    def _require(self) -> _Run:
        if self.run is None:
            raise RuntimeError("no worker started")
        return self.run

    def _write(self, msg: Mapping[str, Any]) -> None:
        stdin = self._require().proc.stdin
        if stdin is None or stdin.closed:
            raise RuntimeError("worker input closed")
        stdin.write(json.dumps(msg) + "\n")
        stdin.flush()

    def _launch(self, spec: RunSpec, session_id: str, *, resume: bool) -> str:
        if self.run is not None:
            raise RuntimeError("adapter already has a worker")  # one adapter instance per worker
        spec.session_dir.mkdir(parents=True, exist_ok=True)
        env = {k: os.environ[k] for k in INHERITED_ENV if k in os.environ} | dict(spec.env) | {RUN_MARKER: spec.run_id}
        cmd = list(self.command)
        # Tell run-sandbox whether to mount the subscription login or enable the API-key proxy (ADR-0042, ADR-0043).
        if "--" in cmd and any(Path(part).name == "run-sandbox" for part in cmd) and "worker" in cmd:
            cut = cmd.index("--")
            cred_mode = "api" if spec.credential_class == CredentialClass.API else "subscription"
            cmd = [*cmd[:cut], "--credential-class", cred_mode, *cmd[cut:]]
        # Keep event log outside worker-writable session_dir and open with O_NOFOLLOW before spawning (review N2).
        events_path = spec.session_dir.parent / "events.jsonl"
        raw_fd = os.open(events_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o640)
        raw = os.fdopen(raw_fd, "a", encoding="utf-8")
        try:
            proc = subprocess.Popen(  # noqa: S603 (pinned harness executable from settings, no shell)
                [*cmd, *self.argv(spec, session_id, resume)],
                cwd=spec.workspace,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,  # shortcut: stderr is dropped; keep a redacted copy once real runs need it
                text=True,
                start_new_session=True,  # its own process group, so stop_tree reaches every descendant
            )
        except BaseException:
            raw.close()
            raise
        run = _Run(spec=spec, proc=proc, session_id=session_id, raw=raw)
        self.run = run
        threading.Thread(target=self._read, args=(run,), daemon=True).start()
        for opening in self.opening(spec):
            self._write(opening)
        deadline = time.monotonic() + HANDSHAKE_SECONDS
        while True:
            msg: dict[str, Any] | None
            try:
                msg = run.lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                msg = None
            if msg is None:
                self.stop_tree()
                raise HandshakeError("no_handshake")
            observed = self.observed(msg)
            if observed is None:
                continue  # output before the startup message is ignored, never trusted
            bad = handshake_mismatches(spec, observed, self.checked)
            if observed.get("session_id") != session_id:
                bad.append(f"session_id:{observed.get('session_id')!r}")
            bad += self.check_credential(spec, msg)
            if bad:
                self.stop_tree()
                raise HandshakeError(*bad)
            run.status = WorkerStatus.RUNNING
            run.started = msg
            return session_id

    def _read(self, run: _Run) -> None:
        stdout = run.proc.stdout
        if stdout is None:
            return
        for line in stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if run.raw is not None and not run.raw.closed:
                clean, _ = redact(msg)  # E-036: nothing unredacted reaches storage
                try:
                    run.raw.write(json.dumps(clean, default=str) + "\n")
                    run.raw.flush()  # durable before the controller acts on it
                except ValueError:
                    pass  # closed by stop_tree on another thread
            run.lines.put(msg)
        run.lines.put(None)


def kill_run_processes(
    run_id: str, pgid: int | None, grace: float = 3.0, proc: subprocess.Popen[str] | None = None
) -> bool:
    """SIGTERM then SIGKILL the run's process group and marked escapees; True once none is left."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for target in _run_pids(run_id, pgid):
            try:
                os.kill(target, sig)
            except ProcessLookupError, PermissionError:
                pass
        if pgid is not None:
            try:
                os.killpg(pgid, sig)
            except ProcessLookupError, PermissionError:
                # Under sudo run-sandbox the child is root-owned (review N3); container stop terminates it.
                pass
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            if proc is not None:
                proc.poll()  # reap our direct child so it does not linger as a zombie
            if not _alive(run_id, pgid, proc=proc):
                return True
            time.sleep(0.05)
    return not _alive(run_id, pgid, proc=proc)


def _alive(run_id: str, pgid: int | None, proc: subprocess.Popen[str] | None = None) -> bool:
    if proc is not None and proc.poll() is None:
        return True
    return bool(_run_pids(run_id, pgid))


def _run_pids(run_id: str, pgid: int | None) -> list[int]:
    """Live (non-zombie) processes of this user in the group or carrying the run marker. Linux /proc only."""
    marker = f"{RUN_MARKER}={run_id}".encode()
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            if entry.stat().st_uid != os.getuid():
                continue
            stat = (entry / "stat").read_text().rsplit(")", 1)[1].split()
            if stat[0] == "Z":
                continue
            if (pgid is not None and int(stat[2]) == pgid) or marker in (entry / "environ").read_bytes().split(b"\0"):
                found.append(int(entry.name))
        except OSError, IndexError, ValueError:
            continue
    return found


def marked_runs() -> set[str]:
    """Run IDs carried by any live process of this user (the run marker). Linux /proc only."""
    prefix = f"{RUN_MARKER}=".encode()
    found = set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            if entry.stat().st_uid != os.getuid():
                continue
            if (entry / "stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                continue
            for var in (entry / "environ").read_bytes().split(b"\0"):
                if var.startswith(prefix):
                    found.add(var[len(prefix) :].decode(errors="replace"))
        except OSError, IndexError:
            continue
    return found


def _add_usage(u: ActorUsage, usage: Mapping[str, Any], keys: Mapping[str, str]) -> None:
    for attr, key in keys.items():
        value = usage.get(key)
        if isinstance(value, int):
            setattr(u, attr, getattr(u, attr) + value)


class ClaudeCodeWorkerAdapter(ProcessWorkerAdapter):
    """Official Claude Code CLI in its stream-json mode: the process protocol the Claude Agent SDK itself uses.

    Reasoning is set by `--effort`; the CLI does not echo it back, so the handshake cannot observe it.
    Session isolation: a fresh `--session-id` per run in a worktree no other run uses.
    """

    harness_id = "claude-code-agent-sdk"
    checked = ("version", "model", "cwd")
    _USAGE: ClassVar[dict[str, str]] = {
        "input_tokens": "input_tokens",
        "output_tokens": "output_tokens",
        "cache_read": "cache_read_input_tokens",
        "cache_write": "cache_creation_input_tokens",
    }

    def argv(self, spec: RunSpec, session_id: str, resume: bool) -> list[str]:
        args = [
            "--print",
            "--output-format=stream-json",
            "--input-format=stream-json",
            "--verbose",
            f"--model={spec.provider_model_id}",
            # Settings come only from the controller's file outside the workspace: no user, project or local
            # settings and no project MCP servers, so a worker cannot steer a later session through them (E-035).
            "--setting-sources=",
            f"--settings={self.settings_file(spec)}",
            "--strict-mcp-config",
            "--permission-mode=acceptEdits",
            f"--max-budget-usd={spec.limits.usd}",
            f"--resume={session_id}" if resume else f"--session-id={session_id}",
        ]
        if effort := spec.reasoning.get("effort"):
            args.append(f"--effort={effort}")
        if spec.allowed_tools:
            args.append("--allowedTools=" + ",".join(spec.allowed_tools))
        return args

    @staticmethod
    def settings_file(spec: RunSpec) -> Path:
        # Place controller-settings.json outside worker-writable session_dir and open with O_NOFOLLOW (review N2).
        path = spec.session_dir.parent / "controller-settings.json"
        settings: dict[str, Any] = {"disableAllHooks": True, "enableAllProjectMcpServers": False}
        if spec.harness_login:
            # The harness reads its own login; its file tools must not (E-087). '//' makes the path absolute in
            # Claude Code permission rules. Shell reads are not covered by these rules: ADR-0043 records that gap.
            settings["permissions"] = {"deny": [f"Read(/{spec.harness_login})", f"Edit(/{spec.harness_login})"]}
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o640)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(settings))
        return path

    def opening(self, spec: RunSpec) -> list[dict[str, Any]]:
        return [self.message(spec.task_contract, "follow_up")]

    def message(self, text: str, mode: str) -> dict[str, Any]:
        return {"type": "user", "message": {"role": "user", "content": text}, "parent_tool_use_id": None}

    def interrupt(self) -> dict[str, Any]:
        return {"type": "control_request", "request_id": str(uuid.uuid4()), "request": {"subtype": "interrupt"}}

    def observed(self, msg: Mapping[str, Any]) -> dict[str, Any] | None:
        if msg.get("type") != "system" or msg.get("subtype") != "init":
            return None
        cwd = msg.get("cwd")
        return {
            "version": msg.get("claude_code_version"),
            "model": msg.get("model"),
            "cwd": str(Path(cwd).resolve()) if isinstance(cwd, str) else cwd,
            "session_id": msg.get("session_id"),
        }

    def check_credential(self, spec: RunSpec, init: Mapping[str, Any]) -> list[str]:
        # "none" means the operator's claude.ai login; anything else is an API key. Never mix them.
        subscription = init.get("apiKeySource") == "none"
        if subscription != (spec.credential_class == CredentialClass.OPERATOR_SUBSCRIPTION):
            return [f"credential_source:{init.get('apiKeySource')!r}"]
        return []

    def normalize(self, msg: Mapping[str, Any], run: _Run) -> list[Event]:
        kind, sub = msg.get("type"), msg.get("subtype")
        if kind == "system":
            if sub == "init":
                return [Event(EventType.RUN_STARTED, data={"session": msg.get("session_id")})]
            if sub == "compact_boundary":
                run.usage["parent"].compactions += 1
                return [Event(EventType.COMPACTION_FINISHED)]
            if sub == "api_retry":
                run.usage["parent"].retries += 1
                return [Event(EventType.RETRY_STARTED, data={"attempt": msg.get("attempt")})]
            return []
        if kind == "assistant":
            return self._assistant(msg, run)
        if kind == "user":
            events = []
            for block in _blocks(msg):
                if block.get("type") == "tool_result":
                    tool_id = str(block.get("tool_use_id"))
                    actor = _actor(msg)
                    events.append(Event(EventType.TOOL_FINISHED, actor, {"error": bool(block.get("is_error"))}))
                    if f"child:{tool_id}" in run.usage:
                        events.append(Event(EventType.CHILD_FINISHED, f"child:{tool_id}"))
            return events
        if kind == "rate_limit_event":
            info = msg.get("rate_limit_info") or {}
            if info.get("status") == "rejected":
                return self._limit(run, f"rate_limit:{info.get('rateLimitType')}", info.get("resetsAt"))
            return [Event(EventType.USAGE_SNAPSHOT, data={"rate_limit": info.get("status")})]
        if kind == "result":
            parent = run.usage["parent"]
            if isinstance(msg.get("total_cost_usd"), int | float):
                parent.cost_usd = Decimal(str(msg["total_cost_usd"]))  # the whole session, children included
            if msg.get("api_error_status") == 429 or "limit" in str(msg.get("terminal_reason") or ""):
                return self._limit(run, f"limit:{msg.get('terminal_reason') or 429}", None)
            if msg.get("is_error") or sub != "success":
                run.status, run.reason = WorkerStatus.FAILED, str(sub)
                return [Event(EventType.WORKER_FAILED, data={"reason": sub})]
            run.status = WorkerStatus.FINISHED
            return [Event(EventType.RUN_FINISHED, data={"turns": msg.get("num_turns")}), Event(EventType.WORKER_IDLE)]
        return []

    def _assistant(self, msg: Mapping[str, Any], run: _Run) -> list[Event]:
        actor = _actor(msg)
        events = []
        if actor not in run.usage:
            run.usage[actor] = ActorUsage(depth=1)  # Claude Code subagents cannot start their own
            events.append(Event(EventType.CHILD_CREATED, actor, {"depth": 1}))
        u = run.usage[actor]
        inner = msg.get("message") or {}
        message_id = inner.get("id")
        if message_id is not None and message_id != run.last_message_id:  # one event per content block
            run.last_message_id = message_id
            u.model_calls += 1
            _add_usage(u, inner.get("usage") or {}, self._USAGE)
            events.append(Event(EventType.MODEL_MESSAGE, actor))
        for block in _blocks(msg):
            if block.get("type") == "tool_use":
                u.tool_calls += 1
                events.append(Event(EventType.TOOL_STARTED, actor, {"tool": block.get("name")}))
        return events

    @staticmethod
    def _limit(run: _Run, reason: str, resets_at: Any) -> list[Event]:
        run.status, run.reason = WorkerStatus.LIMIT_REACHED, reason
        return [Event(EventType.LIMIT_REACHED, data={"reason": reason, "resets_at": resets_at})]


def _actor(msg: Mapping[str, Any]) -> str:
    parent = msg.get("parent_tool_use_id")
    return "parent" if parent is None else f"child:{parent}"


def _blocks(msg: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    content = (msg.get("message") or {}).get("content")
    return [b for b in content if isinstance(b, Mapping)] if isinstance(content, list) else []


class PrimeWorkerAdapter(ProcessWorkerAdapter):
    """Prime Agent in `--mode rpc`. Event names are assumed (not published by Prime); the handshake fails closed.

    Prime reports its version, model, thinking level, working directory, session directory and live children
    at startup, so all five are checked.
    """

    harness_id = "prime-agent"
    checked = ("version", "model", "reasoning", "cwd", "session_dir")
    reports_children_at_start = True
    _USAGE: ClassVar[dict[str, str]] = {
        "input_tokens": "input",
        "output_tokens": "output",
        "cache_read": "cacheRead",
        "cache_write": "cacheWrite",
    }
    _SIMPLE: ClassVar[dict[str, EventType]] = {
        "turn_start": EventType.TURN_STARTED,
        "turn_end": EventType.TURN_FINISHED,
        "tool_execution_end": EventType.TOOL_FINISHED,
        "auto_compaction_start": EventType.COMPACTION_STARTED,
        "auto_retry_end": EventType.RETRY_FINISHED,
        "child_end": EventType.CHILD_FINISHED,
    }

    def argv(self, spec: RunSpec, session_id: str, resume: bool) -> list[str]:
        args = [
            "--mode",
            "rpc",
            "--model",
            spec.provider_model_id,
            "--thinking",
            str(spec.reasoning.get("effort", "off")),
            "--session-dir",
            str(spec.session_dir),
            "--no-self-refine",  # E-032: refinement stays disabled for pinned profiles
        ]
        return [*args, "--resume", session_id] if resume else [*args, "--session-id", session_id]

    def opening(self, spec: RunSpec) -> list[dict[str, Any]]:
        return [self.message(spec.task_contract, "prompt")]

    def message(self, text: str, mode: str) -> dict[str, Any]:
        return {"type": mode, "message": text}

    def interrupt(self) -> dict[str, Any]:
        return {"type": "abort"}

    def observed(self, msg: Mapping[str, Any]) -> dict[str, Any] | None:
        if msg.get("type") != "ready":
            return None
        return {
            "version": msg.get("version"),
            "model": msg.get("model"),
            "reasoning": {"effort": msg.get("thinking")} if msg.get("thinking") not in (None, "off") else {},
            "cwd": str(Path(msg["cwd"]).resolve()) if isinstance(msg.get("cwd"), str) else None,
            "session_dir": str(Path(msg["session_dir"]).resolve()) if isinstance(msg.get("session_dir"), str) else None,
            "session_id": msg.get("session_id"),
            "children": msg.get("children"),
        }

    def normalize(self, msg: Mapping[str, Any], run: _Run) -> list[Event]:
        kind = msg.get("type")
        actor = f"child:{msg['child']}" if msg.get("child") else "parent"
        u = run.usage.setdefault(actor, ActorUsage())
        if kind == "ready":
            return [Event(EventType.RUN_STARTED, data={"session": msg.get("session_id")})]
        if kind in self._SIMPLE:
            return [Event(self._SIMPLE[kind], actor)]
        if kind == "message_end":
            usage = msg.get("usage") or {}
            u.model_calls += 1
            _add_usage(u, usage, self._USAGE)
            if isinstance(usage.get("cost"), int | float):
                u.cost_usd = (u.cost_usd or Decimal(0)) + Decimal(str(usage["cost"]))
            return [Event(EventType.MODEL_MESSAGE, actor)]
        if kind == "tool_execution_start":
            u.tool_calls += 1
            return [Event(EventType.TOOL_STARTED, actor, {"tool": msg.get("tool")})]
        if kind == "auto_compaction_end":
            u.compactions += 1
            return [Event(EventType.COMPACTION_FINISHED, actor)]
        if kind == "auto_retry_start":
            u.retries += 1
            return [Event(EventType.RETRY_STARTED, actor)]
        if kind == "child_start":
            depth = int(msg.get("depth", 1))
            child = f"child:{msg.get('id')}"
            run.usage.setdefault(child, ActorUsage()).depth = depth
            return [Event(EventType.CHILD_CREATED, child, {"depth": depth})]
        if kind == "limit":
            run.status, run.reason = WorkerStatus.LIMIT_REACHED, f"limit:{msg.get('reason')}"
            return [Event(EventType.LIMIT_REACHED, data={"reason": run.reason, "resets_at": msg.get("resets_at")})]
        if kind == "error":
            run.status, run.reason = WorkerStatus.FAILED, str(msg.get("reason", "error"))
            return [Event(EventType.WORKER_FAILED, data={"reason": run.reason})]
        if kind == "agent_end":
            run.status = WorkerStatus.FINISHED
            return [Event(EventType.RUN_FINISHED), Event(EventType.WORKER_IDLE)]
        return []


ADAPTERS: dict[str, type[ProcessWorkerAdapter]] = {
    a.harness_id: a for a in (ClaudeCodeWorkerAdapter, PrimeWorkerAdapter)
}
