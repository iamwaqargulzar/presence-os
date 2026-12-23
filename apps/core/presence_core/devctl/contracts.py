"""DevelopmentRun lifecycle and worker-harness contract types (R0-011). Pure Python: no Django, no I/O.

Contract: contracts/schemas/development-run.schema.json. Normalised events: docs/ai/prime-worker-adapter.md.
"""

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any


class State(StrEnum):
    PLANNED = "PLANNED"
    READY = "READY"
    LEASED = "LEASED"
    WORKSPACE_READY = "WORKSPACE_READY"
    WORKER_RUNNING = "WORKER_RUNNING"
    VERIFYING = "VERIFYING"
    REVIEWING = "REVIEWING"
    INTEGRATING = "INTEGRATING"
    MERGE_CANDIDATE = "MERGE_CANDIDATE"
    STAGING_READY = "STAGING_READY"
    BLOCKED = "BLOCKED"
    WORKER_FAILED = "WORKER_FAILED"
    GATE_FAILED = "GATE_FAILED"
    REVIEW_FAILED = "REVIEW_FAILED"
    CONFLICT = "CONFLICT"
    TIMED_OUT = "TIMED_OUT"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    CANCELLED = "CANCELLED"
    ORPHANED = "ORPHANED"


S = State
_STOP = {S.CANCELLED}
TRANSITIONS: Mapping[State, frozenset[State]] = {
    S.PLANNED: frozenset({S.READY, S.BLOCKED, *_STOP}),
    S.READY: frozenset({S.LEASED, S.BLOCKED, *_STOP}),
    S.LEASED: frozenset({S.WORKSPACE_READY, S.BLOCKED, S.ORPHANED, *_STOP}),
    S.WORKSPACE_READY: frozenset({S.WORKER_RUNNING, S.WORKER_FAILED, S.BLOCKED, S.ORPHANED, *_STOP}),
    S.WORKER_RUNNING: frozenset({S.VERIFYING, S.WORKER_FAILED, S.TIMED_OUT, S.BUDGET_EXHAUSTED, S.ORPHANED, *_STOP}),
    S.VERIFYING: frozenset({S.REVIEWING, S.GATE_FAILED, S.TIMED_OUT, *_STOP}),
    S.REVIEWING: frozenset({S.INTEGRATING, S.REVIEW_FAILED, *_STOP}),
    S.INTEGRATING: frozenset({S.MERGE_CANDIDATE, S.CONFLICT, *_STOP}),
    S.MERGE_CANDIDATE: frozenset({S.STAGING_READY, *_STOP}),
    S.BLOCKED: frozenset({S.READY, *_STOP}),
    S.BUDGET_EXHAUSTED: frozenset({S.READY, *_STOP}),  # resume later, or reroute to an API profile (E-065)
    S.ORPHANED: frozenset({S.READY, *_STOP}),  # requeued; the same worker session is resumed, never duplicated
    # Terminal. A retry is a new run with a new ID.
    S.STAGING_READY: frozenset(),
    S.WORKER_FAILED: frozenset(),
    S.GATE_FAILED: frozenset(),
    S.REVIEW_FAILED: frozenset(),
    S.CONFLICT: frozenset(),
    S.TIMED_OUT: frozenset(),
    S.CANCELLED: frozenset(),
}
# States in which a worker process may exist; cancel and timeout must stop it.
WORKER_STATES = frozenset({S.WORKSPACE_READY, S.WORKER_RUNNING, S.ORPHANED})
# States that hold the task's lease.
LEASED_STATES = frozenset({S.LEASED, S.WORKSPACE_READY, S.WORKER_RUNNING, S.VERIFYING, S.REVIEWING, S.INTEGRATING})
DONE_STATES = frozenset({S.MERGE_CANDIDATE, S.STAGING_READY})  # a dependency counts as satisfied


class InvalidTransition(Exception):
    pass


class Refused(Exception):
    """A request the controller will not accept; `reason` is a stable code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def check_transition(current: str, new: str) -> None:
    if State(new) not in TRANSITIONS[State(current)]:
        raise InvalidTransition(f"{current} -> {new}")


class ControllerMode(StrEnum):
    DETERMINISTIC = "DETERMINISTIC"  # default: zero controller LLM calls
    REASONING_ESCALATION = "REASONING_ESCALATION"  # off unless the run has a controller budget


class EventType(StrEnum):
    """The Presence development event set. Business logic reads only these, never raw harness events."""

    RUN_STARTED = "RUN_STARTED"
    TURN_STARTED = "TURN_STARTED"
    TURN_FINISHED = "TURN_FINISHED"
    MODEL_MESSAGE = "MODEL_MESSAGE"
    TOOL_STARTED = "TOOL_STARTED"
    TOOL_FINISHED = "TOOL_FINISHED"
    COMPACTION_STARTED = "COMPACTION_STARTED"
    COMPACTION_FINISHED = "COMPACTION_FINISHED"
    RETRY_STARTED = "RETRY_STARTED"
    RETRY_FINISHED = "RETRY_FINISHED"
    CHILD_CREATED = "CHILD_CREATED"
    CHILD_FINISHED = "CHILD_FINISHED"
    USAGE_SNAPSHOT = "USAGE_SNAPSHOT"
    LIMIT_REACHED = "LIMIT_REACHED"  # provider rate or usage limit (subscription window or paid credit), E-065/E-066
    WORKER_IDLE = "WORKER_IDLE"
    WORKER_FAILED = "WORKER_FAILED"
    RUN_FINISHED = "RUN_FINISHED"


@dataclass(frozen=True)
class Event:
    type: EventType
    actor: str = "parent"  # "parent" or "child:<id>"
    data: Mapping[str, Any] = field(default_factory=dict)  # small and redacted before storage; no message text


class WorkerStatus(StrEnum):
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    FINISHED = "FINISHED"  # the worker says it is done; the controller still verifies
    FAILED = "FAILED"
    LIMIT_REACHED = "LIMIT_REACHED"
    STOPPED = "STOPPED"


MAX_WALL_SECONDS = 365 * 24 * 3600
MAX_COUNT = 10**8  # far above any real run, and small enough for every later calculation


@dataclass(frozen=True, kw_only=True)
class Limits:
    """Per-run limits (ADR-0033 section 3). Reaching one, not passing it, ends the run TIMED_OUT or BUDGET_EXHAUSTED.

    Values come from profile files and stored rows, so they are checked here: a NaN or a boolean would never be reached.
    """

    wall_seconds: float = 2 * 3600
    model_calls: int = 500
    tokens: int = 20_000_000
    tool_calls: int = 2000
    children: int = 2
    child_depth: int = 1
    retries: int = 20
    usd: str = "5"  # a plain decimal string; a float cannot hold an amount of money exactly

    def __post_init__(self) -> None:
        for name in self.__dataclass_fields__:
            value = getattr(self, name)
            if name == "usd":
                ok = (isinstance(value, Decimal) and value.is_finite() and not value.is_signed()) or (
                    isinstance(value, str) and re.fullmatch(r"[0-9]+(\.[0-9]+)?", value) is not None
                )
            elif name == "wall_seconds":
                ok = (type(value) is int and 1 <= value <= MAX_WALL_SECONDS) or (
                    type(value) is float and math.isfinite(value) and 1 <= value <= MAX_WALL_SECONDS
                )
            else:
                ok = type(value) is int and 0 <= value <= MAX_COUNT
            if not ok:
                raise ValueError(f"invalid limit: {name}")
        object.__setattr__(self, "usd", f"{Decimal(self.usd):f}")

    def to_json(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


@dataclass(frozen=True, kw_only=True)
class RunSpec:
    """What a harness adapter needs to start one run, and what its startup handshake must observe."""

    run_id: str
    task_contract: str  # the pinned spec text; the only task instruction the worker receives
    workspace: Path
    session_dir: Path  # empty and owned by this run alone
    harness_version: str  # exact pin; the handshake refuses any other
    provider_model_id: str
    reasoning: Mapping[str, Any]
    credential_class: str
    allowed_tools: Sequence[str] = ()
    env: Mapping[str, str] = field(default_factory=dict)  # never production secrets (ADR-0027)
    limits: Limits = Limits()
    harness_login: str | None = None  # the harness's own login file; its tools are denied it (R0-012)
    container_workspace: str | None = None  # inside a sandbox container the harness reports /workspace
    container_session_dir: str | None = None  # and /session rather than the host worktree paths
    launch_attempt_id: str = ""  # the one launch this spec belongs to; teardown reaches only its processes


class HandshakeError(Exception):
    """The worker is not exactly what the run pinned. The adapter has already stopped it (fail closed)."""

    def __init__(self, *mismatches: str) -> None:
        super().__init__(", ".join(mismatches))
        self.mismatches = mismatches


def handshake_mismatches(spec: RunSpec, observed: Mapping[str, Any], checked: Sequence[str]) -> list[str]:
    """Compare what the harness reported at startup with the pins. `checked` names the fields it reports."""
    expected = {
        "version": spec.harness_version,
        "model": spec.provider_model_id,
        "reasoning": dict(spec.reasoning),
        "cwd": spec.container_workspace or str(spec.workspace.resolve()),
        "session_dir": spec.container_session_dir or str(spec.session_dir.resolve()),
    }
    bad = [
        f"{name}:{observed.get(name)!r}"
        for name in checked
        if name != "children" and observed.get(name) != expected.get(name)
    ]
    children = observed.get("children")
    if ("children" in checked or "children" in observed) and not isinstance(children, list):
        bad.append("invalid_children")
    elif children:
        bad.append("stale_children")
    return bad
