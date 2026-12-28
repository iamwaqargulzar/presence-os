"""The in-repo deterministic development controller ("presence-direct", ADR-0040). It spends no LLM tokens.

Durable state is the DevelopmentRun row; `step()` moves a run one state forward, so any controller process
can pick a run up again after a restart. Only one worker per task can hold the lease (E-027). A worker saying
"done" proves nothing: the controller re-applies its diff in a clean worktree and runs the gates itself (E-039).
"""

import logging
import os
import socket
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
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
from presence_core.devctl import git
from presence_core.devctl.adapters import ADAPTERS, ProcessWorkerAdapter, kill_run_processes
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
# Checked as well as `.github/protected-paths` at the pinned commit: harness settings and gate configuration a
# worker could use to steer the next session or weaken the gates. shortcut: belongs in .github/protected-paths,
# which only the owner may change; move these there and drop this list.
CONTROLLER_PROTECTED = (
    ".claude/*",
    ".mcp.json",
    "CLAUDE.md",
    "AGENTS.md",
    "pyproject.toml",
    "uv.lock",
    ".pre-commit-config.yaml",
    "apps/web/package.json",
    "apps/web/package-lock.json",
    "apps/web/tsconfig*.json",
    "apps/web/eslint.config.*",
)


class Refused(Exception):
    """A request the controller will not accept; `reason` is a stable code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class StaleRun(Exception):
    """Another controller moved the run first (optimistic concurrency)."""


@dataclass(frozen=True, kw_only=True)
class GatePolicy:
    revision: int
    commands: Sequence[Sequence[str]]
    timeout_seconds: float = 3600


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

    @classmethod
    def from_settings(cls) -> Config:
        c = settings.PRESENCE_DEVCTL
        return cls(
            repo=Path(c["repo"]),
            work_root=Path(c["work_root"]),
            harness_commands=c["harness_commands"],
            gate_policies={k: GatePolicy(**v) for k, v in c["gate_policies"].items()},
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
    try:
        graph = read_task_graph(config.repo, base_ref)
    except ValueError as exc:
        raise Refused("invalid_task_graph") from exc
    if task_id not in graph.tasks:
        raise Refused("unknown_task")
    if gate_policy_id not in config.gate_policies:
        raise Refused("unknown_gate_policy")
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
        try:
            self.graph = read_task_graph(self.config.repo, base_ref)
        except ValueError as exc:
            raise Refused("invalid_task_graph") from exc
        return self.graph

    def ready_tasks(self) -> list[str]:
        graph = self.graph or self.register_task_graph()
        return [t for t in graph.order() if self._deps_done(graph, t)]

    def _deps_done(self, graph: TaskGraph, task_id: str) -> bool:
        return set(graph.tasks[task_id].depends_on) <= self._done(graph)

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
            return State.CANCELLED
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
        try:
            graph = read_task_graph(self.config.repo, run.start_commit)
            base_graph = read_task_graph(self.config.repo, run.base_ref)
        except ValueError:
            DevelopmentRun.objects.filter(id=run.id).update(state_reason="waiting:invalid_task_graph")
            return
        if run.task_id not in graph.tasks:
            DevelopmentRun.objects.filter(id=run.id).update(state_reason="waiting:unknown_task")
            return
        dependencies = set(graph.tasks[run.task_id].depends_on)
        pinned_done = graph.satisfied(())
        base_done = base_graph.satisfied(())
        completed = DevelopmentRun.objects.filter(state__in=DONE_STATES, task_id__in=dependencies).only(
            "task_id", "state", "result"
        )
        repo = self.config.repo
        pinned_run_done: set[str] = set()
        base_run_done: set[str] = set()
        for dependency_run in completed:
            candidate = dependency_run.result.get("candidate", {}).get("commit")
            if (
                not isinstance(candidate, str)
                or len(candidate) != 40
                or any(c not in "0123456789abcdef" for c in candidate)
            ):
                continue
            try:
                git.run(repo, "merge-base", "--is-ancestor", candidate, run.start_commit)
                pinned_run_done.add(dependency_run.task_id)
            except git.GitError:
                try:
                    git.run(repo, "merge-base", "--is-ancestor", candidate, run.base_ref)
                    base_run_done.add(dependency_run.task_id)
                except git.GitError:
                    continue
        pinned_done |= pinned_run_done
        base_done |= base_run_done
        missing = sorted(dependencies - pinned_done)
        stale = sorted(set(missing) & base_done)
        if stale:
            self._move(run, State.BLOCKED, "dependency_base_stale")
            return
        if missing:
            reason = "waiting:" + ",".join(missing)
            if len(reason) > 200:
                reason = reason[:197] + "..."
            DevelopmentRun.objects.filter(id=run.id).update(state_reason=reason)
            return
        self._move(run, State.READY)

    def _done(self, graph: TaskGraph) -> set[str]:
        return graph.satisfied(DevelopmentRun.objects.filter(state__in=DONE_STATES).values_list("task_id", flat=True))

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
        )

    def launch_worker(self, run: DevelopmentRun) -> None:
        # Checked again here, not only at READY: an approval can expire while the run waits (E-061).
        if not self._approval(run)[0]:
            self._move(run, State.BLOCKED, "awaiting_operator_approval")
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
            )
            return
        harness = run.pins["harness"]
        adapter = ADAPTERS[harness](self.config.harness_commands[harness])
        spec = self._spec(run)
        try:
            if run.worker_session_id:
                session = adapter.resume(spec, run.worker_session_id)
            else:
                session = adapter.start(spec)
        except HandshakeError as e:
            self._event(run, [(EventType.WORKER_FAILED, "parent", {"handshake": list(e.mismatches)})])
            self._move(run, State.WORKER_FAILED, f"handshake:{e}"[:200])
            return
        self.workers[run.id] = adapter
        self._move(
            run,
            State.WORKER_RUNNING,
            worker_session_id=session,
            process_group_id=adapter.pgid,
            worker_host=self.host,
            worker_started_at=timezone.now(),
            artifact_ref=str(spec.session_dir / "events.jsonl"),
        )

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

    def _over_limit(self, run: DevelopmentRun, adapter: ProcessWorkerAdapter, limits: Limits) -> str | None:
        started = run.worker_started_at or timezone.now()
        if (timezone.now() - started).total_seconds() > limits.wall_seconds:
            return "wall_seconds"
        usage = adapter._require().usage.values()
        children = [u for actor, u in adapter._require().usage.items() if actor != "parent"]
        checks = {
            "model_calls": sum(u.model_calls for u in usage) > limits.model_calls,
            "tokens": sum(u.input_tokens + u.output_tokens for u in usage) > limits.tokens,
            "children": len(children) > limits.children,
            "child_depth": any(u.depth > limits.child_depth for u in children),
            "retries": sum(u.retries for u in usage) > limits.retries,
        }
        return next((name for name, hit in checks.items() if hit), None)

    def _finish_worker(self, run: DevelopmentRun, adapter: ProcessWorkerAdapter, new: State, reason: str) -> None:
        stopped = adapter.stop_tree()
        self.workers.pop(run.id, None)
        self._event(run, list((e.type, e.actor, dict(e.data)) for e in adapter.stream_events()))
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
            reason = f"{reason};tree_survived"
        self._move(run, new, reason[:200], process_group_id=None)

    def _protected(self, run: DevelopmentRun) -> list[str]:
        """Protected paths as listed at the pinned commit, the controller's own list, and the task's spec."""
        return [*git.protected_patterns(self.config.repo, run.start_commit), *CONTROLLER_PROTECTED, run.spec_path]

    def execute_gate_policy(self, run: DevelopmentRun) -> None:
        """Re-apply the worker's diff in a clean worktree and run the pinned gates there (E-039, E-030/E-031)."""
        workspace, _, verify = self._paths(run)
        diff, files = git.worker_diff(workspace, run.start_commit)
        touched = sorted(f for f in files if git.matches(f, self._protected(run)))
        result: dict[str, Any] = {"changed_files": files, "protected_touched": touched, "gates": []}
        if touched:
            self._move(run, State.GATE_FAILED, "protected_path_modified", result=result)
            return
        policy = self.config.gate_policies[run.gate_policy_id]
        git.remove_worktree(self.config.repo, verify)
        git.add_worktree(self.config.repo, verify, run.start_commit)
        try:
            git.apply(verify, diff)
        except git.GitError:
            self._move(run, State.GATE_FAILED, "diff_does_not_apply", result=result)
            return
        # Gates get a fresh HOME, so nothing the worker left in a home directory (tool config, caches) reaches them.
        # shortcut: gates and workers still run as the same Unix user; a separate gate user comes with the R0-012
        # sandbox.
        gate_home = tempfile.TemporaryDirectory(prefix="gate-home-", dir=verify.parent)
        env = {k: os.environ[k] for k in GATE_ENV if k in os.environ} | {"HOME": gate_home.name}
        started = time.monotonic()
        with gate_home:
            self._run_gates(policy, verify, env, result)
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
    def _run_gates(policy: GatePolicy, verify: Path, env: Mapping[str, str], result: dict[str, Any]) -> None:
        for command in policy.commands:
            t0 = time.monotonic()
            try:
                done = subprocess.run(  # noqa: S603 (gate commands come from controller settings, not the worker)
                    list(command),
                    cwd=verify,
                    env=env,
                    capture_output=True,
                    timeout=policy.timeout_seconds,
                    check=False,
                )
                code: int | None = done.returncode
                tail, _ = redact(
                    done.stdout.decode(errors="replace")[-2000:] + done.stderr.decode(errors="replace")[-2000:]
                )
            except subprocess.TimeoutExpired:
                code, tail = None, "timeout"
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
        stopped = kill_run_processes(str(run.id), run.process_group_id)
        self._move(
            run,
            State.ORPHANED,
            "controller_lost" if stopped else "controller_lost;tree_survived",
            process_group_id=None,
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
        adapter = self.workers.pop(run.id, None)
        if adapter is not None:
            adapter.stop_tree()
        elif run.process_group_id and run.worker_host == self.host:
            kill_run_processes(str(run.id), run.process_group_id)
        self._move(run, State.CANCELLED, "cancel_requested", process_group_id=None)
        self._cleanup(run)

    def aggregate_usage(self, run_id: uuid.UUID) -> dict[str, list[dict[str, Any]]]:
        return aggregate_usage(DevelopmentRun.objects.get(id=run_id))

    def _cleanup(self, run: DevelopmentRun) -> None:
        """Terminal runs: write the controller's own usage once, release the lease, remove worktrees."""
        self._release(run)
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
