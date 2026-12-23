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
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from presence_core.ai.gateway import EVALUABLE, CredentialClass, Grade, Measure, Usage
from presence_core.ai.models import DevelopmentController, ExecutionProfile, RunApproval
from presence_core.audit import AuditEvent, append_audit
from presence_core.devctl import git, sandbox
from presence_core.devctl.adapters import (
    ADAPTERS,
    INHERITED_ENV,
    ProcessWorkerAdapter,
    kill_run_processes,
    marked_runs,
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
from presence_core.devctl.models import ACTOR_CLASSES, DevelopmentEvent, DevelopmentRun, TaskLease, UsageRecord
from presence_core.devctl.taskgraph import TaskGraph, read_task_graph
from presence_core.observability import redact

logger = logging.getLogger("presence.devctl")
CONTROLLER_ID = "presence-direct"
GATE_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TZ")
APPROVAL_HOURS = 12
RETENTION_DAYS = 90  # redacted session artifacts (ADR-0033 section 3); the sandbox profile can set its own
# A licence notice in lines a worker added suggests copied code that brings its licence with it (E-088).
FOREIGN_LICENCE = re.compile(r"^\+.*(SPDX-License-Identifier|Copyright \(c\)|Copyright ©|Licensed under the)", re.M)
GatePolicy = sandbox.GatePolicy


class Refused(Exception):
    """A request the controller will not accept; `reason` is a stable code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class StaleRun(Exception):
    """Another controller moved the run first (optimistic concurrency)."""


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
    # R0-012. `sandbox_profile` is '<id>@<revision>' under infra/devsandbox/profiles; None runs workers on the
    # host and is refused unless `allow_unsandboxed` (tests and the fake harness only).
    sandbox_profile: str | None = None
    allow_unsandboxed: bool = False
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
    if profile.credential_class == CredentialClass.OPERATOR_SUBSCRIPTION and not started_by.startswith("operator:"):
        raise Refused("unattended_subscription")  # ADR-0030: scheduled and unattended runs use API profiles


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
    with transaction.atomic():
        _audit(run, "devctl.run_approved", "success", operator, {"approval_id": str(approval.id)})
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
        if execution_profile_id and execution_profile_id != run.execution_profile_id:
            profile = _profile(execution_profile_id)
            _check_profile(profile, run.started_by)
            run.execution_profile_id, run.profile_revision, run.pins = profile.id, profile.revision, _pins(profile)
            run.worker_session_id, run.approval_id = "", None  # an approval names one profile (E-061)
            fields += ["execution_profile_id", "profile_revision", "pins", "worker_session_id", "approval_id"]
        old = run.state
        run.state, run.state_reason = State.READY, "requeued"
        run.version += 1
        run.save(update_fields=fields)
        _audit(run, "devctl.transition", "success", actor, {"from": old, "to": State.READY, "reason": "requeued"})
    return run


def _audit(run: DevelopmentRun, action: str, result: str, actor: str, detail: Mapping[str, Any]) -> None:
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
        )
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
) -> tuple[int, bytes, bytes]:
    """Run a child with a timeout even when it is root-owned (`sudo`) and `proc.kill()` raises PermissionError."""
    proc = subprocess.Popen(  # noqa: S603 (caller supplies fixed argv, no shell)
        list(argv),
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if on_timeout is not None:
            on_timeout()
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
            handler[state](run)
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
            if state == last and state in (State.PLANNED, State.READY):
                return state  # waiting for a dependency, an approval or the lease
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
        if run.pins.get("credential_class") != CredentialClass.OPERATOR_SUBSCRIPTION:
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
        TaskLease.objects.filter(run=run, holder=self.holder, released_at__isnull=True).update(
            expires_at=timezone.now() + timedelta(seconds=self.config.lease_seconds)
        )

    def _release(self, run: DevelopmentRun) -> None:
        TaskLease.objects.filter(run=run, released_at__isnull=True).update(released_at=timezone.now())

    def _paths(self, run: DevelopmentRun) -> tuple[Path, Path, Path]:
        base = self.config.work_root / str(run.id)
        return base / "workspace", base / "session", base / "verify"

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
        cmd = self.config.harness_commands.get(run.pins["harness"], ())
        in_container = any(Path(part).name == "run-sandbox" for part in cmd)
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
            limits=Limits(**run.limits),
            harness_login=self.config.harness_login,
            container_workspace="/workspace" if in_container else None,
            container_session_dir="/session" if in_container else None,
        )

    def launch_worker(self, run: DevelopmentRun) -> None:
        # Requeue and leasing replace state_reason. Keep sandbox-only failures in result as well.
        reason = run.state_reason or ""
        if (
            run.process_group_id is not None
            or run.result.get("teardown_pending")
            or any(marker in reason for marker in ("teardown_failed", "tree_survived", "teardown_pending"))
        ):
            # A local process scan cannot confirm teardown on a different host.
            local = not run.worker_host or run.worker_host == self.host
            sandbox_stopped = local and self._stop_sandbox(run)
            proc_stopped = local and kill_run_processes(str(run.id), run.process_group_id)
            if not (sandbox_stopped and proc_stopped):
                self._move(run, State.ORPHANED, "teardown_pending", result=run.result | {"teardown_pending": True})
                return
            run.process_group_id = None
            run.result.pop("teardown_pending", None)
        # Checked again here, not only at READY: an approval can expire while the run waits (E-061).
        if not self._approval(run)[0]:
            self._move(run, State.BLOCKED, "awaiting_operator_approval", process_group_id=None, result=run.result)
            return
        # Never start or resume a session in a workspace whose changes could steer the harness or the gates: the
        # harness would read them (CLAUDE.md, .claude/, .mcp.json) before the controller verifies anything.
        _, files = git.worker_diff(Path(run.workspace_path), run.start_commit)
        if touched := sorted(f for f in files if git.matches(f, self._protected(run))):
            self._move(
                run,
                State.WORKER_FAILED,
                "resume_refused:protected_path_modified",
                result={"protected_touched": touched},
                process_group_id=None,
            )
            return
        harness = run.pins["harness"]
        adapter = ADAPTERS[harness](self.config.harness_commands[harness])
        spec = self._spec(run)
        if problem := self.verify_sandbox(run, spec):
            self._move(
                run, State.BLOCKED, f"sandbox_unverified:{problem}"[:200], process_group_id=None, result=run.result
            )
            return
        try:
            if run.worker_session_id:
                session = adapter.resume(spec, run.worker_session_id)
            else:
                session = adapter.start(spec)
        except HandshakeError as e:
            sandbox_stopped = self._stop_sandbox(run)
            tree_stopped = adapter.stop_tree() if adapter.run is not None else True
            self._event(run, [(EventType.WORKER_FAILED, "parent", {"handshake": list(e.mismatches)})])
            if not (sandbox_stopped and tree_stopped):
                self._move(
                    run,
                    State.ORPHANED,
                    f"handshake:{str(e)[:160]};tree_survived",
                    process_group_id=adapter.pgid if adapter.run is not None else run.process_group_id,
                    worker_host=self.host,
                    result=run.result | {"teardown_pending": True},
                )
            else:
                self._move(run, State.WORKER_FAILED, f"handshake:{e}"[:200], process_group_id=None, result=run.result)
            return
        self.workers[run.id] = adapter
        self._move(
            run,
            State.WORKER_RUNNING,
            worker_session_id=session,
            result=run.result,
            process_group_id=adapter.pgid,
            worker_host=self.host,
            worker_started_at=timezone.now(),
            artifact_ref=str(spec.session_dir.parent / "events.jsonl"),
        )

    def verify_sandbox(self, run: DevelopmentRun, spec: RunSpec) -> str | None:
        """None if the worker may start; otherwise why not. Fails closed (R0-012).

        The controller sweeps what it hands the worker (environment, workspace, session directory); the sandbox's
        own `verify` then checks from inside (sockets, LAN, metadata, the login) and its evidence is kept for R0-010.
        """
        if run.sandbox_profile_id == sandbox.UNSANDBOXED and not self.config.allow_unsandboxed:
            return "no_sandbox_profile"
        if run.sandbox_profile_id != sandbox.UNSANDBOXED and run.sandbox_profile_id != self.config.sandbox_profile:
            return "profile_changed"  # the run pinned another revision; re-submit to use this one
        env = {k: os.environ[k] for k in INHERITED_ENV if k in os.environ} | dict(spec.env)
        if findings := sandbox.credential_sweep(
            env, [spec.workspace, spec.session_dir], self.config.harness_login, sockets=()
        ):
            self._event(run, [(EventType.WORKER_FAILED, "controller", {"credential_sweep": findings[:20]})])
            return "credentials:" + ",".join(findings[:3])
        if not self.config.sandbox_verify:
            return None if self.config.allow_unsandboxed else "no_verify_command"
        cred_mode = "api" if spec.credential_class == CredentialClass.API else "subscription"
        verify_cmd = [*self.config.sandbox_verify, "--credential-class", cred_mode, str(run.id)]
        try:
            returncode, stdout, _stderr = _run_interruptible(
                verify_cmd, timeout=300, on_timeout=lambda: self._stop_sandbox(run)
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            return f"verify:{type(e).__name__}"
        evidence = self.config.work_root / str(run.id) / "sandbox-evidence.json"
        evidence.parent.mkdir(parents=True, exist_ok=True)
        text, _ = redact(stdout.decode(errors="replace"))
        evidence.write_text(text)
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
        if cred_mode != "api":
            required_checks.add("api_proxy_blocked")
        if not required_checks.issubset(checks):
            return "bad_evidence:missing_checks"
        if not all(isinstance(v, dict) and v.get("ok") is True for v in checks.values()):
            return "bad_evidence:check_failed"
        return None

    def monitor_worker(self, run: DevelopmentRun) -> None:
        adapter = self.workers.get(run.id)
        if adapter is None:
            lease = TaskLease.objects.filter(run=run, released_at__isnull=True).first()
            if lease is None or lease.expires_at < timezone.now():
                self.recover_orphaned_run(run.id)  # its controller is gone; never start a duplicate
            return
        self._renew(run)
        events = list(adapter.stream_events(wait=0.05))
        self._event(run, [(e.type, e.actor, dict(e.data)) for e in events])
        limits = Limits(**run.limits)
        over = self._over_limit(run, adapter, limits)
        status = adapter.get_state()
        if over:
            self._finish_worker(
                run, adapter, State.TIMED_OUT if over == "wall_seconds" else State.BUDGET_EXHAUSTED, f"limit:{over}"
            )
        elif status == WorkerStatus.FINISHED:
            self._finish_worker(run, adapter, State.VERIFYING, "worker_finished")
        elif status == WorkerStatus.LIMIT_REACHED:
            self._finish_worker(run, adapter, State.BUDGET_EXHAUSTED, adapter._require().reason)
        elif status in (WorkerStatus.FAILED, WorkerStatus.STOPPED):
            self._finish_worker(run, adapter, State.WORKER_FAILED, adapter._require().reason or "failed")

    def _prior_totals(self, run: DevelopmentRun) -> dict[str, Any]:
        """Cumulative worker consumption from earlier attempts/resumes of this run (review B7)."""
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
            totals["model_calls"] += int((u.get("model_calls") or {}).get("value") or 0)
            totals["tokens"] += int((u.get("input_tokens") or {}).get("value") or 0) + int(
                (u.get("output_tokens") or {}).get("value") or 0
            )
            totals["tool_calls"] += int((u.get("tool_calls") or {}).get("value") or 0)
            totals["retries"] += int((m.get("retries") or {}).get("value") or 0)
            if (usd := (u.get("cost_usd") or {}).get("value")) is not None:
                totals["usd"] += Decimal(str(usd))
            if (wall := (m.get("wall_seconds") or {}).get("value")) is not None:
                totals["wall_seconds"] += Decimal(str(wall))
        return totals

    def _over_limit(self, run: DevelopmentRun, adapter: ProcessWorkerAdapter, limits: Limits) -> str | None:
        prior = self._prior_totals(run)
        started = run.worker_started_at or timezone.now()
        elapsed = Decimal(str(max((timezone.now() - started).total_seconds(), 0.0)))
        if prior["wall_seconds"] + elapsed > Decimal(str(limits.wall_seconds)):
            return "wall_seconds"
        usage = adapter._require().usage.values()
        children = [u for actor, u in adapter._require().usage.items() if actor != "parent"]
        checks = {
            "model_calls": prior["model_calls"] + sum(u.model_calls for u in usage) > limits.model_calls,
            "tokens": prior["tokens"] + sum((u.input_tokens or 0) + (u.output_tokens or 0) for u in usage)
            > limits.tokens,
            "children": len(children) > limits.children,
            "child_depth": any(u.depth > limits.child_depth for u in children),
            "retries": prior["retries"] + sum(u.retries for u in usage) > limits.retries,
            "tool_calls": prior["tool_calls"] + sum(u.tool_calls for u in usage) > limits.tool_calls,
            "usd": prior["usd"] + sum((u.cost_usd or Decimal(0) for u in usage), Decimal(0)) > Decimal(limits.usd),
        }
        return next((name for name, hit in checks.items() if hit), None)

    def _finish_worker(self, run: DevelopmentRun, adapter: ProcessWorkerAdapter, new: State, reason: str) -> None:
        # Stop the sandbox container FIRST so sudo run-sandbox exits cleanly before reaping (review N3).
        sandbox_stopped = self._stop_sandbox(run)
        stopped = adapter.stop_tree() and sandbox_stopped
        self.workers.pop(run.id, None)
        self._event(run, list((e.type, e.actor, dict(e.data)) for e in adapter.drain_final_events()))
        status = adapter.get_state()
        over = self._over_limit(run, adapter, Limits(**run.limits))
        if new == State.VERIFYING:
            if over:
                new, reason = (State.TIMED_OUT if over == "wall_seconds" else State.BUDGET_EXHAUSTED), f"limit:{over}"
            elif status == WorkerStatus.LIMIT_REACHED:
                new, reason = State.BUDGET_EXHAUSTED, adapter._require().reason
            elif status != WorkerStatus.FINISHED:
                new, reason = State.WORKER_FAILED, adapter._require().reason or "failed"
        usage, measures = adapter.get_usage(), adapter.get_measures()
        wall = (timezone.now() - run.worker_started_at).total_seconds() if run.worker_started_at else None
        with transaction.atomic():
            for actor, u in usage.items():
                UsageRecord.objects.create(
                    run=run,
                    actor_class="worker_parent" if actor == "parent" else "worker_child",
                    actor_ref=f"{run.pins['harness']}:{actor}",
                    usage=u.to_json(),
                    measures=measures[actor]
                    | (
                        {"wall_seconds": Measure(Decimal(f"{wall:.3f}"), Grade.C).to_json()}
                        if actor == "parent" and wall
                        else {}
                    ),
                )
        if not stopped:
            logger.error("stop_tree_incomplete", extra={"fields": {"run": str(run.id)}})
            reason = f"{reason[:180]};tree_survived"
            new = State.ORPHANED
            run.result["teardown_pending"] = True
        self._move(
            run, new, reason[:200], process_group_id=None if stopped else run.process_group_id, result=run.result
        )

    def _stop_sandbox(self, run: DevelopmentRun) -> bool:
        """Stop the run's container. Killing the worker's `docker run` client does not stop the container."""
        if not self.config.sandbox_stop:
            return True
        try:
            done = subprocess.run(  # noqa: S603 (operator-installed launcher from settings, no shell)
                [*self.config.sandbox_stop, str(run.id)], capture_output=True, timeout=60, check=False
            )
        except OSError, subprocess.TimeoutExpired:
            return False
        return done.returncode == 0

    def _protected(self, run: DevelopmentRun) -> list[str]:
        """Protected paths as listed at the pinned commit, plus the task's spec."""
        return [*git.protected_patterns(self.config.repo, run.start_commit), run.spec_path]

    def execute_gate_policy(self, run: DevelopmentRun) -> None:
        """Re-apply the worker's diff in a clean worktree and run the pinned gates there (E-039, E-030/E-031)."""
        workspace, _, verify = self._paths(run)
        diff, files = git.worker_diff(workspace, run.start_commit)
        touched = sorted(f for f in files if git.matches(f, self._protected(run)))
        result: dict[str, Any] = {"changed_files": files, "protected_touched": touched, "gates": []}
        if touched:
            self._move(run, State.GATE_FAILED, "protected_path_modified", result=result)
            return
        policy = self.config.gate_policies.get(run.gate_policy_id)
        if policy is None or policy.revision != run.gate_policy_revision:
            self._move(run, State.GATE_FAILED, "gate_policy_revision_changed", result=result)
            return  # gates run exactly as pinned at submission, or not at all
        git.remove_worktree(self.config.repo, verify)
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
        with gate_home:
            self._run_gates(
                policy,
                verify,
                env,
                result,
                self.config.gate_run_as,
                on_command_done=lambda: self._stop_sandbox(run),
            )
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
                )
                code: int | None = code_int
                tail, _ = redact(stdout.decode(errors="replace")[-2000:] + stderr.decode(errors="replace")[-2000:])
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
        head = git.commit_candidate(verify, branch, message, env=self.config.commit_env)
        result = run.result | {"candidate": {"branch": branch, "commit": head}}
        if git.conflicts(self.config.repo, run.base_ref, head):
            self._move(run, State.CONFLICT, "conflicts_with_base", result=result)
        else:
            self._move(run, State.MERGE_CANDIDATE, result=result)

    def recover_orphaned_run(self, run_id: uuid.UUID) -> str:
        """Stop whatever the lost controller left running, then requeue so the same session is resumed."""
        run = DevelopmentRun.objects.get(id=run_id)
        if run.state not in (State.LEASED, State.WORKSPACE_READY, State.WORKER_RUNNING):
            return run.state
        if run.worker_host and run.worker_host != self.host:
            self._move(run, State.ORPHANED, f"worker_on:{run.worker_host}")  # cannot reach it; operator decides
            return State.ORPHANED
        sandbox_stopped = self._stop_sandbox(run)
        stopped = kill_run_processes(str(run.id), run.process_group_id) and sandbox_stopped
        if stopped:
            run.result.pop("teardown_pending", None)
        else:
            run.result["teardown_pending"] = True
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
            proc_stopped = adapter.stop_tree()
        elif (
            (run.process_group_id is not None or run.result.get("teardown_pending"))
            and run.worker_host
            and run.worker_host != self.host
        ):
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
        for path in self._paths(run)[::2]:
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
        claude_state = base / "claude-state"
        if claude_state.is_dir() and not claude_state.is_symlink():
            for k, v in sandbox.scrub_artifacts(claude_state, redact).items():
                redactions[f"claude-state/{k}"] = v
        diff_sha = None
        if workspace.exists():
            try:
                diff, _ = git.worker_diff(workspace, run.start_commit)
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
                self.recover_orphaned_run(run.id)
                counts["recovered"] += 1
        busy = {str(i) for i in DevelopmentRun.objects.filter(state__in=LEASED_STATES).values_list("id", flat=True)}
        for run_id in marked_runs() - busy:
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
                for run_id in set(listed.stdout.decode().split()) - busy:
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
                if any((base / p).exists() for p in ("workspace", "verify")):
                    if found is not None:
                        self._cleanup(found)  # also writes the provenance record a crashed controller missed
                        counts["worktrees"] += 1
                    else:
                        removed_any = False
                        for path in (base / "workspace", base / "verify"):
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
