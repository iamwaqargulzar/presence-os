"""Worker harness adapters (R0-011): drive a pinned harness CLI as a child process over JSON lines.

No TUI scraping, no OAuth token handling, no header or entrypoint imitation: each adapter starts the official
executable with its documented machine-readable mode and reads its events. Process control is shared:
the worker runs in its own process group, and `stop_tree` kills that group plus any process that escaped it
but still carries the run marker in its environment (E-025, E-026). Observed vs documented behaviour:
docs/ai/prime-worker-adapter.md.
"""

import hashlib
import json
import logging
import os
import queue
import re
import selectors
import signal
import subprocess
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import IO, Any, ClassVar, Never

from presence_core.ai.gateway import UNAVAILABLE, CredentialClass, Grade, Measure, Usage
from presence_core.devctl.contracts import (
    Event,
    EventType,
    HandshakeError,
    Refused,
    RunSpec,
    WorkerStatus,
    handshake_mismatches,
)
from presence_core.observability import redact

logger = logging.getLogger("presence.devctl")
RUN_MARKER = "PRESENCE_DEVCTL_RUN_ID"
ATTEMPT_MARKER = "PRESENCE_DEVCTL_LAUNCH_ATTEMPT_ID"
# The only parent variables a worker inherits. Credentials reach it only through RunSpec.env (ADR-0027).
INHERITED_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "TMPDIR", "XDG_CONFIG_HOME")
HANDSHAKE_SECONDS = 60.0
EXIT_GRACE_SECONDS = 1.0
WRITE_SECONDS = 5.0
MAX_LINE_BYTES = 1024 * 1024
MAX_QUEUE_ITEMS = 256
MAX_DRAIN_BATCH = 256
MAX_RAW_BYTES = 64 * 1024 * 1024
MAX_JSON_DEPTH = 64
MAX_ACTORS = 256
MAX_MESSAGE_IDS = 4096
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}")
_EFFORTS = frozenset({"off", "minimal", "low", "medium", "high", "xhigh", "max"})
# The credentials each harness may run on. Prime gets a subscription only once it has a login of its own in the sandbox
# and reports at startup which one it uses: today the only mounted login is Claude Code's.
HARNESS_CREDENTIALS: Mapping[str, frozenset[CredentialClass]] = {
    "claude-code-agent-sdk": frozenset({CredentialClass.API, CredentialClass.OPERATOR_SUBSCRIPTION}),
    "prime-agent": frozenset({CredentialClass.API}),
}
# One Claude Code permission rule, `Tool` or `Tool(specifier)`. The list is joined with commas, so a rule holds none.
_TOOL = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,127}(\((?=[^)]*[!-'*-~])[ -'*+\--~]{1,512}\))?")


def parse_credential_class(raw: object) -> CredentialClass:
    """The one reading of a stored credential class. Anything but an exact value is refused, never defaulted."""
    if isinstance(raw, str):
        try:
            return CredentialClass(raw)
        except ValueError:
            pass
    raise Refused("invalid_credential_class")


def check_harness_credential(harness: str, raw: object) -> None:
    if parse_credential_class(raw) not in HARNESS_CREDENTIALS.get(harness, frozenset()):
        raise Refused("harness_credential_mismatch")


def check_launch(spec: RunSpec, session_id: str) -> None:
    """Refuse a value that a harness could read as something other than what it is, before it reaches an argv."""
    parse_credential_class(spec.credential_class)
    if not isinstance(spec.provider_model_id, str) or not _MODEL.fullmatch(spec.provider_model_id):
        raise Refused("invalid_model")
    effort = spec.reasoning.get("effort", "off") if isinstance(spec.reasoning, Mapping) else None
    if not isinstance(effort, str) or effort not in _EFFORTS:
        raise Refused("invalid_reasoning")
    try:
        canonical = str(uuid.UUID(session_id)) == session_id
    except AttributeError, TypeError, ValueError:
        canonical = False
    if not canonical:
        raise Refused("invalid_session_id")
    tools = spec.allowed_tools
    if isinstance(tools, str) or not all(isinstance(t, str) and _TOOL.fullmatch(t) for t in tools):
        raise Refused("invalid_allowed_tools")


@dataclass(frozen=True)
class _StreamEnd:
    error: str


def _reject_non_finite(value: str) -> Never:
    raise ValueError("non_finite")


def _check_depth(value: Any, depth: int = 0) -> None:
    if isinstance(value, dict | list):
        if depth >= MAX_JSON_DEPTH:
            raise ValueError("json_depth")
        for item in value.values() if isinstance(value, dict) else value:
            _check_depth(item, depth + 1)


@dataclass
class ActorUsage:
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read: int | None = None
    cache_write: int | None = None
    cost_usd: Decimal | None = None
    model_calls: int = 0
    tool_calls: int = 0
    compactions: int = 0
    retries: int = 0
    depth: int = 0
    incomplete: set[str] = field(default_factory=set)  # metrics that at least one model call did not report

    def usage(self, cost_grade: Grade) -> Usage:
        def reported(name: str, grade: Grade = Grade.B) -> Measure:
            # A sum with a call missing is not the total, so it is unavailable, not a smaller number (M3).
            value = None if name in self.incomplete else getattr(self, name)
            return UNAVAILABLE if value is None else Measure(value, grade)

        return Usage(
            input_tokens=reported("input_tokens"),
            output_tokens=reported("output_tokens"),
            provider_cache_read_tokens=reported("cache_read"),
            provider_cache_write_tokens=reported("cache_write"),
            harness_cache_tokens=UNAVAILABLE,
            cost_usd=reported("cost_usd", cost_grade),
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
    proc: subprocess.Popen[bytes]
    session_id: str
    lines: queue.Queue[dict[str, Any] | _StreamEnd] = field(default_factory=lambda: queue.Queue(MAX_QUEUE_ITEMS))
    pending: deque[Event] = field(default_factory=deque)
    reader_thread: threading.Thread | None = None
    stop_event: threading.Event = field(default_factory=threading.Event)
    reader_error: str = ""
    status: WorkerStatus = WorkerStatus.STARTING
    reason: str = ""
    usage: dict[str, ActorUsage] = field(default_factory=lambda: {"parent": ActorUsage()})
    active_children: set[str] = field(default_factory=set)
    peak_children: int = 0  # most children alive at once; `usage` also keeps the finished ones
    seen_message_ids: dict[str, set[str]] = field(default_factory=dict)
    started: dict[str, Any] | None = None  # the handshake message, replayed first as RUN_STARTED
    exited_at: float | None = None  # when the harness was first seen dead with its stdout still open


def _stdout_lines(stdout: IO[bytes], run: _Run) -> Iterator[bytes]:
    """A descendant can keep the write end open forever, even halfway through a line."""
    with selectors.DefaultSelector() as selector:
        pipe = not stdout.seekable()
        if pipe:
            os.set_blocking(stdout.fileno(), False)
            selector.register(stdout, selectors.EVENT_READ)
        partial = bytearray()
        while not run.stop_event.is_set():
            # Drain BufferedReader's own buffer before polling the underlying descriptor.
            chunk = stdout.readline(MAX_LINE_BYTES + 1 - len(partial))
            if not chunk and pipe:
                if not selector.select(0.05):
                    continue
                # With a single reader, empty after readiness means EOF, not EAGAIN.
                chunk = stdout.readline(MAX_LINE_BYTES + 1 - len(partial))
            if not chunk:
                if partial:
                    yield bytes(partial)
                yield b""  # clean EOF, distinct from cancellation or a framing error
                return
            partial.extend(chunk)
            if len(partial) > MAX_LINE_BYTES and not partial.endswith(b"\n"):
                run.reader_error = "line_too_large"
                return
            if partial.endswith(b"\n"):
                yield bytes(partial)
                partial.clear()
        run.reader_error = "incomplete_drain"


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
        try:
            _string(msg.get("type"))
            return self._normalize(msg, run)
        except _ProtocolError as exc:
            return _fail(run, f"protocol_error:{exc}")

    def _normalize(self, msg: Mapping[str, Any], run: _Run) -> list[Event]:
        raise NotImplementedError

    @staticmethod
    def _limit(run: _Run, reason: str, resets_at: Any) -> list[Event]:
        if run.status in _TERMINAL:
            return []
        if resets_at is not None and type(resets_at) not in (int, float):
            raise _ProtocolError("invalid_reset")
        run.status, run.reason = WorkerStatus.LIMIT_REACHED, _safe_reason(reason)
        return [Event(EventType.LIMIT_REACHED, data={"reason": run.reason, "resets_at": resets_at})]

    def message(self, text: str, mode: str) -> dict[str, Any]:
        raise NotImplementedError

    def interrupt(self) -> dict[str, Any]:
        raise NotImplementedError

    def check_credential(self, spec: RunSpec, init: Mapping[str, Any]) -> list[str]:
        """What the startup message says about the credential in use that contradicts the run's class."""
        raise NotImplementedError  # every harness decides this for itself; none inherits "fine"

    # Contract -------------------------------------------------------------------------------------------
    def capabilities(self) -> dict[str, Any]:
        return {
            "harness": self.harness_id,
            "handshake": list(self.checked),
            "reports_children_at_start": self.reports_children_at_start,
            "steer": True,
            "resume": True,
        }

    def start(self, spec: RunSpec, session_id: str | None = None) -> str:
        """`session_id` lets the caller record the session before the process exists (B02)."""
        return self._launch(spec, session_id or str(uuid.uuid4()), resume=False)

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
        # Zero wait drains immediately available messages only, with a finite processing budget too.
        deadline = time.monotonic() + (wait if wait > 0 else 0.05)
        consumed = emitted = 0
        while emitted < MAX_DRAIN_BATCH:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if run.pending:
                emitted += 1
                yield run.pending.popleft()
                continue
            if consumed >= MAX_DRAIN_BATCH:
                return
            msg: dict[str, Any] | _StreamEnd
            try:
                if run.started is not None:
                    msg, run.started = run.started, None
                else:
                    msg = run.lines.get(timeout=remaining if wait > 0 else 0)
            except queue.Empty:
                # A descendant can hold stdout open after the harness itself died.
                if run.status in (WorkerStatus.STARTING, WorkerStatus.RUNNING):
                    code = _exit_code(run.proc)
                    if code is not None:
                        run.exited_at = run.exited_at or time.monotonic()
                        if time.monotonic() - run.exited_at > EXIT_GRACE_SECONDS:
                            yield from _fail(run, f"exit:{code}")
                return
            if isinstance(msg, _StreamEnd):
                if msg.error:
                    yield from _fail(run, f"stream:{msg.error}")
                elif run.status in (WorkerStatus.STARTING, WorkerStatus.RUNNING):
                    code = _exit_code(run.proc)
                    yield from _fail(run, "eof_while_running" if code is None else f"exit:{code}")
                return
            consumed += 1
            run.pending.extend(self.normalize(msg, run))

    def drain_final_events(self) -> Iterator[Event]:
        """Once stopped, never verify a partial batch that could hide a late failure."""
        yield from self.stream_events()
        run = self._require()
        if run.pending or not run.lines.empty():
            yield from _fail(run, "stream:incomplete_drain")

    def get_usage(self) -> dict[str, Usage]:
        run = self._require()
        cost_grade = Grade.D if run.spec.credential_class == CredentialClass.OPERATOR_SUBSCRIPTION else Grade.C
        return {actor: u.usage(cost_grade) for actor, u in run.usage.items()}

    def get_measures(self) -> dict[str, dict[str, Any]]:
        run = self._require()
        measures = {actor: u.measures() for actor, u in run.usage.items()}
        measures["parent"]["peak_concurrent_children"] = Measure(run.peak_children, Grade.C).to_json()
        return measures

    def get_children(self) -> list[str]:
        return [a for a in self._require().usage if a != "parent"]

    def abort_current(self) -> None:
        self._write(self.interrupt())

    def stop_tree(self, grace: float = 3.0) -> bool:
        """Stop this launch: its process group and any marked escapee. True when nothing of it survives."""
        run = self._require()
        if run.status in (WorkerStatus.STARTING, WorkerStatus.RUNNING):
            run.status, run.reason = WorkerStatus.STOPPED, run.reason or "stopped"
        if run.proc.stdin is not None:
            run.proc.stdin.close()
        stopped = self._kill(run.spec, run.proc, grace)
        # The reader closes stdout. Closing a buffered pipe here could wait forever on its read lock.
        reader = run.reader_thread
        if reader is not None and reader.ident is not None:
            reader.join(timeout=0.5)  # drain final output through EOF before forcing shutdown
            if reader.is_alive():
                run.stop_event.set()
                reader.join(timeout=1.5)
            return stopped and not reader.is_alive()
        if run.proc.stdout is not None:
            run.proc.stdout.close()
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

    @staticmethod
    def _kill(spec: RunSpec, proc: subprocess.Popen[bytes], grace: float = 3.0) -> bool:
        # By attempt when there is one: a newer launch of the same run carries the same run marker.
        if spec.launch_attempt_id:
            return kill_run_processes(spec.launch_attempt_id, proc.pid, grace, proc=proc, marker=ATTEMPT_MARKER)
        return kill_run_processes(spec.run_id, proc.pid, grace, proc=proc)

    def _write(self, msg: Mapping[str, Any], *, deadline: float | None = None) -> None:
        run = self._require()
        stdin = run.proc.stdin
        if stdin is None or stdin.closed:
            raise HandshakeError("input_closed")
        end = time.monotonic() + WRITE_SECONDS
        if deadline is not None:
            end = min(end, deadline)
        data = memoryview((json.dumps(msg) + "\n").encode())
        try:
            with selectors.DefaultSelector() as selector:
                os.set_blocking(stdin.fileno(), False)
                selector.register(stdin, selectors.EVENT_WRITE)
                while data:
                    remaining = end - time.monotonic()
                    if remaining <= 0 or run.stop_event.is_set() or not selector.select(remaining):
                        raise HandshakeError("input_timeout")
                    try:
                        data = data[os.write(stdin.fileno(), data) :]
                    except BlockingIOError:
                        continue
        except (OSError, ValueError) as exc:
            raise HandshakeError("input_closed") from exc

    def _launch(self, spec: RunSpec, session_id: str, *, resume: bool) -> str:
        if self.run is not None:
            raise RuntimeError("adapter already has a worker")  # one adapter instance per worker
        check_launch(spec, session_id)
        spec.session_dir.mkdir(parents=True, exist_ok=True)
        env = {k: os.environ[k] for k in INHERITED_ENV if k in os.environ} | dict(spec.env) | {RUN_MARKER: spec.run_id}
        if spec.launch_attempt_id:
            env[ATTEMPT_MARKER] = spec.launch_attempt_id
        # Keep event log outside worker-writable session_dir and open with O_NOFOLLOW before spawning (review N2).
        events_path = spec.session_dir.parent / "events.jsonl"
        raw_fd = os.open(events_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o640)
        raw = os.fdopen(raw_fd, "a", encoding="utf-8")
        try:
            proc = subprocess.Popen(  # noqa: S603 (pinned harness executable from settings, no shell)
                [*self.command, *self.argv(spec, session_id, resume)],
                cwd=spec.workspace,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,  # shortcut: stderr is dropped; keep a redacted copy once real runs need it
                text=False,
                start_new_session=True,  # its own process group, so stop_tree reaches every descendant
            )
        except BaseException:
            raw.close()
            raise
        try:
            run = self.run = _Run(spec=spec, proc=proc, session_id=session_id)
            deadline = time.monotonic() + HANDSHAKE_SECONDS
            run.reader_thread = threading.Thread(target=self._read, args=(run, raw), daemon=True)
            run.reader_thread.start()
            for opening in self.opening(spec):
                self._write(opening, deadline=deadline)
            while (remaining := deadline - time.monotonic()) > 0:
                try:
                    msg = run.lines.get(timeout=remaining)
                except queue.Empty:
                    break
                if isinstance(msg, _StreamEnd):
                    raise HandshakeError(f"stream:{msg.error}" if msg.error else "no_handshake")
                try:
                    observed = self.observed(msg)
                except HandshakeError as exc:
                    run.status, run.reason = WorkerStatus.FAILED, str(exc)
                    raise
                if observed is None:
                    continue
                bad = handshake_mismatches(spec, observed, self.checked)
                if observed.get("session_id") != session_id:
                    bad.append("session_id")
                bad += self.check_credential(spec, msg)
                if bad:
                    raise HandshakeError(*(redact(value)[0][:80] for value in bad))
                run.status = WorkerStatus.RUNNING
                run.started = msg
                return session_id
            raise HandshakeError("no_handshake")
        except BaseException:
            if self.run is None:  # allocating the run itself failed
                raw.close()
                self._kill(spec, proc)
                if proc.stdin is not None:
                    proc.stdin.close()
                if proc.stdout is not None:
                    proc.stdout.close()
            else:
                self.stop_tree()
                if self.run.reader_thread is None or self.run.reader_thread.ident is None:
                    raw.close()  # ownership never transferred
            raise

    def _read(self, run: _Run, raw: IO[str]) -> None:
        stdout = run.proc.stdout
        run.reader_error = "unexpected_reader_error"
        try:
            if stdout is None:
                run.reader_error = "missing_stdout"
                return
            raw_bytes = raw.tell()  # include previous attempts on resume
            for line in _stdout_lines(stdout, run):
                if not line:
                    run.reader_error = ""
                    break
                try:
                    msg = json.loads(line.decode("utf-8"), parse_constant=_reject_non_finite)
                    if not isinstance(msg, dict):
                        raise ValueError("not_object")
                    _check_depth(msg)
                except UnicodeDecodeError:
                    run.reader_error = "invalid_utf8"
                    break
                except ValueError, RecursionError:
                    run.reader_error = "invalid_json"
                    break
                clean, _ = redact(msg)
                record = json.dumps(clean, allow_nan=False) + "\n"  # ASCII escapes, one byte per character
                raw_bytes += len(record)
                if raw_bytes > MAX_RAW_BYTES:
                    run.reader_error = "raw_too_large"
                    break
                raw.write(record)
                raw.flush()
                while not run.stop_event.is_set():
                    try:
                        run.lines.put(msg, timeout=0.05)
                        break
                    except queue.Full:
                        continue
                else:
                    run.reader_error = "incomplete_drain"
                    break
        except RecursionError, OSError, ValueError:
            run.reader_error = "reader_error"
        except Exception:
            # The consumer receives a fixed failure code, never an exception containing worker data.
            run.reader_error = "unexpected_reader_error"
        finally:
            for stream in (raw, stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError, ValueError:
                        run.reader_error = run.reader_error or "close_error"
            # Preserve every queued message on normal EOF. Only forced shutdown may evict one.
            while True:
                try:
                    run.lines.put(_StreamEnd(run.reader_error), timeout=0.05)
                    break
                except queue.Full:
                    if run.stop_event.is_set():
                        try:
                            run.lines.get_nowait()
                        except queue.Empty:
                            continue
                        run.reader_error = run.reader_error or "queue_full"


def _exit_code(proc: subprocess.Popen[bytes]) -> int | None:
    """Observe exit without releasing the leader PID before group teardown."""
    if proc.returncode is not None:
        return proc.returncode
    result = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    if result is None:
        return None
    return result.si_status if result.si_code == os.CLD_EXITED else -result.si_status


def kill_run_processes(
    run_id: str,
    pgid: int | None,
    grace: float = 3.0,
    proc: subprocess.Popen[bytes] | None = None,
    marker: str = RUN_MARKER,
    exclude_marker: str | None = None,
) -> bool:
    """SIGTERM then SIGKILL the run's process group and marked escapees; True once none is left.

    With ATTEMPT_MARKER, `run_id` is a launch attempt ID and only that launch is reached.
    With `exclude_marker=ATTEMPT_MARKER`, legacy unlabelled teardown skips any newer attempt-marked process (B1).
    """
    if pgid is not None and (type(pgid) is not int or pgid <= 1 or pgid == os.getpgrp()):
        pgid = None
    # An unreaped leader reserves its PGID even after exit. Keep it through escalation
    # so descendants that cleared their environment still receive the group SIGKILL.
    for sig in (signal.SIGTERM, signal.SIGKILL):
        owned = proc is not None and proc.pid == pgid and proc.returncode is None
        # After restart or reaping, the number alone proves nothing. Discover by marker first,
        # then verify group membership before signalling the group (an escapee alone cannot vouch for it).
        targets = _run_pids(run_id, pgid if owned else None, marker, exclude_marker)
        members: set[int] = set()
        if pgid is not None:
            for target in targets:
                try:
                    if os.getpgid(target) == pgid:
                        members.add(target)
                except OSError:
                    continue
            if owned or members:
                try:
                    os.killpg(pgid, sig)
                except ProcessLookupError, PermissionError:
                    members.clear()  # try individual signals if the group signal failed
        for target in set(targets) - members:
            try:
                os.kill(target, sig)
            except ProcessLookupError, PermissionError:
                pass
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            if not _run_pids(run_id, pgid, marker, exclude_marker) and (proc is None or proc.poll() is not None):
                return True
            time.sleep(0.05)
    reaped = proc is None or proc.poll() is not None
    return reaped and not _run_pids(run_id, pgid, marker, exclude_marker)


def _run_pids(run_id: str, pgid: int | None, marker: str = RUN_MARKER, exclude_marker: str | None = None) -> list[int]:
    """Live (non-zombie) processes of this user in the group or carrying the marker. Linux /proc only."""
    wanted = f"{marker}={run_id}".encode()
    excluded = f"{exclude_marker}=".encode() if exclude_marker else None
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            if entry.stat().st_uid != os.getuid():
                continue
            stat = (entry / "stat").read_bytes().rsplit(b")", 1)[1].split()
            if stat[0] == b"Z":
                continue
            env = (entry / "environ").read_bytes().split(b"\0")
            if excluded is not None and any(var.startswith(excluded) for var in env):
                continue
            if (pgid is not None and int(stat[2]) == pgid) or wanted in env:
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
            if (entry / "stat").read_bytes().rsplit(b")", 1)[1].split()[0] == b"Z":
                continue
            for var in (entry / "environ").read_bytes().split(b"\0"):
                if var.startswith(prefix):
                    found.add(var[len(prefix) :].decode(errors="replace"))
        except OSError, IndexError:
            continue
    return found


_TERMINAL = (WorkerStatus.FAILED, WorkerStatus.LIMIT_REACHED, WorkerStatus.STOPPED)


class _ProtocolError(Exception):
    pass


def _string(value: Any) -> str:
    if not isinstance(value, str) or not value or "\0" in value or re.search(r"[\ud800-\udfff]", value):
        raise _ProtocolError("invalid_string")
    return value


def _optional_count(value: Any) -> int | None:
    if value is not None and (type(value) is not int or value < 0):
        raise _ProtocolError("invalid_count")
    return value


def _mapping(value: Any) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise _ProtocolError("invalid_object")
    return value


def _safe_actor_id(value: Any) -> str:
    ident = _string(value)
    if re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", ident) and not redact(ident)[1] and not ident.startswith("sha256:"):
        return f"child:{ident}"
    digest = hashlib.sha256(ident.encode("utf-8", "surrogatepass")).hexdigest()
    return f"child:sha256:{digest[:12]}"


def _safe_reason(reason: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", reason) and not redact(reason)[1]:
        return reason
    return "redacted"


def _fail(run: _Run, reason: str) -> list[Event]:
    if run.status == WorkerStatus.LIMIT_REACHED:
        return []
    run.status, run.reason = WorkerStatus.FAILED, _safe_reason(reason)
    return [Event(EventType.WORKER_FAILED, data={"reason": run.reason})]


def _actor_usage(run: _Run, actor: str, activate: bool = True) -> ActorUsage:
    if actor not in run.usage:
        if len(run.usage) >= MAX_ACTORS:
            raise _ProtocolError("too_many_actors")
        run.usage[actor] = ActorUsage(depth=1)
    if activate and actor != "parent":  # a child that still reports is alive, even after an earlier end event
        run.active_children.add(actor)
        run.peak_children = max(run.peak_children, len(run.active_children))
    return run.usage[actor]


def _new_message(run: _Run, actor: str, value: Any) -> bool:
    message_id = _string(value)
    if len(message_id) > 256:
        raise _ProtocolError("invalid_message_id")
    seen = run.seen_message_ids.setdefault(actor, set())
    if message_id in seen:
        return False
    if len(seen) >= MAX_MESSAGE_IDS:
        raise _ProtocolError("too_many_messages")
    seen.add(message_id)
    return True


def _cost(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _ProtocolError("invalid_cost")
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0:
        raise _ProtocolError("invalid_cost")
    return amount


def _add_usage(u: ActorUsage, usage: Mapping[str, Any], keys: Mapping[str, str]) -> None:
    """Add one model call. A metric that this call does not report is incomplete from here on."""
    counts = {attr: value for attr, key in keys.items() if (value := usage.get(key)) is not None}
    if any(type(value) is not int or not 0 <= value <= 10**12 for value in counts.values()):
        raise _ProtocolError("invalid_usage")
    for attr, value in counts.items():
        setattr(u, attr, (getattr(u, attr) or 0) + value)
    u.incomplete |= keys.keys() - counts.keys()


def _startup_string(msg: Mapping[str, Any], key: str) -> str:
    value = msg.get(key)
    if not isinstance(value, str) or not value:
        raise HandshakeError(f"protocol_error:invalid_{key}")
    return value


def _startup_path(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise HandshakeError("invalid_path")
    try:
        return str(Path(value).resolve())
    except (OSError, ValueError) as exc:
        raise HandshakeError("invalid_path") from exc


class ClaudeCodeWorkerAdapter(ProcessWorkerAdapter):
    """Official Claude Code CLI in its stream-json mode: the process protocol the Claude Agent SDK itself uses.

    Reasoning is set by `--effort`; the CLI does not echo it back, so the handshake cannot observe it.
    Session isolation: a fresh `--session-id` per run in a worktree no other run uses.
    """

    harness_id = "claude-code-agent-sdk"
    checked = ("version", "model", "cwd")
    # As Claude Code documents them. Its third source, a key that /login stored, is not one this controller configures.
    _API_KEY_SOURCES: ClassVar[frozenset[str]] = frozenset({"ANTHROPIC_API_KEY", "apiKeyHelper"})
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
        if _startup_string(msg, "type") != "system" or _startup_string(msg, "subtype") != "init":
            return None
        return {
            "version": _startup_string(msg, "claude_code_version"),
            "model": _startup_string(msg, "model"),
            "cwd": _startup_path(msg.get("cwd")),
            "session_id": _startup_string(msg, "session_id"),
        }

    def check_credential(self, spec: RunSpec, init: Mapping[str, Any]) -> list[str]:
        # "none" means no API key, so the operator's claude.ai login. Never mix the two, and never guess from a value
        # that is neither.
        source = init.get("apiKeySource")
        if spec.credential_class == CredentialClass.API:
            return [] if isinstance(source, str) and source in self._API_KEY_SOURCES else ["credential_source"]
        return [] if source == "none" else ["credential_source"]

    def _normalize(self, msg: Mapping[str, Any], run: _Run) -> list[Event]:
        kind, sub = msg.get("type"), msg.get("subtype")
        if sub is not None:
            _string(sub)
        if kind == "system":
            if sub == "init":
                return [Event(EventType.RUN_STARTED, data={"session": _string(msg.get("session_id"))})]
            if sub == "compact_boundary":
                run.usage["parent"].compactions += 1
                return [Event(EventType.COMPACTION_FINISHED)]
            if sub == "api_retry":
                run.usage["parent"].retries += 1
                return [Event(EventType.RETRY_STARTED, data={"attempt": _optional_count(msg.get("attempt"))})]
            return []
        if kind == "assistant":
            return self._assistant(msg, run)
        if kind == "user":
            events = []
            for block in _blocks(msg):
                if block.get("type") == "tool_result":
                    child = _safe_actor_id(block.get("tool_use_id"))
                    actor = _actor(msg)
                    error = block.get("is_error", False)
                    if not isinstance(error, bool):
                        raise _ProtocolError("invalid_tool_result")
                    events.append(Event(EventType.TOOL_FINISHED, actor, {"error": error}))
                    if child in run.usage:
                        run.active_children.discard(child)
                        events.append(Event(EventType.CHILD_FINISHED, child))
            return events
        if kind == "rate_limit_event":
            info = _mapping(msg.get("rate_limit_info"))
            _string(info.get("status"))
            if "rateLimitType" in info:
                _string(info["rateLimitType"])
            if info.get("status") == "rejected":
                return self._limit(run, f"rate_limit:{info.get('rateLimitType')}", info.get("resetsAt"))
            return [Event(EventType.USAGE_SNAPSHOT, data={"rate_limit": info.get("status")})]
        if kind == "result":
            parent = run.usage["parent"]
            if "total_cost_usd" in msg:
                parent.cost_usd = _cost(msg["total_cost_usd"])  # the whole session, children included
            if run.status in _TERMINAL:
                return []
            if sub == "error_max_budget_usd":
                return self._limit(run, "limit:error_max_budget_usd", None)
            terminal = msg.get("terminal_reason")
            if terminal is not None:
                _string(terminal)
            if _optional_count(msg.get("api_error_status")) == 429 or "limit" in (terminal or ""):
                return self._limit(run, f"limit:{terminal or 429}", None)
            if not isinstance(msg.get("is_error", False), bool):
                raise _ProtocolError("invalid_result")
            if msg.get("is_error") or sub != "success":
                return _fail(run, _string(sub))
            if _actor(msg) != "parent":
                return []
            run.status = WorkerStatus.FINISHED
            return [
                Event(EventType.RUN_FINISHED, data={"turns": _optional_count(msg.get("num_turns"))}),
                Event(EventType.WORKER_IDLE),
            ]
        return []

    def _assistant(self, msg: Mapping[str, Any], run: _Run) -> list[Event]:
        actor = _actor(msg)
        events = []
        if actor not in run.usage:
            events.append(Event(EventType.CHILD_CREATED, actor, {"depth": 1}))
        u = _actor_usage(run, actor)
        inner = _mapping(msg.get("message"))
        usage = _mapping(inner.get("usage", {}))
        if _new_message(run, actor, inner.get("id")):  # one event per content block
            _add_usage(u, usage, self._USAGE)
            u.model_calls += 1
            events.append(Event(EventType.MODEL_MESSAGE, actor))
        for block in _blocks(msg):
            if block.get("type") == "tool_use":
                u.tool_calls += 1
                events.append(Event(EventType.TOOL_STARTED, actor, {"tool": _string(block.get("name"))}))
        return events


def _actor(msg: Mapping[str, Any]) -> str:
    parent = msg.get("parent_tool_use_id")
    return "parent" if parent is None else _safe_actor_id(parent)


def _blocks(msg: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    content = _mapping(msg.get("message")).get("content", [])
    if content is None or isinstance(content, str):
        return []
    if not isinstance(content, list):
        raise _ProtocolError("invalid_content")
    for block in content:
        _string(_mapping(block).get("type"))
    return content


class PrimeWorkerAdapter(ProcessWorkerAdapter):
    """Prime Agent in `--mode rpc`. Event names are assumed (not published by Prime); the handshake fails closed.

    Prime reports its version, model, thinking level, working directory, session directory and live children
    at startup. The children list must be present and empty.
    """

    harness_id = "prime-agent"
    checked = ("version", "model", "reasoning", "cwd", "session_dir", "children")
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
        if _startup_string(msg, "type") != "ready":
            return None
        if not isinstance(msg.get("children"), list):
            raise HandshakeError("invalid_children")
        if msg.get("thinking") is not None:
            _startup_string(msg, "thinking")
        return {
            "version": _startup_string(msg, "version"),
            "model": _startup_string(msg, "model"),
            "reasoning": {"effort": msg.get("thinking")} if msg.get("thinking") not in (None, "off") else {},
            "cwd": _startup_path(msg.get("cwd")),
            "session_dir": _startup_path(msg.get("session_dir")),
            "session_id": _startup_string(msg, "session_id"),
            "children": msg.get("children"),
        }

    def check_credential(self, spec: RunSpec, init: Mapping[str, Any]) -> list[str]:
        # The field names are assumed, like the event names: any of them that is present must say "API".
        evidence = [init[k] for k in ("credential_class", "credential_source", "apiKeySource") if k in init]
        api = spec.credential_class == CredentialClass.API
        return [] if api and all(value in ("API", "api") for value in evidence) else ["credential_source"]

    def _normalize(self, msg: Mapping[str, Any], run: _Run) -> list[Event]:
        kind = msg.get("type")
        actor = _safe_actor_id(msg["child"]) if msg.get("child") is not None else "parent"
        if kind == "child_end" and actor == "parent":
            actor = _safe_actor_id(msg.get("id"))  # child_start names the child by `id`
        u = _actor_usage(run, actor, activate=kind != "child_end")  # a repeated end revives nobody (M7)
        if kind == "ready":
            return [Event(EventType.RUN_STARTED, data={"session": _string(msg.get("session_id"))})]
        if kind == "child_end":
            run.active_children.discard(actor)
        if kind in self._SIMPLE:
            return [Event(self._SIMPLE[kind], actor)]
        if kind == "message_end":
            usage = _mapping(msg.get("usage", {}))
            if "message_id" in msg and not _new_message(run, actor, msg["message_id"]):
                return []
            cost = _cost(usage["cost"]) if "cost" in usage else None
            _add_usage(u, usage, self._USAGE)
            u.model_calls += 1
            if cost is None:
                u.incomplete.add("cost_usd")
            else:
                u.cost_usd = (u.cost_usd or Decimal(0)) + cost
            return [Event(EventType.MODEL_MESSAGE, actor)]
        if kind == "tool_execution_start":
            u.tool_calls += 1
            return [Event(EventType.TOOL_STARTED, actor, {"tool": _string(msg.get("tool"))})]
        if kind == "auto_compaction_end":
            u.compactions += 1
            return [Event(EventType.COMPACTION_FINISHED, actor)]
        if kind == "auto_retry_start":
            u.retries += 1
            return [Event(EventType.RETRY_STARTED, actor)]
        if kind == "child_start":
            depth = msg.get("depth")
            if type(depth) is not int or not 1 <= depth <= 100:
                raise _ProtocolError("invalid_depth")
            child = _safe_actor_id(msg.get("id"))
            if child in run.usage:
                raise _ProtocolError("duplicate_child")
            _actor_usage(run, child).depth = depth
            return [Event(EventType.CHILD_CREATED, child, {"depth": depth})]
        if kind == "limit":
            reason = _string(msg.get("reason", "unknown"))
            return self._limit(run, f"limit:{reason}", msg.get("resets_at"))
        if kind == "error":
            return _fail(run, _string(msg.get("reason", "error")))
        if kind == "agent_end" and actor == "parent" and run.status not in _TERMINAL:
            run.status = WorkerStatus.FINISHED
            return [Event(EventType.RUN_FINISHED), Event(EventType.WORKER_IDLE)]
        return []


ADAPTERS: dict[str, type[ProcessWorkerAdapter]] = {
    a.harness_id: a for a in (ClaudeCodeWorkerAdapter, PrimeWorkerAdapter)
}
