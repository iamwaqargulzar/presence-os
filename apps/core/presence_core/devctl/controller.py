"""The in-repo deterministic development controller ("presence-direct", ADR-0040). It spends no LLM tokens.

Durable state is the DevelopmentRun row; `step()` moves a run one state forward, so any controller process
can pick a run up again after a restart. Only one worker per task can hold the lease (E-027). A worker saying
"done" proves nothing: the controller re-applies its diff in a clean worktree and runs the gates itself (E-039).
"""

import hashlib
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, IntegrityError, connection, transaction
from django.db.models import F
from django.utils import timezone

from presence_core.ai.gateway import EVALUABLE, CredentialClass, Grade, Measure, Usage
from presence_core.ai.models import DevelopmentController, ExecutionProfile, RunApproval
from presence_core.audit import AuditEvent, append_audit
from presence_core.devctl import git, sandbox
from presence_core.devctl.adapters import (
    ADAPTERS,
    ATTEMPT_MARKER,
    INHERITED_ENV,
    ProcessWorkerAdapter,
    check_harness_credential,
    check_launch,
    kill_run_processes,
    marked_runs,
    parse_credential_class,
)
from presence_core.devctl.contracts import (
    DONE_STATES,
    LEASED_STATES,
    TRANSITIONS,
    ControllerMode,
    EventType,
    HandshakeError,
    Limits,
    RunSpec,
    State,
    WorkerStatus,
    check_transition,
)
from presence_core.devctl.contracts import Refused as Refused  # part of this module's interface
from presence_core.devctl.models import ACTOR_CLASSES, DevelopmentEvent, DevelopmentRun, TaskLease, UsageRecord
from presence_core.devctl.taskgraph import TaskGraph, read_task_graph
from presence_core.observability import redact

logger = logging.getLogger("presence.devctl")
CONTROLLER_ID = "presence-direct"
GATE_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TZ")
APPROVAL_HOURS = 12
CHECKPOINT_SECONDS = 5  # how much wall time a crashed controller may leave unrecorded
HEARTBEAT_SECONDS = 60  # a gate may run longer than a lease lasts, so the lease is renewed while it does
# Budgets a run spends. The other limits (children, depth, retries) are counts that a run may leave at zero.
BUDGETS = frozenset({"wall_seconds", "model_calls", "tokens", "tool_calls", "usd"})
RETENTION_DAYS = 90  # redacted session artifacts (ADR-0033 section 3); the sandbox profile can set its own
# A licence notice in lines a worker added suggests copied code that brings its licence with it (E-088).
FOREIGN_LICENCE = re.compile(r"^\+.*(SPDX-License-Identifier|Copyright \(c\)|Copyright ©|Licensed under the)", re.M)
# Where a run goes when git cannot read its workspace. A running worker is not here: monitoring it needs no git.
GIT_FAILURE = {
    State.PLANNED: State.BLOCKED,
    State.READY: State.BLOCKED,
    State.LEASED: State.BLOCKED,
    State.WORKSPACE_READY: State.WORKER_FAILED,
    State.VERIFYING: State.GATE_FAILED,
    State.REVIEWING: State.REVIEW_FAILED,
    State.INTEGRATING: State.CONFLICT,
}
AFTER_WORKER = (State.VERIFYING, State.REVIEWING, State.INTEGRATING)
# A run gets here only through `_finish_worker`, after its worker was confirmed stopped.
WORKER_ENDED = (*AFTER_WORKER, State.MERGE_CANDIDATE)
GatePolicy = sandbox.GatePolicy


class StaleRun(Exception):
    """Another controller moved the run first (optimistic concurrency)."""


class LeaseLost(Exception):
    """This controller does not hold the run's live lease, so it may not start, instruct or advance its worker."""


@dataclass(frozen=True, kw_only=True)
class Config:
    repo: Path
    work_root: Path
    harness_commands: Mapping[str, Sequence[str]]
    gate_policies: Mapping[str, GatePolicy]
    worker_env: Mapping[str, str] = field(default_factory=dict)  # development credentials only (ADR-0027)
    commit_env: Mapping[str, str] = field(default_factory=dict)
    limits: Limits = field(default_factory=Limits)
    lease_seconds: float = 300
    max_concurrent_workers: int = 2  # root workers across all tasks and controllers (ADR-0033 section 2)
    # R0-012. `sandbox_profile` is '<id>@<revision>' under infra/devsandbox/profiles; None runs workers on the
    # host and is refused unless `allow_unsandboxed` (tests and the fake harness only).
    sandbox_profile: str | None = None
    allow_unsandboxed: bool = False
    sandbox_launcher: Sequence[str] = ()  # run-sandbox and its sudo prefix; empty runs the harness on the host
    harness_login: str | None = None  # the one credential file the sweep allows (the harness's own login)
    sandbox_verify: Sequence[str] = ()  # + run id; prints in-sandbox evidence as JSON, non-zero = refuse to start
    sandbox_stop: Sequence[str] = ()  # + run id; stops the run's container (a killed `docker run` leaves it running)
    sandbox_list: Sequence[str] = ()  # prints the run id of each live sandbox, one per line
    gate_run_as: Sequence[str] = ()  # prefix that runs a gate command as the gate user, in its own sandbox
    artifact_retention_days: int = RETENTION_DAYS  # from the sandbox profile (review m3)

    @classmethod
    def from_settings(cls) -> Config:
        c = settings.PRESENCE_DEVCTL
        repo = Path(c["repo"])
        profile_ref = c.get("sandbox_profile")
        profile = sandbox.load_profile(repo, profile_ref) if profile_ref else None
        return cls(
            repo=repo,
            work_root=Path(c["work_root"]),
            harness_commands=c["harness_commands"],
            # Settings name a policy file by '<id>@<revision>'; the file is protected, so a worker cannot edit it.
            gate_policies={k: sandbox.load_gate_policy(repo, ref) for k, ref in c["gate_policies"].items()},
            limits=Limits(**profile["limits"]) if profile else Limits(),
            sandbox_profile=profile_ref,
            sandbox_launcher=c.get("sandbox_launcher", ()),
            harness_login=profile["harness_login_path"] if profile else None,
            sandbox_verify=c.get("sandbox_verify", ()),
            sandbox_stop=c.get("sandbox_stop", ()),
            sandbox_list=c.get("sandbox_list", ()),
            gate_run_as=c.get("gate_run_as", ()),
            artifact_retention_days=int(profile["artifact_retention_days"]) if profile else RETENTION_DAYS,
        )


def _profile(profile_id: str) -> ExecutionProfile:
    try:
        return ExecutionProfile.objects.select_related("model", "harness").get(id=profile_id)
    except ExecutionProfile.DoesNotExist:
        raise Refused("unknown_profile") from None


def _check_profile(profile: ExecutionProfile, started_by: str) -> None:
    if profile.status not in EVALUABLE:
        raise Refused(f"profile_status:{profile.status}")
    if profile.harness_id not in ADAPTERS:
        raise Refused("no_worker_adapter")
    if profile.harness.version in ("", "unpinned"):
        raise Refused("harness_unpinned")  # ADR-0033: pinned exactly
    # An early refusal only: the label proves nothing. A subscription run launches only with a RunApproval for it.
    subscription = parse_credential_class(profile.credential_class) is CredentialClass.OPERATOR_SUBSCRIPTION
    if subscription and not started_by.startswith("operator:"):
        raise Refused("unattended_subscription")  # ADR-0030: scheduled and unattended runs use API profiles
    check_harness_credential(profile.harness_id, profile.credential_class)


def _limits(run: DevelopmentRun) -> Limits:
    try:
        return Limits(**run.limits)
    except TypeError, ValueError:
        raise Refused("invalid_limits") from None


def _open_claim(run: DevelopmentRun) -> bool:
    """A launch was claimed and nothing says how it ended. Commit 93bfa67 stored such rows without any other mark."""
    claimed = "launch_attempt_id" in run.result or "launch_claimed_at" in run.result
    ended = run.result.get("teardown_confirmed") or run.result.get("accounting_settled")
    return claimed and not ended and run.state not in WORKER_ENDED


def _outstanding(run: DevelopmentRun) -> bool:
    """A launch was claimed and nobody has confirmed its end: its worker may be alive. `_claim_launch` counts these."""
    return (
        run.state == State.WORKER_RUNNING
        or run.process_group_id is not None
        or bool(run.result.get("teardown_pending"))
        or _open_claim(run)
    )


def _limit_state(limit: str) -> State:
    return State.TIMED_OUT if limit == "wall_seconds" else State.BUDGET_EXHAUSTED


def _pins(profile: ExecutionProfile) -> dict[str, Any]:
    return {
        "harness": profile.harness_id,
        "harness_version": profile.harness.version,
        "model": profile.model_id,
        "provider_model_id": profile.model.provider_model_id,
        "reasoning": profile.reasoning,
        "credential_class": profile.credential_class,
        "credential_ref": profile.credential_ref,  # a name, never the secret
    }


def submit(
    config: Config,
    *,
    task_id: str,
    execution_profile_id: str,
    gate_policy_id: str,
    started_by: str,
    allowed_paths: Sequence[str],
    base_ref: str = "main",
    allowed_tools: Sequence[str] = (),
    limits: Limits | None = None,
) -> DevelopmentRun:
    """Pin a task contract at the current base commit and queue it as PLANNED."""
    if not allowed_paths:
        raise Refused("no_allowed_paths")  # the deterministic review checks every changed file against these
    graph = read_task_graph(config.repo, base_ref)
    if task_id not in graph.tasks:
        raise Refused("unknown_task")
    if gate_policy_id not in config.gate_policies:
        raise Refused("unknown_gate_policy")
    if config.sandbox_profile is None and not config.allow_unsandboxed:
        raise Refused("no_sandbox_profile")  # R0-012: a run starts in a verified sandbox or not at all
    profile = _profile(execution_profile_id)
    _check_profile(profile, started_by)
    start = git.rev_parse(config.repo, base_ref)
    spec_path = graph.tasks[task_id].path
    controller = DevelopmentController.objects.filter(id=CONTROLLER_ID).first()
    with transaction.atomic():
        run = DevelopmentRun.objects.create(
            task_id=task_id,
            spec_path=spec_path,
            spec_sha256=git.sha256_at(config.repo, start, spec_path) or "",
            authority_revision=git.authority_revision(config.repo, start),
            base_ref=base_ref,
            start_commit=start,
            controller_id=CONTROLLER_ID,
            controller_version=controller.version if controller else "unregistered",
            mode=ControllerMode.DETERMINISTIC,
            execution_profile_id=profile.id,
            profile_revision=profile.revision,
            gate_policy_id=gate_policy_id,
            gate_policy_revision=config.gate_policies[gate_policy_id].revision,
            sandbox_profile_id=config.sandbox_profile or sandbox.UNSANDBOXED,
            pins=_pins(profile),
            allowed_paths=list(allowed_paths),
            allowed_tools=list(allowed_tools),
            limits=(limits or config.limits).to_json(),
            started_by=started_by,
        )
        _audit(run, "devctl.run_submitted", "success", started_by, {})
    return run


def approve(run_id: uuid.UUID, operator: str, using: str) -> RunApproval:
    """Record the operator's approval of this run on its current execution profile (E-061).

    `using` must be a database role that can insert approvals; the runtime role cannot (migration 0004). Only
    `devctl approve`, run by the owner at a terminal with the owner's role, calls this.
    """
    if not operator.startswith("operator:"):
        raise Refused("not_operator")
    run = DevelopmentRun.objects.using(using).get(id=run_id)
    if run.state not in (State.PLANNED, State.READY, State.BUDGET_EXHAUSTED, State.BLOCKED, State.ORPHANED):
        raise Refused(f"state:{run.state}")
    with transaction.atomic(using=using):
        approval = RunApproval.objects.using(using).create(
            task_id=run.task_id,
            run_id=run.id,
            execution_profile_id=run.execution_profile_id,
            approved_by=operator,
            expires_at=timezone.now() + timedelta(hours=APPROVAL_HOURS),
        )
        _audit(run, "devctl.run_approved", "success", operator, {"approval_id": str(approval.id)}, using=using)
    return approval


def live_approval(run: DevelopmentRun) -> RunApproval | None:
    """The unexpired approval for this run on its current profile. The record is the authority, not started_by."""
    return (
        RunApproval.objects.filter(
            run_id=run.id,
            task_id=run.task_id,
            execution_profile_id=run.execution_profile_id,
            expires_at__gt=timezone.now(),
        )
        .order_by("-expires_at")
        .first()
    )


def _sanitize_json_str(value: str) -> str:
    """Replace characters PostgreSQL jsonb cannot encode (NUL and lone surrogates)."""
    return "".join("�" if ch == "\x00" or 0xD800 <= ord(ch) <= 0xDFFF else ch for ch in value)


def _has_invalid_json_path(paths: Sequence[str]) -> bool:
    return any(any(ch == "\x00" or 0xD800 <= ord(ch) <= 0xDFFF for ch in path) for path in paths)


def request_cancel(run_id: uuid.UUID, actor: str) -> DevelopmentRun:
    with transaction.atomic():
        run = DevelopmentRun.objects.select_for_update().get(id=run_id)
        if not TRANSITIONS[State(run.state)]:
            raise Refused(f"state:{run.state}")
        run.cancel_requested = True
        run.version += 1
        run.save(update_fields=["cancel_requested", "version", "updated_at"])
        _audit(run, "devctl.cancel_requested", "success", actor, {})
    return run


def requeue(run_id: uuid.UUID, actor: str, execution_profile_id: str | None = None) -> DevelopmentRun:
    """Resume a BUDGET_EXHAUSTED, BLOCKED or ORPHANED run, optionally rerouted to another profile (E-065).

    The same profile resumes the same harness session. A new profile starts a fresh session in the same
    workspace, because one harness cannot resume another's session.
    """
    with transaction.atomic():
        run = DevelopmentRun.objects.select_for_update().get(id=run_id)
        if run.state not in (State.BUDGET_EXHAUSTED, State.BLOCKED, State.ORPHANED):
            raise Refused(f"state:{run.state}")
        fields = ["state", "state_reason", "version", "updated_at"]
        profile_id = execution_profile_id or run.execution_profile_id
        profile = _profile(profile_id)
        _check_profile(profile, run.started_by)
        if profile_id != run.execution_profile_id:
            run.execution_profile_id, run.profile_revision, run.pins = profile.id, profile.revision, _pins(profile)
            run.worker_session_id, run.approval_id = "", None  # an approval names one profile (E-061)
            fields += ["execution_profile_id", "profile_revision", "pins", "worker_session_id", "approval_id"]
        else:
            if profile.revision != run.profile_revision:
                old_cc = run.pins.get("credential_class")
                new_pins = _pins(profile)
                if CredentialClass.OPERATOR_SUBSCRIPTION in (old_cc, new_pins.get("credential_class")):
                    raise Refused("subscription_profile_revision_changed")
                changed_identity = any(
                    run.pins.get(key) != new_pins.get(key) for key in ("harness", "credential_class", "credential_ref")
                )
                run.profile_revision, run.pins, run.approval_id = profile.revision, new_pins, None
                fields += ["profile_revision", "pins", "approval_id"]
                if changed_identity:
                    run.worker_session_id = ""
                    fields.append("worker_session_id")
        old = run.state
        run.state, run.state_reason = State.READY, "requeued"
        run.version += 1
        run.save(update_fields=fields)
        _audit(run, "devctl.transition", "success", actor, {"from": old, "to": State.READY, "reason": "requeued"})
    return run


def _audit(
    run: DevelopmentRun,
    action: str,
    result: str,
    actor: str,
    detail: Mapping[str, Any],
    *,
    using: str = DEFAULT_DB_ALIAS,
) -> None:
    append_audit(
        AuditEvent(
            action=action,
            result=result,  # type: ignore[arg-type]
            actor=actor,
            task_id=run.task_id,
            development_run_id=str(run.id),
            execution_profile_id=run.execution_profile_id,
            harness=run.pins.get("harness"),
            model=run.pins.get("model"),
            detail={"spec_sha256": run.spec_sha256, "start_commit": run.start_commit, **detail},
        ),
        using=using,
    )


def run_report(run: DevelopmentRun) -> dict[str, Any]:
    events = DevelopmentEvent.objects.filter(run=run).order_by("seq")
    return {
        "id": str(run.id),
        "task_id": run.task_id,
        "state": run.state,
        "state_reason": run.state_reason,
        "spec_path": run.spec_path,
        "spec_sha256": run.spec_sha256,
        "start_commit": run.start_commit,
        "controller": {"id": run.controller_id, "version": run.controller_version, "mode": run.mode},
        "authority_revision": run.authority_revision,
        "execution_profile_id": run.execution_profile_id,
        "profile_revision": run.profile_revision,
        "sandbox_profile_id": run.sandbox_profile_id,
        "gate_policy": {"id": run.gate_policy_id, "revision": run.gate_policy_revision},
        "pins": run.pins,
        "allowed_paths": run.allowed_paths,
        "allowed_tools": run.allowed_tools,
        "network": run.network,
        "limits": run.limits,
        "started_by": run.started_by,
        "approval_id": str(run.approval_id) if run.approval_id else None,
        "worker_session_id": run.worker_session_id,
        "process_group_id": run.process_group_id,
        "artifact_ref": run.artifact_ref,
        "result": run.result,
        "provenance_ref": run.result.get("provenance", {}).get("path"),
        "usage": aggregate_usage(run),
        "events": [{"seq": e.seq, "type": e.type, "actor": e.actor, "data": e.data} for e in events],
    }


def aggregate_usage(run: DevelopmentRun) -> dict[str, list[dict[str, Any]]]:
    """Usage records grouped by actor class, never summed across classes. Values keep their grades."""
    out: dict[str, list[dict[str, Any]]] = {c: [] for c in ACTOR_CLASSES}
    for r in UsageRecord.objects.filter(run=run).order_by("recorded_at"):
        out[r.actor_class].append(
            {"usage_id": str(r.id), "actor": r.actor_ref, "usage": r.usage, "measures": r.measures}
        )
    return out


def controller_llm_alert(run: DevelopmentRun, model_calls: int) -> bool:
    """E-041: a DETERMINISTIC run must record zero controller LLM calls. True (and alerted) if it did not."""
    if run.mode != ControllerMode.DETERMINISTIC or model_calls == 0:
        return False
    logger.error("controller_llm_calls", extra={"fields": {"run": str(run.id), "model_calls": model_calls}})
    with transaction.atomic():
        _audit(run, "devctl.controller_llm_alert", "failure", "service:devctl", {"model_calls": model_calls})
    return True


def _run_interruptible(
    argv: Sequence[str],
    *,
    timeout: float,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    on_timeout: Callable[[], object] | None = None,
    heartbeat: Callable[[], object] | None = None,
) -> tuple[int, bytes, bytes]:
    """Run a child with a timeout even when it is root-owned (`sudo`) and `proc.kill()` raises PermissionError.

    `heartbeat` is called while the child runs. LeaseLost from it ends the child without `on_timeout`.
    """
    proc = subprocess.Popen(  # noqa: S603 (caller supplies fixed argv, no shell)
        list(argv),
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    left = timeout
    try:
        while True:
            wait = left if heartbeat is None else min(left, HEARTBEAT_SECONDS)
            try:
                stdout, stderr = proc.communicate(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                left -= wait
                if heartbeat is None or left <= 0:
                    raise
                heartbeat()
    except (subprocess.TimeoutExpired, LeaseLost) as e:
        try:
            if on_timeout is not None and not isinstance(e, LeaseLost):
                on_timeout()  # may itself find the lease gone; the child is ours and ends either way
        finally:
            try:
                proc.kill()
            except ProcessLookupError, PermissionError:
                pass
            try:
                proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        raise
    return proc.returncode, stdout, stderr


class Controller:
    """Implements presence_core.ai.interfaces.DevelopmentController. One instance per controller process."""

    def __init__(self, config: Config, holder: str | None = None) -> None:
        self.config = config
        self.holder = holder or f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self.host = socket.gethostname()
        self.workers: dict[uuid.UUID, ProcessWorkerAdapter] = {}
        self.graph: TaskGraph | None = None

    # Task graph -----------------------------------------------------------------------------------------
    def register_task_graph(self, base_ref: str = "main") -> TaskGraph:
        self.graph = read_task_graph(self.config.repo, base_ref)
        return self.graph

    def ready_tasks(self) -> list[str]:
        graph = self.graph or self.register_task_graph()
        return [t for t in graph.order() if self._deps_done(graph, t)]

    def _deps_done(self, graph: TaskGraph, task_id: str) -> bool:
        done = (
            set(DevelopmentRun.objects.filter(state__in=DONE_STATES).values_list("task_id", flat=True)) | graph.reported
        )
        return set(graph.tasks[task_id].depends_on) <= done

    # Lifecycle ------------------------------------------------------------------------------------------
    def step(self, run_id: uuid.UUID) -> str:
        """Advance the run by at most one state. Returns the state it is in afterwards."""
        run = DevelopmentRun.objects.get(id=run_id)
        state = State(run.state)
        if not TRANSITIONS[state]:
            self._cleanup(run)
            return state
        if run.cancel_requested:
            self.cancel_run(run_id)
            return DevelopmentRun.objects.get(id=run_id).state
        handler: dict[State, Callable[[DevelopmentRun], None]] = {
            State.PLANNED: self._plan,
            State.READY: self._lease,
            State.LEASED: self._workspace,
            State.WORKSPACE_READY: self.launch_worker,
            State.WORKER_RUNNING: self.monitor_worker,
            State.VERIFYING: self.execute_gate_policy,
            State.REVIEWING: self.request_review,
            State.INTEGRATING: self.integrate_candidate,
            State.MERGE_CANDIDATE: lambda r: None,  # staging promotion is the Release Controller's (R0-010)
        }
        if state in handler:
            try:
                if state in AFTER_WORKER and not self._take_over(run):
                    return state  # another controller is verifying this run
                try:
                    handler[state](run)
                except git.GitError:
                    if state not in GIT_FAILURE:
                        raise
                    if state in LEASED_STATES:
                        self._renew(run)  # LeaseLost: the workspace may be gone because another controller replaced it
                    # The error text quotes paths and file content from the workspace, so it is not repeated.
                    logger.error("git_inspection_failed", extra={"fields": {"run": str(run.id), "state": state}})
                    self._move(
                        run,
                        GIT_FAILURE[state],
                        "git_inspection_failed",
                        process_group_id=run.process_group_id,
                        result=run.result,
                    )
            except LeaseLost:
                # Another controller owns the run now, or will: stop what this one started and leave the row alone.
                logger.warning("lease_lost", extra={"fields": {"run": str(run.id)}})
                if adapter := self.workers.get(run.id):
                    self._abandon(run, adapter)
            except Refused as e:  # a stored value that must not reach a launch; the operator decides
                if State.BLOCKED not in TRANSITIONS[state]:
                    raise
                # With what the refused launch already confirmed: a teardown, or the usage of an earlier attempt.
                self._move(run, State.BLOCKED, e.reason, process_group_id=run.process_group_id, result=run.result)
        return DevelopmentRun.objects.get(id=run_id).state

    def run_until_settled(self, run_id: uuid.UUID, poll: float = 0.05, timeout: float = 600) -> str:
        """Step until the run is terminal or waiting on someone else (deps, approval, operator requeue)."""
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            run = DevelopmentRun.objects.get(id=run_id)
            if run.state in (State.BUDGET_EXHAUSTED, State.BLOCKED, State.ORPHANED) and not run.cancel_requested:
                return run.state  # waits for the operator; the workspace is kept so the session can resume
            if not TRANSITIONS[State(run.state)] or run.state == State.MERGE_CANDIDATE:
                self._cleanup(run)
                return run.state
            state = self.step(run_id)
            if state == State.ORPHANED or (run.cancel_requested and state == run.state):
                return state  # teardown needs a later retry, even when this state cannot transition to ORPHANED
            if state == last and state in (State.PLANNED, State.READY, State.WORKSPACE_READY, *AFTER_WORKER):
                return state  # waiting for a dependency, an approval, the lease, worker capacity or its controller
            last = state
            if state == State.WORKER_RUNNING:
                time.sleep(poll)
        return DevelopmentRun.objects.get(id=run_id).state

    def _move(self, run: DevelopmentRun, new: State, reason: str = "", **fields: Any) -> None:
        """Compare-and-set the state, audited in the same transaction."""
        check_transition(run.state, new)
        old = run.state
        with transaction.atomic():
            updated = DevelopmentRun.objects.filter(id=run.id, version=run.version).update(
                state=new, state_reason=reason, version=F("version") + 1, updated_at=timezone.now(), **fields
            )
            if not updated:
                raise StaleRun(str(run.id))
            run.refresh_from_db()
            _audit(run, "devctl.transition", "success", "service:devctl", {"from": old, "to": new, "reason": reason})
        if new not in LEASED_STATES:
            self._release(run)

    def _plan(self, run: DevelopmentRun) -> None:
        graph = read_task_graph(self.config.repo, run.base_ref)
        missing = sorted(set(graph.tasks[run.task_id].depends_on) - self._done(graph))
        if missing:
            DevelopmentRun.objects.filter(id=run.id).update(state_reason="waiting:" + ",".join(missing))
            return
        self._move(run, State.READY)

    def _done(self, graph: TaskGraph) -> set[str]:
        return (
            set(DevelopmentRun.objects.filter(state__in=DONE_STATES).values_list("task_id", flat=True)) | graph.reported
        )

    def _approval(self, run: DevelopmentRun) -> tuple[bool, uuid.UUID | None]:
        """(may launch, approval used). API runs need none; subscription runs need a live RunApproval."""
        if parse_credential_class(run.pins.get("credential_class")) is CredentialClass.API:
            return True, None
        approval = live_approval(run)
        return approval is not None, approval.id if approval else None

    def _spec_unchanged(self, run: DevelopmentRun) -> bool:
        current = git.rev_parse(self.config.repo, run.base_ref)
        return git.sha256_at(self.config.repo, current, run.spec_path) == run.spec_sha256

    def _lease(self, run: DevelopmentRun) -> None:
        if not self._spec_unchanged(run):
            self._move(run, State.BLOCKED, "spec_changed")  # E-030: re-submit to pin the new revision
            return
        approved, approval_id = self._approval(run)
        if not approved:
            DevelopmentRun.objects.filter(id=run.id).update(state_reason="awaiting_operator_approval")
            return
        try:
            self.acquire_lease(run)
        except IntegrityError:
            DevelopmentRun.objects.filter(id=run.id).update(state_reason="lease_held")
            return
        try:
            self._move(run, State.LEASED, approval_id=approval_id)
        except StaleRun:
            self._release(run)
            raise

    def acquire_lease(self, run: DevelopmentRun) -> TaskLease:
        """The partial unique index admits one unreleased lease per task; a second attempt raises."""
        with transaction.atomic():
            return TaskLease.objects.create(
                task_id=run.task_id,
                run=run,
                holder=self.holder,
                expires_at=timezone.now() + timedelta(seconds=self.config.lease_seconds),
            )

    def _renew(self, run: DevelopmentRun) -> None:
        """Extend this controller's own live lease. An expired one is lost: another controller may be recovering."""
        now = timezone.now()
        updated = TaskLease.objects.filter(
            run=run, holder=self.holder, released_at__isnull=True, expires_at__gt=now
        ).update(expires_at=now + timedelta(seconds=self.config.lease_seconds))
        if updated != 1:
            raise LeaseLost(str(run.id))

    def _fence(self, run: DevelopmentRun) -> None:
        """LeaseLost unless this controller holds the run's live lease and the row is still the one it read.

        Call it right before stopping, removing or running anything: a controller can be paused between any two steps.
        It renews the lease under the row lock that recovery takes, so what follows has a full lease to finish in.
        """
        with transaction.atomic():
            row = DevelopmentRun.objects.select_for_update().get(id=run.id)
            attempts = {r.result.get("launch_attempt_id") for r in (row, run)}
            if row.version != run.version or len(attempts) != 1:
                raise LeaseLost(str(run.id))
            self._renew(run)

    def _release(self, run: DevelopmentRun) -> None:
        TaskLease.objects.filter(run=run, released_at__isnull=True).update(released_at=timezone.now())

    def _paths(self, run: DevelopmentRun) -> tuple[Path, Path, Path]:
        base = self.config.work_root / str(run.id)
        return base / "workspace", base / "session", base / run.result.get("verify_dir", "verify")

    @staticmethod
    def _worktrees(base: Path) -> list[Path]:
        """A run's workspace and every verification worktree, those of controllers that died included."""
        return [base / "workspace", *base.glob("verify*")]

    def _workspace(self, run: DevelopmentRun) -> None:
        workspace = self.create_workspace(run)
        self._move(run, State.WORKSPACE_READY, workspace_path=str(workspace))

    def create_workspace(self, run: DevelopmentRun) -> Path:
        """An isolated worktree at the pinned commit. A resumed run keeps the workspace it already has."""
        workspace, _, _ = self._paths(run)
        if not workspace.exists():
            git.add_worktree(self.config.repo, workspace, run.start_commit)
        return workspace

    def _spec(self, run: DevelopmentRun) -> RunSpec:
        workspace, session, _ = self._paths(run)
        contract = git.show(self.config.repo, run.start_commit, run.spec_path) or b""
        env = dict(self.config.worker_env)
        in_container = bool(self.config.sandbox_launcher)
        return RunSpec(
            run_id=str(run.id),
            task_contract=contract.decode(),
            workspace=workspace,
            session_dir=session,
            harness_version=run.pins["harness_version"],
            provider_model_id=run.pins["provider_model_id"],
            reasoning=run.pins["reasoning"],
            credential_class=run.pins["credential_class"],
            allowed_tools=run.allowed_tools,
            env=env,
            limits=_limits(run),
            harness_login=self.config.harness_login,
            container_workspace="/workspace" if in_container else None,
            container_session_dir="/session" if in_container else None,
        )

    def _worker_change(self, run: DevelopmentRun) -> tuple[bytes | None, list[str], list[str]]:
        """(diff, changed files, protected files touched). The disk is read first, and with a planted `.git` git never
        runs in the workspace: the diff is None then."""
        workspace, _, _ = self._paths(run)
        protected = self._protected(run)
        on_disk = git.tampered_on_disk(self.config.repo, workspace, run.start_commit, protected)
        if any(Path(p).name == ".git" for p in on_disk):
            return None, [], on_disk
        diff, files = git.worker_diff(workspace, run.start_commit)
        return diff, files, sorted({*on_disk, *(f for f in files if git.matches(f, protected))})

    @staticmethod
    def _state_owner(run: DevelopmentRun) -> str:
        return f"{run.pins['harness']}:{run.pins['credential_class']}"

    def _sweep_state(self, run: DevelopmentRun, *, before_launch: bool) -> list[str]:
        """Remove what may not persist in `claude-state` and name what should never have been there (M06)."""
        state = self.config.work_root / str(run.id) / "claude-state"
        disposable, unexpected = sandbox.inspect_state(state)
        found = set(unexpected)
        for path in [*unexpected, *(disposable if before_launch else ())]:
            try:
                path.unlink()
            except OSError:
                found.add(path)  # still there: a launch must not see it
        return sorted(redact(p.relative_to(state).as_posix())[0] for p in found)

    def _isolate_state(self, run: DevelopmentRun) -> None:
        """Another harness or credential class must not inherit this directory after a reroute (M06)."""
        state = self.config.work_root / str(run.id) / "claude-state"
        if run.worker_session_id and not run.result.keys() & {"state_owner", "session_established"}:
            self._adopt_session(run, state)
        if state.is_symlink() or not state.exists() or run.result.get("state_owner") == self._state_owner(run):
            return
        try:
            shutil.rmtree(state)
        except OSError:
            raise Refused("persistent_state_not_removed") from None

    def _adopt_session(self, run: DevelopmentRun, state: Path) -> None:
        """Keep the session of a run stored before `state_owner` and `session_established` existed (M4).

        That code stored a session ID only after a completed handshake and cleared it on a reroute, so the session
        belongs to this harness and credential. Files that are not session data are set aside, not deleted.
        """
        if state.is_symlink() or (run.pins["harness"] == "claude-code-agent-sdk" and not state.is_dir()):
            raise Refused("legacy_session_state_invalid")
        aside = state.with_name("claude-state-quarantine")
        names = []
        for path in sandbox.inspect_state(state)[1]:
            target = aside / path.relative_to(state)
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                path.rename(target)
            except OSError:
                raise Refused("legacy_session_state_invalid") from None
            names.append(_sanitize_json_str(redact(path.relative_to(state).as_posix())[0]))
        run.result |= {"state_owner": self._state_owner(run), "session_established": run.worker_session_id}
        with transaction.atomic():
            _audit(run, "devctl.legacy_session_adopted", "success", "service:devctl", {"quarantined": names[:50]})

    def _recover_if_abandoned(self, run: DevelopmentRun) -> bool:
        lease = TaskLease.objects.filter(run=run, released_at__isnull=True).first()
        if lease is not None and lease.expires_at > timezone.now():
            return False
        self.recover_orphaned_run(run.id)  # its controller is gone; never start a duplicate
        return True

    def launch_worker(self, run: DevelopmentRun) -> None:
        if self._recover_if_abandoned(run):
            return
        self._renew(run)  # LeaseLost unless the run is ours; a full lease also covers the sandbox verification
        # Requeue and leasing replace state_reason. Keep sandbox-only failures in result as well.
        reason = run.state_reason or ""
        if _outstanding(run) or any(
            marker in reason for marker in ("teardown_failed", "tree_survived", "teardown_pending")
        ):
            # A local process scan cannot confirm teardown on a different host.
            local = not run.worker_host or run.worker_host == self.host
            if not (local and self._teardown(run)):
                self._move(run, State.ORPHANED, "teardown_pending", result=run.result | {"teardown_pending": True})
                return
            run.process_group_id = None
            run.result.pop("teardown_pending", None)
            run.result["teardown_confirmed"] = True
        # Before the verification sandbox, which would already mount the login that the class names.
        check_harness_credential(run.pins["harness"], run.pins.get("credential_class"))
        # Checked again here, not only at READY: an approval can expire while the run waits (E-061).
        if not self._approval(run)[0]:
            self._move(run, State.BLOCKED, "awaiting_operator_approval", process_group_id=None, result=run.result)
            return
        # Never start or resume a session in a workspace whose changes could steer the harness or the gates: the
        # harness would read them (CLAUDE.md, .claude/, .mcp.json) before the controller verifies anything.
        _, files, touched = self._worker_change(run)
        if _has_invalid_json_path(files) or _has_invalid_json_path(touched):
            self._move(run, State.WORKER_FAILED, "invalid_changed_filename", result=run.result, process_group_id=None)
            return
        touched = [_sanitize_json_str(path) for path in touched]
        if touched:
            self._move(
                run,
                State.WORKER_FAILED,
                "resume_refused:protected_path_modified",
                result=run.result | {"protected_touched": touched},
                process_group_id=None,
            )
            return
        self._isolate_state(run)
        unexpected = self._sweep_state(run, before_launch=True)
        if _has_invalid_json_path(unexpected):
            self._move(
                run, State.WORKER_FAILED, "invalid_persistent_state_path", result=run.result, process_group_id=None
            )
            return
        unexpected = [_sanitize_json_str(path) for path in unexpected]
        if unexpected:
            self._move(
                run,
                State.WORKER_FAILED,
                "resume_refused:persistent_state_tampered",
                result=run.result | {"persistent_state_unexpected": unexpected[:50]},
                process_group_id=None,
            )
            return
        self._settle_usage(run)  # what a crashed controller had checkpointed counts before the budget is read
        limits = _limits(run)
        if over := self._over_limit(run, None, limits):
            with transaction.atomic():
                # The state machine reaches a limit state only through WORKER_RUNNING. Both steps commit together, so
                # nobody sees the run there, and no process is started.
                self._move(run, State.WORKER_RUNNING, "budget_check", result=run.result)  # it reloads the row
                self._move(run, _limit_state(over), f"limit:{over}", process_group_id=None, result=run.result)
            return
        remaining = Decimal(limits.usd) - self._prior_totals(run)["usd"]
        # Resume only a session whose handshake completed; one that was merely claimed never existed.
        resume = bool(run.worker_session_id) and run.result.get("session_established") == run.worker_session_id
        session_id = run.worker_session_id if resume else str(uuid.uuid4())
        spec = replace(
            self._spec(run), limits=replace(limits, usd=f"{remaining:f}"), launch_attempt_id=str(uuid.uuid4())
        )
        check_launch(spec, run.worker_session_id or session_id)
        harness = run.pins["harness"]
        command = sandbox.build_worker_command(
            self.config.sandbox_launcher,
            self.config.harness_commands[harness],
            spec.credential_class,
            spec.launch_attempt_id,
        )
        adapter = ADAPTERS[harness](command)
        if problem := self.verify_sandbox(run, spec):
            self._move(
                run, State.BLOCKED, f"sandbox_unverified:{problem}"[:200], process_group_id=None, result=run.result
            )
            return
        if not self._claim_launch(run, spec, session_id):
            if DevelopmentRun.objects.get(id=run.id).cancel_requested:
                self.cancel_run(run.id)
            return
        try:
            if resume:
                adapter.resume(spec, session_id)
            else:
                adapter.start(spec, session_id)
            self._record_spawn(run, adapter, session_id)
        except (HandshakeError, OSError) as e:
            stopped = self._abandon(run, adapter)
            handshake = isinstance(e, HandshakeError)
            reason = f"handshake:{e}" if handshake else f"launch_failed:{type(e).__name__}"
            with transaction.atomic():
                run = self._own_attempt(run.id, spec.launch_attempt_id)
                detail = {"handshake": list(e.mismatches)} if isinstance(e, HandshakeError) else {"launch": reason}
                self._event(run, [(EventType.WORKER_FAILED, "parent", detail)])
                if stopped:
                    self._move(run, State.WORKER_FAILED, reason[:200], process_group_id=None)
                else:
                    self._move(
                        run,
                        State.ORPHANED,
                        f"{reason[:170]};tree_survived",
                        process_group_id=adapter.pgid if adapter.run is not None else None,
                        result=run.result | {"teardown_pending": True},
                    )
        except BaseException:
            self._abandon(run, adapter)
            raise

    def _claim_launch(self, run: DevelopmentRun, spec: RunSpec, session_id: str) -> bool:
        """Become the one controller that may spawn this worker, recorded before any process exists (B02).

        Everything checked earlier is checked again here under the row lock, because sandbox verification can take
        minutes. False: nothing may start now. A crash after this commit leaves a WORKER_RUNNING row that names the
        host and the attempt, so recovery finds the process by its marker even without a process group.
        """
        with transaction.atomic():
            locked = DevelopmentRun.objects.select_for_update().get(id=run.id)
            now = timezone.now()
            lease = TaskLease.objects.select_for_update().filter(
                run=run, holder=self.holder, released_at__isnull=True, expires_at__gt=now
            )
            if lease.first() is None:
                raise LeaseLost(str(run.id))
            if locked.cancel_requested:
                return False
            if locked.state != State.WORKSPACE_READY or locked.version != run.version:
                raise StaleRun(str(run.id))
            credential = parse_credential_class(locked.pins.get("credential_class"))
            profile = ExecutionProfile.objects.filter(id=locked.execution_profile_id).first()
            if profile is None or profile.status not in EVALUABLE or profile.revision != locked.profile_revision:
                raise Refused("execution_profile_unavailable_or_changed")
            if spec.credential_class != credential or (
                profile is not None and parse_credential_class(profile.credential_class) is not credential
            ):
                raise Refused("credential_class_mismatch")
            check_harness_credential(locked.pins["harness"], credential)
            if not self._approval(locked)[0]:
                self._move(run, State.BLOCKED, "awaiting_operator_approval", process_group_id=None, result=run.result)
                return False
            with connection.cursor() as cursor:  # serializes the count below across every controller
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext('devctl_worker_capacity'))")
            # A worker that nobody has confirmed stopped still takes a place (M1).
            live = [s for s in State if TRANSITIONS[s]]
            others = DevelopmentRun.objects.filter(state__in=live).exclude(id=run.id)
            running = [r for r in others if _outstanding(r)]
            # An orphan has no lease, so the lease alone does not keep a second run of its task from starting (E-027).
            if any(r.task_id == run.task_id for r in running):
                raise Refused("task_teardown_pending")
            if len(running) >= self.config.max_concurrent_workers:
                # This run's own earlier launch is confirmed stopped by now: store that, or it would keep its place.
                DevelopmentRun.objects.filter(id=run.id).update(
                    state_reason="worker_capacity_full", process_group_id=None, result=run.result
                )
                return False
            self._renew(run)
            self._move(
                run,
                State.WORKER_RUNNING,
                worker_session_id=session_id,
                worker_host=self.host,
                worker_started_at=now,  # startup and handshake count against the wall-time limit
                process_group_id=None,
                artifact_ref=str(spec.session_dir.parent / "events.jsonl"),
                result=run.result
                | {
                    "launch_attempt_id": spec.launch_attempt_id,
                    "attempt_started_at": now.isoformat(),
                    "accounting_settled": False,  # until this attempt's usage is stored, its spending is unknown (M2)
                    "teardown_confirmed": False,
                    "state_owner": self._state_owner(locked),
                },
            )
        return True

    def _own_attempt(self, run_id: uuid.UUID, attempt: str) -> DevelopmentRun:
        """The locked row, while it records `attempt` and this controller holds its live lease; else LeaseLost (B1).

        Call inside a transaction: recovery takes the same row lock, so it cannot hand the run on before the commit.
        """
        run = DevelopmentRun.objects.select_for_update().get(id=run_id)
        if run.state != State.WORKER_RUNNING or run.result.get("launch_attempt_id") != attempt:
            raise LeaseLost(str(run_id))
        self._renew(run)
        return run

    def _record_spawn(self, run: DevelopmentRun, adapter: ProcessWorkerAdapter, session_id: str) -> None:
        with transaction.atomic():
            current = self._own_attempt(run.id, adapter._require().spec.launch_attempt_id)
            current.process_group_id = adapter.pgid
            current.result["session_established"] = session_id
            current.version += 1
            current.save(update_fields=["process_group_id", "result", "version", "updated_at"])
        self.workers[run.id] = adapter
        if current.cancel_requested:  # it arrived during the handshake
            self.cancel_run(run.id)

    def _abandon(self, run: DevelopmentRun, adapter: ProcessWorkerAdapter) -> bool:
        """Stop this controller's own launch and nothing else. True when it is gone.

        Processes and containers are both matched by launch attempt, so this needs neither the lease nor the database.
        """
        self.workers.pop(run.id, None)
        if adapter.run is None:
            return True  # no process was ever started
        stopped = False
        try:
            stopped = self._stop_sandbox(run, adapter.run.spec.launch_attempt_id)
        finally:
            stopped = adapter.stop_tree() and stopped
        if not stopped:
            logger.error("abandon_incomplete", extra={"fields": {"run": str(run.id)}})
        return stopped

    def shutdown(self) -> None:
        """Stop every worker this process still drives, before it exits (M05).

        The runs stay WORKER_RUNNING; whoever picks them up after the lease ends resumes the same sessions.
        """
        for run_id, adapter in list(self.workers.items()):
            self._abandon(DevelopmentRun(id=run_id), adapter)  # needs only the ID; the database may be gone

    def verify_sandbox(self, run: DevelopmentRun, spec: RunSpec) -> str | None:
        """None if the worker may start; otherwise why not. Fails closed (R0-012).

        The controller sweeps what it hands the worker (environment, workspace, session directory); the sandbox's
        own `verify` then checks from inside (sockets, LAN, metadata, the login) and its evidence is kept for R0-010.
        """
        cred_mode = sandbox.CREDENTIAL_MODES[parse_credential_class(spec.credential_class)]
        if run.sandbox_profile_id == sandbox.UNSANDBOXED and not self.config.allow_unsandboxed:
            return "no_sandbox_profile"
        if run.sandbox_profile_id != sandbox.UNSANDBOXED and run.sandbox_profile_id != self.config.sandbox_profile:
            return "profile_changed"  # the run pinned another revision; re-submit to use this one
        env = {k: os.environ[k] for k in INHERITED_ENV if k in os.environ} | dict(spec.env)
        # `claude-state` too: the worker gets it, while the verification container has an empty one (M06).
        roots = [spec.workspace, spec.session_dir, spec.session_dir.parent / "claude-state"]
        if findings := sandbox.credential_sweep(env, roots, self.config.harness_login, sockets=()):
            self._event(run, [(EventType.WORKER_FAILED, "controller", {"credential_sweep": findings[:20]})])
            return "credentials:" + ",".join(findings[:3])
        if not self.config.sandbox_verify:
            return None if self.config.allow_unsandboxed else "no_verify_command"
        attempt = spec.launch_attempt_id
        verify_cmd = [
            *self.config.sandbox_verify,
            "--credential-class",
            cred_mode,
            *sandbox.attempt_args(attempt),
            str(run.id),
        ]
        try:
            returncode, stdout, _stderr = _run_interruptible(
                verify_cmd, timeout=300, on_timeout=lambda: self._stop_sandbox(run, attempt)
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            return f"verify:{type(e).__name__}"
        evidence = self.config.work_root / str(run.id) / "sandbox-evidence.json"
        evidence.parent.mkdir(parents=True, exist_ok=True)
        text = stdout.decode(errors="replace")
        evidence.write_text(redact(text)[0])
        if returncode != 0:
            return f"verify_exit:{returncode}"
        # Validate the full evidence JSON contract instead of trusting exit code 0 alone (review M3).
        try:
            parsed = json.loads(text)
        except ValueError:
            return "bad_evidence:json"
        checks = parsed.get("checks") if isinstance(parsed, dict) else None
        if not isinstance(parsed, dict) or parsed.get("ok") is not True or not isinstance(checks, dict) or not checks:
            return "bad_evidence:contract"
        if parsed.get("credential_class") != cred_mode:
            return "bad_evidence:credential_class"
        required_checks = {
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
        }
        if cred_mode == "subscription":
            required_checks.add("api_proxy_blocked")
        if not required_checks.issubset(checks):
            return "bad_evidence:missing_checks"
        if not all(isinstance(v, dict) and v.get("ok") is True for v in checks.values()):
            return "bad_evidence:check_failed"
        if not self.config.sandbox_launcher and not self.config.allow_unsandboxed:
            return "no_sandbox_launcher"  # a verified sandbox that the worker would not run in
        return None

    def monitor_worker(self, run: DevelopmentRun) -> None:
        adapter = self.workers.get(run.id)
        if adapter is None:
            self._recover_if_abandoned(run)
            return
        self._renew(run)
        events = list(adapter.stream_events(wait=0.05))
        self._event(run, [(e.type, e.actor, dict(e.data)) for e in events])
        self._checkpoint(run, adapter)
        limits = _limits(run)
        over = self._over_limit(run, adapter, limits)
        status = adapter.get_state()
        if over:
            self._finish_worker(run, adapter, _limit_state(over), f"limit:{over}")
        elif status == WorkerStatus.FINISHED:
            self._finish_worker(run, adapter, State.VERIFYING, "worker_finished")
        elif status == WorkerStatus.LIMIT_REACHED:
            self._finish_worker(run, adapter, State.BUDGET_EXHAUSTED, adapter._require().reason)
        elif status in (WorkerStatus.FAILED, WorkerStatus.STOPPED):
            self._finish_worker(run, adapter, State.WORKER_FAILED, adapter._require().reason or "failed")

    def _prior_totals(self, run: DevelopmentRun) -> dict[str, Any]:
        """Cumulative worker consumption from earlier attempts/resumes of this run (review B7).

        Raises when it cannot be established: a stored value is not a finite non-negative number, or an attempt
        called the model without reporting tokens or, on paid API credentials, its cost, or an attempt's controller
        died before it had stored any usage (M2).
        """

        def value(entry: Mapping[str, Any], key: str, required: bool = False) -> Decimal:
            raw = (entry.get(key) or {}).get("value")
            if raw is None and not required:
                return Decimal(0)
            amount = Decimal(str(raw))
            if not amount.is_finite() or amount < 0:
                raise ValueError(key)
            return amount

        totals: dict[str, Any] = {
            "wall_seconds": Decimal(0),
            "model_calls": 0,
            "tokens": 0,
            "retries": 0,
            "tool_calls": 0,
            "usd": Decimal(0),
        }
        for rec in UsageRecord.objects.filter(run=run, actor_class__in=("worker_parent", "worker_child")):
            u = rec.usage or {}
            m = rec.measures or {}
            if m.get("accounting_incomplete"):
                raise ValueError("accounting_incomplete")
            calls = value(u, "model_calls")
            # A subscription attempt has no marginal cost. Only Claude Code reports a child's cost as part of its
            # parent's. The record names its harness, because the run may have been rerouted since.
            harness = rec.actor_ref.partition(":")[0] or run.pins.get("harness")
            in_parent = rec.actor_class == "worker_child" and harness == "claude-code-agent-sdk"
            credential = m.get("credential_class")
            if credential is None and harness == run.pins.get("harness"):
                credential = run.pins.get("credential_class")  # records from before 93bfa67 do not name it (M4)
            priced = not in_parent and credential != CredentialClass.OPERATOR_SUBSCRIPTION
            totals["model_calls"] += calls
            totals["tokens"] += value(u, "input_tokens", calls > 0) + value(u, "output_tokens", calls > 0)
            totals["tool_calls"] += value(u, "tool_calls")
            totals["retries"] += value(m, "retries")
            totals["usd"] += value(u, "cost_usd", calls > 0 and priced)
            totals["wall_seconds"] += value(m, "wall_seconds")
        return totals

    def _wall_seconds(self, run: DevelopmentRun) -> Decimal:
        started = run.worker_started_at or timezone.now()
        return Decimal(f"{max((timezone.now() - started).total_seconds(), 0.0):.3f}")

    def _over_limit(self, run: DevelopmentRun, adapter: ProcessWorkerAdapter | None, limits: Limits) -> str | None:
        """The first limit hit over all attempts. Budgets are inclusive (>=); child caps are structural maxes (>)."""
        try:
            prior = self._prior_totals(run)
        except ValueError, ArithmeticError, AttributeError, TypeError:
            return "usage_unknown"
        actors = adapter._require().usage if adapter is not None else {}
        usage = actors.values()
        children = [u for actor, u in actors.items() if actor != "parent"]
        reached: dict[str, Any] = {
            "wall_seconds": prior["wall_seconds"] + (self._wall_seconds(run) if adapter is not None else 0),
            "model_calls": prior["model_calls"] + sum(u.model_calls for u in usage),
            "tokens": prior["tokens"] + sum((u.input_tokens or 0) + (u.output_tokens or 0) for u in usage),
            "children": adapter._require().peak_children if adapter is not None else 0,  # at once, not in total (M7)
            "child_depth": max((u.depth for u in children), default=0),
            "retries": prior["retries"] + sum(u.retries for u in usage),
            "tool_calls": prior["tool_calls"] + sum(u.tool_calls for u in usage),
            "usd": prior["usd"] + sum((u.cost_usd or Decimal(0) for u in usage), Decimal(0)),
        }
        structural = frozenset({"children", "child_depth"})
        for name, value in reached.items():
            cap = Decimal(str(getattr(limits, name)))
            if name in structural:
                if value > cap:
                    return name
            elif value >= cap and (value > 0 or name in BUDGETS):
                return name
        return None

    def _usage_snapshot(self, run: DevelopmentRun, adapter: ProcessWorkerAdapter) -> dict[str, Any]:
        """This attempt's totals so far. Totals, not increments, so storing one again replaces it."""
        measures = adapter.get_measures()
        extra = {"credential_class": run.pins.get("credential_class")}
        return {
            "attempt": adapter._require().spec.launch_attempt_id,
            "harness": run.pins["harness"],
            "wall_seconds": Measure(self._wall_seconds(run), Grade.C).to_json(),
            "actors": {
                actor: {"usage": u.to_json(), "measures": measures[actor] | extra}
                for actor, u in adapter.get_usage().items()
            },
        }

    def _checkpoint(self, run: DevelopmentRun, adapter: ProcessWorkerAdapter) -> None:
        """Keep the attempt's usage in the run row while it runs, so a controller crash cannot lose it (M05)."""
        snapshot, stored = self._usage_snapshot(run, adapter), run.result.get("usage_checkpoint")
        if stored and stored["actors"] == snapshot["actors"]:
            age = Decimal(snapshot["wall_seconds"]["value"]) - Decimal(stored["wall_seconds"]["value"])
            if age < CHECKPOINT_SECONDS:
                return
        run.result["usage_checkpoint"] = snapshot
        if not DevelopmentRun.objects.filter(
            id=run.id, state=State.WORKER_RUNNING, result__launch_attempt_id=snapshot["attempt"]
        ).update(result=run.result):
            raise LeaseLost(str(run.id))

    def _settle_usage(self, run: DevelopmentRun, snapshot: Mapping[str, Any] | None = None) -> None:
        """Turn an attempt's last totals into usage records, once: the record ID is derived from attempt and actor.

        Call it when the attempt has ended. One that left no totals behind is stored as unknown, which later budget
        checks refuse, with the wall time from its start until now (M2).
        """
        checkpoint = run.result.pop("usage_checkpoint", None)
        if (snapshot := snapshot or checkpoint) is None:
            # A worker started by the code before this mark existed left no totals either.
            claimed = "launch_attempt_id" in run.result or "launch_claimed_at" in run.result
            if run.result.get("accounting_settled", run.state != State.WORKER_RUNNING and not claimed):
                return
            attempt = run.result.get("launch_attempt_id", "unrecorded")
            if UsageRecord.objects.filter(id=uuid.uuid5(run.id, f"{attempt}:parent")).exists():
                run.result["accounting_settled"] = True  # 93bfa67 stored the usage but not this mark
                return
            run.result["accounting_incomplete"] = True
            harness, _, credential = run.result.get("state_owner", self._state_owner(run)).partition(":")
            extra = {"credential_class": credential, "accounting_incomplete": True}
            snapshot = {
                "attempt": attempt,
                "harness": harness,
                "wall_seconds": Measure(self._wall_seconds(run), Grade.C).to_json(),
                "actors": {"parent": {"usage": Usage().to_json(), "measures": extra}},
            }
        run.result["accounting_settled"] = True
        with transaction.atomic():
            UsageRecord.objects.bulk_create(
                [
                    UsageRecord(
                        id=uuid.uuid5(run.id, f"{snapshot['attempt']}:{actor}"),
                        run=run,
                        actor_class="worker_parent" if actor == "parent" else "worker_child",
                        actor_ref=f"{snapshot.get('harness') or run.pins['harness']}:{actor}",
                        usage=entry["usage"],
                        measures=entry["measures"]
                        | ({"wall_seconds": snapshot["wall_seconds"]} if actor == "parent" else {}),
                    )
                    for actor, entry in snapshot["actors"].items()
                ],
                ignore_conflicts=True,
            )

    def _finish_worker(self, run: DevelopmentRun, adapter: ProcessWorkerAdapter, new: State, reason: str) -> None:
        attempt = adapter._require().spec.launch_attempt_id
        with transaction.atomic():
            self._own_attempt(run.id, attempt)  # LeaseLost: the caller stops our own launch and leaves the run alone
        # Stop the sandbox container FIRST so sudo run-sandbox exits cleanly before reaping (review N3).
        sandbox_stopped = self._stop_sandbox(run, attempt)
        stopped = adapter.stop_tree() and sandbox_stopped
        self.workers.pop(run.id, None)
        self._event(run, list((e.type, e.actor, dict(e.data)) for e in adapter.drain_final_events()))
        status = adapter.get_state()
        over = self._over_limit(run, adapter, _limits(run))
        if new == State.VERIFYING:
            if over:
                new, reason = _limit_state(over), f"limit:{over}"
            elif status == WorkerStatus.LIMIT_REACHED:
                new, reason = State.BUDGET_EXHAUSTED, adapter._require().reason
            elif status != WorkerStatus.FINISHED:
                new, reason = State.WORKER_FAILED, adapter._require().reason or "failed"
        if not stopped:
            logger.error("stop_tree_incomplete", extra={"fields": {"run": str(run.id)}})
            reason = f"{reason[:180]};tree_survived"
            new = State.ORPHANED
            run.result["teardown_pending"] = True
        with transaction.atomic():
            self._own_attempt(run.id, attempt)  # again: stopping can take longer than the lease
            self._settle_usage(run, self._usage_snapshot(run, adapter))
            self._move(
                run, new, reason[:200], process_group_id=None if stopped else run.process_group_id, result=run.result
            )

    def _stop_sandbox(self, run: DevelopmentRun, attempt: str = "", *, unlabelled: bool = False) -> bool:
        """Stop the containers of one launch attempt, legacy unlabelled containers, or every container of the run.

        Killing the worker's `docker run` client does not stop its container. Recovery of pre-attempt claims uses
        `unlabelled=True` so a stale controller can never stop a newer attempt-labelled launch (B1).
        """
        if not self.config.sandbox_stop:
            return True
        command = [*self.config.sandbox_stop, *sandbox.attempt_args(attempt, unlabelled=unlabelled), str(run.id)]
        try:
            done = subprocess.run(  # noqa: S603 (operator-installed launcher from settings, no shell)
                command, capture_output=True, timeout=60, check=False
            )
        except OSError, subprocess.TimeoutExpired:
            return False
        return done.returncode == 0

    def _teardown(self, run: DevelopmentRun) -> bool:
        """Stop the launch that `run` records, for the controller that took the run over. True when it is gone.

        By attempt, so that not even a controller that wakes up here after losing its lease reaches a newer launch (B1).
        """
        self._fence(run)
        attempt = run.result.get("launch_attempt_id")
        # Containers got an attempt label together with `accounting_settled`. Legacy containers carry no attempt label,
        # so `--unlabelled` reaches only them and can never stop a newer successor attempt (B1).
        labelled = bool(attempt and "accounting_settled" in run.result)
        sandbox_stopped = self._stop_sandbox(run, attempt if labelled else "", unlabelled=not labelled)
        if attempt:
            return kill_run_processes(attempt, run.process_group_id, marker=ATTEMPT_MARKER) and sandbox_stopped
        return kill_run_processes(str(run.id), run.process_group_id, exclude_marker=ATTEMPT_MARKER) and sandbox_stopped

    def _protected(self, run: DevelopmentRun) -> list[str]:
        """Protected paths as listed at the pinned commit, plus the task's spec."""
        return [*git.protected_patterns(self.config.repo, run.start_commit), run.spec_path]

    def execute_gate_policy(self, run: DevelopmentRun) -> None:
        """Re-apply the worker's diff in a clean worktree and run the pinned gates there (E-039, E-030/E-031)."""
        # A directory of its own per verification: a controller that lost the run can never touch its successor's (M6).
        # The row names it once the gates pass, for the candidate commit; `_cleanup` removes it with the workspace.
        verify = self.config.work_root / str(run.id) / f"verify-{uuid.uuid4()}"
        try:
            self._verify_change(run, verify)
        except BaseException:
            with suppress(git.GitError):
                git.remove_worktree(self.config.repo, verify)
            raise

    def _verify_change(self, run: DevelopmentRun, verify: Path) -> None:
        try:
            diff, files, touched = self._worker_change(run)
            if _has_invalid_json_path(files) or _has_invalid_json_path(touched):
                self._move(run, State.GATE_FAILED, "invalid_changed_filename", result=run.result)
                return
        except UnicodeError:
            self._move(run, State.GATE_FAILED, "invalid_changed_filename", result=run.result)
            return
        files = [_sanitize_json_str(name) for name in files]
        touched = [_sanitize_json_str(name) for name in touched]
        result: dict[str, Any] = run.result | {
            "changed_files": files,
            "protected_touched": touched,
            "gates": [],
            "verify_dir": verify.name,
        }
        if touched or diff is None:
            self._move(run, State.GATE_FAILED, "protected_path_modified", result=result)
            return
        policy = self.config.gate_policies.get(run.gate_policy_id)
        if policy is None or policy.revision != run.gate_policy_revision:
            reason = "unknown_gate_policy" if policy is None else "gate_policy_revision_mismatch"
            self._move(run, State.GATE_FAILED, reason, result=result)
            return  # gates run exactly as pinned at submission, or not at all
        self._fence(run)
        git.add_worktree(self.config.repo, verify, run.start_commit)
        try:
            git.apply(verify, diff)
        except git.GitError:
            self._move(run, State.GATE_FAILED, "diff_does_not_apply", result=result)
            return
        # Gates get a fresh HOME, so nothing the worker left in a home directory (tool config, caches) reaches them.
        # With a sandbox, `gate_run_as` runs each command as the gate user in its own container (R0-012).
        gate_home = tempfile.TemporaryDirectory(prefix="gate-home-", dir=verify.parent)
        env = {k: os.environ[k] for k in GATE_ENV if k in os.environ} | {"HOME": gate_home.name}
        started = time.monotonic()

        def stop_gate() -> None:
            self._renew(run)  # LeaseLost: the run's containers are another controller's now
            self._stop_sandbox(run)

        with gate_home:
            self._fence(run)
            self._run_gates(
                policy,
                verify,
                env,
                result,
                self.config.gate_run_as,
                on_command_done=stop_gate,
                heartbeat=lambda: self._renew(run),
            )
        self._renew(run)  # only the controller that holds the run may record what its gates said
        with transaction.atomic():
            UsageRecord.objects.create(
                run=run,
                actor_class="external",
                actor_ref=f"gate:{run.gate_policy_id}@{policy.revision}",
                usage=Usage().to_json(),
                measures={"wall_seconds": Measure(Decimal(f"{time.monotonic() - started:.3f}"), Grade.C).to_json()},
            )
        last = result["gates"][-1] if result["gates"] else {"exit_code": 0}
        if last["exit_code"] is None:
            self._move(run, State.TIMED_OUT, "gate_timeout", result=result)
        elif last["exit_code"] != 0 or len(result["gates"]) != len(policy.commands):
            self._move(run, State.GATE_FAILED, "gate_failed", result=result)
        else:
            self._move(run, State.REVIEWING, result=result)

    @staticmethod
    def _run_gates(
        policy: GatePolicy,
        verify: Path,
        env: Mapping[str, str],
        result: dict[str, Any],
        run_as: Sequence[str] = (),
        on_command_done: Callable[[], object] | None = None,
        heartbeat: Callable[[], object] | None = None,
    ) -> None:
        # `env -i` carries the scrubbed environment across the run-as prefix (sudo resets it).
        prefix = [*run_as, "env", "-i", *(f"{k}={v}" for k, v in env.items())] if run_as else []
        for command in policy.commands:
            t0 = time.monotonic()
            stopped_on_timeout = False

            def _stop_once() -> None:
                nonlocal stopped_on_timeout
                if not stopped_on_timeout and on_command_done is not None:
                    stopped_on_timeout = True
                    on_command_done()

            try:
                code_int, stdout, stderr = _run_interruptible(
                    [*prefix, *command],
                    cwd=verify,
                    env=env,
                    timeout=policy.timeout_seconds,
                    on_timeout=_stop_once,
                    heartbeat=heartbeat,
                )
                code: int | None = code_int
                tail, _ = redact(stdout.decode(errors="replace")[-2000:] + stderr.decode(errors="replace")[-2000:])
                tail = tail.encode("utf-8", errors="replace").decode("utf-8").replace("\x00", "�")
            except subprocess.TimeoutExpired:
                code, tail = None, "timeout"
            finally:
                # Always stop any lingering gate sandbox container and repair permissions on verify/ (review N3/B2).
                if not stopped_on_timeout and on_command_done is not None:
                    on_command_done()
            result["gates"].append(
                {"command": list(command), "exit_code": code, "seconds": round(time.monotonic() - t0, 3), "tail": tail}
            )
            if code != 0:
                break

    def request_review(self, run: DevelopmentRun) -> None:
        """Deterministic review policy (ADR-0040). Model and human review happen on the candidate's PR."""
        files = run.result.get("changed_files", [])
        findings = []
        if not files:
            findings.append("empty_change")
        outside = [f for f in files if not git.matches(f, run.allowed_paths)]
        if outside:
            findings.append("outside_allowed_paths:" + ",".join(outside[:20]))
        workspace, _, _ = self._paths(run)
        if workspace.exists() and FOREIGN_LICENCE.search(
            git.worker_diff(workspace, run.start_commit)[0].decode(errors="replace")
        ):
            findings.append("foreign_licence_notice")  # E-088: copied code needs the owner's review, not a merge
        result = run.result | {"review": {"policy": "deterministic-v1", "findings": findings}}
        if findings:
            self._move(run, State.REVIEW_FAILED, findings[0][:200], result=result)
        else:
            self._move(run, State.INTEGRATING, result=result)

    def integrate_candidate(self, run: DevelopmentRun) -> None:
        """Commit the verified change on a candidate branch. Merging it stays a reviewed pull request."""
        _, _, verify = self._paths(run)
        branch = f"dev/{run.task_id}-{str(run.id)[:8]}"
        message = f"feat({run.task_id}): development run {run.id}\n\nSpec sha256 {run.spec_sha256}."
        self._fence(run)
        head = git.commit_candidate(verify, branch, message, env=self.config.commit_env)
        result = run.result | {"candidate": {"branch": branch, "commit": head}}
        if git.conflicts(self.config.repo, run.base_ref, head):
            self._move(run, State.CONFLICT, "conflicts_with_base", result=result)
        else:
            self._move(run, State.MERGE_CANDIDATE, result=result)

    def _take_over(self, run: DevelopmentRun) -> bool:
        """Hold the lease of a run whose worker has finished. A controller that died left it behind: the step it was in
        starts again from the workspace. False while another controller holds it, when the workspace is on another host,
        or while the dead controller's gate cannot be stopped."""
        if run.worker_host and run.worker_host != self.host:
            return False
        try:
            self._renew(run)
            return True
        except LeaseLost:
            claimed = self._claim_recovery(run.id, (State(run.state),))
            if claimed is None:
                return False
        self._fence(claimed)
        if self._stop_sandbox(run):
            return True
        TaskLease.objects.filter(run=run, holder=self.holder, released_at__isnull=True).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        return False

    def _claim_recovery(
        self,
        run_id: uuid.UUID,
        states: Sequence[State] = (State.LEASED, State.WORKSPACE_READY, State.WORKER_RUNNING),
    ) -> DevelopmentRun | None:
        """Take over an abandoned run's lease before touching its processes, so that only one controller recovers it
        and none kills a worker the winner has already started again (B02). None: there is nothing to recover."""
        with transaction.atomic():
            run = DevelopmentRun.objects.select_for_update().get(id=run_id)
            if run.state not in states:
                return None
            now = timezone.now()
            if TaskLease.objects.filter(run=run, released_at__isnull=True, expires_at__gt=now).exists():
                return None
            self._release(run)
            try:
                with transaction.atomic():
                    TaskLease.objects.create(
                        task_id=run.task_id,
                        run=run,
                        holder=self.holder,
                        expires_at=now + timedelta(seconds=self.config.lease_seconds),
                    )
            except IntegrityError:
                return None  # another run of the task is active; this one waits for it
        return run

    def recover_orphaned_run(self, run_id: uuid.UUID) -> str:
        """Stop whatever the lost controller left running, then requeue so the same session is resumed."""
        run = self._claim_recovery(run_id)
        if run is None:
            return DevelopmentRun.objects.get(id=run_id).state
        if run.worker_host and run.worker_host != self.host:
            # Out of reach; the operator decides. A claimed launch stays pending, with or without a process group, until
            # its own host confirms the teardown: a requeue replaces the reason but not this mark (B2).
            pending = {"teardown_pending": True} if _outstanding(run) else {}
            self._move(run, State.ORPHANED, f"worker_on:{run.worker_host}", result=run.result | pending)
            return State.ORPHANED
        stopped = self._teardown(run)  # LeaseLost: another controller recovers it, and may have restarted it
        if stopped:
            run.result.pop("teardown_pending", None)
            self._settle_usage(run)
        else:
            run.result["teardown_pending"] = True  # the attempt is settled once its end is confirmed
        self._move(
            run,
            State.ORPHANED,
            "controller_lost" if stopped else "controller_lost;tree_survived",
            process_group_id=None if stopped else run.process_group_id,
            result=run.result,
        )
        if stopped:
            run.refresh_from_db()
            self._move(run, State.READY, "resume_session")
        return DevelopmentRun.objects.get(id=run_id).state

    def cancel_run(self, run_id: uuid.UUID) -> None:
        """Stop the run's whole process tree, release its lease and remove its worktrees."""
        run = DevelopmentRun.objects.get(id=run_id)
        if not TRANSITIONS[State(run.state)]:
            return
        sandbox_stopped = self._stop_sandbox(run)
        adapter = self.workers.get(run.id)
        if adapter is not None:
            # Ours by attempt, then anything of the run: our launch may have been superseded without our noticing.
            proc_stopped = adapter.stop_tree() and kill_run_processes(str(run.id), None)
        elif _outstanding(run) and run.worker_host and run.worker_host != self.host:
            proc_stopped = False
        else:
            proc_stopped = kill_run_processes(str(run.id), run.process_group_id)
        if not (sandbox_stopped and proc_stopped):
            reason = "cancel_teardown_failed"
            if run.state_reason == reason and State.ORPHANED not in TRANSITIONS[State(run.state)]:
                return  # already recorded this failure, with no change to audit
            pending = run.result | {"teardown_pending": True}
            if State.ORPHANED in TRANSITIONS[State(run.state)]:
                self._move(run, State.ORPHANED, reason, result=pending)
            else:
                # Already orphaned, or outside the worker lifecycle. No self-transition is legal.
                with transaction.atomic():
                    updated = DevelopmentRun.objects.filter(id=run.id, version=run.version).update(
                        state_reason=reason, result=pending, version=F("version") + 1, updated_at=timezone.now()
                    )
                    if not updated:
                        raise StaleRun(str(run.id))
                    _audit(run, "devctl.cancel", "failure", "service:devctl", {"reason": reason})
            return
        self.workers.pop(run.id, None)
        run.result.pop("teardown_pending", None)
        self._settle_usage(run)
        self._move(run, State.CANCELLED, "cancel_requested", process_group_id=None, result=run.result)
        self._cleanup(run)

    def aggregate_usage(self, run_id: uuid.UUID) -> dict[str, list[dict[str, Any]]]:
        return aggregate_usage(DevelopmentRun.objects.get(id=run_id))

    def _cleanup(self, run: DevelopmentRun) -> None:
        """Terminal runs: write the controller's own usage and the provenance record once, release the lease,
        remove worktrees. The session directory is kept (redacted) until its retention ends."""
        self._release(run)
        if "provenance" not in run.result:
            self.write_provenance(run)
        if not UsageRecord.objects.filter(run=run, actor_class="controller").exists():
            with transaction.atomic():
                UsageRecord.objects.create(
                    run=run,
                    actor_class="controller",
                    actor_ref=f"{CONTROLLER_ID}:{run.mode}",
                    usage=Usage(model_calls=Measure(0, Grade.A), tool_calls=Measure(0, Grade.A)).to_json(),
                    measures={"llm": "none"},  # deterministic code path: no model client exists here
                )
            controller_llm_alert(run, 0)
        for path in self._worktrees(self.config.work_root / str(run.id)):
            try:
                git.remove_worktree(self.config.repo, path)
            except git.GitError:
                logger.warning("worktree_cleanup_failed", extra={"fields": {"run": str(run.id), "path": str(path)}})

    def write_provenance(self, run: DevelopmentRun) -> Path:
        """Scrub the session artifacts, then write the run's provenance record next to them (R0-012).

        Written while the workspace still exists, so the record carries the hash of the exact change.
        """
        base = self.config.work_root / str(run.id)
        workspace, session, _ = self._paths(run)
        redactions = sandbox.scrub_artifacts(session, redact)
        for name in self._sweep_state(run, before_launch=False):
            redactions[f"claude-state/removed_unexpected:{name}"] = 1
        for name in ("claude-state", "claude-state-quarantine"):
            kept = base / name
            if kept.is_dir() and not kept.is_symlink():
                for k, v in sandbox.scrub_artifacts(kept, redact).items():
                    redactions[f"{name}/{k}"] = v
        diff_sha = None
        if workspace.exists():
            try:
                diff = self._worker_change(run)[0]
                if diff is None:
                    raise git.GitError("the workspace has a planted .git")
                diff_sha = hashlib.sha256(diff).hexdigest()
                # Redact persisted diff artifact before long-term storage (review M6); diff_sha records raw hash.
                clean_diff, diff_hits = redact(diff.decode("utf-8", errors="replace"))
                if diff_hits:
                    redactions["changes.diff"] = diff_hits
                (base / "changes.diff").write_text(clean_diff, encoding="utf-8")
            except git.GitError:
                logger.warning("provenance_diff_failed", extra={"fields": {"run": str(run.id)}})
        now = timezone.now()
        evidence = base / "sandbox-evidence.json"
        record = {
            "run_id": str(run.id),
            "task_id": run.task_id,
            "spec_path": run.spec_path,
            "spec_sha256": run.spec_sha256,
            "start_commit": run.start_commit,
            "authority_revision": run.authority_revision,
            "controller": {"id": run.controller_id, "version": run.controller_version, "mode": run.mode},
            "execution_profile_id": run.execution_profile_id,
            "profile_revision": run.profile_revision,
            "pins": run.pins,
            "sandbox_profile_id": run.sandbox_profile_id,
            "gate_policy": {"id": run.gate_policy_id, "revision": run.gate_policy_revision},
            "diff_sha256": diff_sha,
            "changed_files": run.result.get("changed_files", []),
            "gates": run.result.get("gates", []),
            "review": run.result.get("review"),
            "redactions": redactions,
            "final_state": run.state,
            "state_reason": run.state_reason,
            "candidate": run.result.get("candidate"),
            "sandbox_evidence": str(evidence) if evidence.exists() else None,
            "written_at": now.isoformat(),
            "retain_until": (now + timedelta(days=self.config.artifact_retention_days)).isoformat(),
        }
        base.mkdir(parents=True, exist_ok=True)
        path = base / "provenance.json"
        data = json.dumps(record, indent=2, sort_keys=True, default=str).encode()
        path.write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        with transaction.atomic():
            DevelopmentRun.objects.filter(id=run.id).update(
                result=run.result | {"provenance": {"path": str(path), "sha256": digest}},
                version=F("version") + 1,
                updated_at=now,
            )
            _audit(run, "devctl.provenance_written", "success", "service:devctl", {"sha256": digest})
        run.refresh_from_db()
        return path

    def cleanup_orphans(self) -> dict[str, int]:
        """Find and stop what no live run owns (R0-012): lost controllers, stray processes and sandboxes,
        worktrees of finished runs, and session artifacts past retention. Safe to run at any time."""
        counts = {"recovered": 0, "processes": 0, "sandboxes": 0, "worktrees": 0, "expired": 0, "errors": 0}
        now = timezone.now()
        for run in DevelopmentRun.objects.filter(state__in=(State.LEASED, State.WORKSPACE_READY, State.WORKER_RUNNING)):
            lease = TaskLease.objects.filter(run=run, released_at__isnull=True).first()
            if run.id not in self.workers and (lease is None or lease.expires_at < now):
                try:
                    self.recover_orphaned_run(run.id)
                except LeaseLost:
                    continue  # another controller has it
                counts["recovered"] += 1

        def busy() -> set[str]:
            ids = DevelopmentRun.objects.filter(state__in=LEASED_STATES).values_list("id", flat=True)
            return {str(i) for i in ids}

        # List first, then ask who is busy: a launch is recorded before its process exists, so a run that starts in
        # between is seen as busy instead of being taken for an orphan.
        marked = marked_runs()
        for run_id in marked - busy():
            if kill_run_processes(run_id, None):  # a marked process whose run is finished, gone or unknown
                counts["processes"] += 1
            else:
                counts["errors"] += 1
        if self.config.sandbox_list:
            listed = subprocess.run(  # noqa: S603 (operator-installed launcher from settings, no shell)
                list(self.config.sandbox_list), capture_output=True, timeout=60, check=False
            )
            if listed.returncode != 0:
                counts["errors"] += 1
                logger.warning("sandbox_list_failed", extra={"fields": {"exit_code": listed.returncode}})
            else:
                for run_id in set(listed.stdout.decode().split()) - busy():
                    if self.config.sandbox_stop:
                        stopped = subprocess.run(  # noqa: S603
                            [*self.config.sandbox_stop, run_id], capture_output=True, timeout=60, check=False
                        )
                        if stopped.returncode == 0:
                            counts["sandboxes"] += 1
                        else:
                            counts["errors"] += 1
        if self.config.work_root.exists():
            runs = {str(r.id): r for r in DevelopmentRun.objects.all()}
            for base in self.config.work_root.iterdir():
                found = runs.get(base.name)
                finished = found is None or found.state == State.MERGE_CANDIDATE or not TRANSITIONS[State(found.state)]
                if not finished:
                    continue  # still running or resumable: its workspace holds the session's work
                if any(path.exists() for path in self._worktrees(base)):
                    if found is not None:
                        self._cleanup(found)  # also writes the provenance record a crashed controller missed
                        counts["worktrees"] += 1
                    else:
                        removed_any = False
                        for path in self._worktrees(base):
                            if not path.exists():
                                continue
                            try:
                                git.remove_worktree(self.config.repo, path)
                                removed_any = True
                            except git.GitError:
                                counts["errors"] += 1
                                logger.warning("worktree_cleanup_failed", extra={"fields": {"path": str(path)}})
                        if removed_any:
                            counts["worktrees"] += 1
                if self._expired(base, now):
                    try:
                        shutil.rmtree(base)
                        counts["expired"] += 1
                    except OSError:
                        counts["errors"] += 1
                        logger.warning("expired_cleanup_failed", extra={"fields": {"path": str(base)}})
        git.run(self.config.repo, "worktree", "prune")
        orphans = sum(v for k, v in counts.items() if k != "errors")
        logger.info("orphan_cleanup", extra={"fields": {**counts, "orphans": orphans}})
        return counts

    @staticmethod
    def _expired(base: Path, now: datetime) -> bool:
        try:
            record = json.loads((base / "provenance.json").read_text())
            return bool(datetime.fromisoformat(record["retain_until"]) < now)
        except OSError, ValueError, KeyError, TypeError:
            return False  # no readable record: keep it; the operator decides

    def _event(self, run: DevelopmentRun, events: Sequence[tuple[str, str, Mapping[str, Any]]]) -> None:
        if not events:
            return
        with transaction.atomic():
            last = DevelopmentEvent.objects.filter(run=run).order_by("-seq").values_list("seq", flat=True).first()
            seq = (last or 0) + 1
            rows = []
            for i, (kind, actor, data) in enumerate(events):
                clean, _ = redact(dict(data))  # E-036
                rows.append(DevelopmentEvent(run=run, seq=seq + i, type=kind, actor=actor, data=clean))
            DevelopmentEvent.objects.bulk_create(rows)
