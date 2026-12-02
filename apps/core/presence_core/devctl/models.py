"""Development controller tables (R0-011). Platform-level: no tenant data is stored here, so no tenant_id/RLS.

The runtime role may insert and update runs and leases and append events and usage; it can delete nothing
(migration 0005). Contract: contracts/schemas/development-run.schema.json.
"""

import uuid

from django.db import models
from django.db.models import Q

from presence_core.devctl.contracts import ControllerMode, State

STATES = [(s.value, s.value) for s in State]
ACTOR_CLASSES = ["controller", "worker_parent", "worker_child", "reviewer", "external"]


class DevelopmentRun(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    task_id = models.CharField(max_length=100)
    spec_path = models.CharField(max_length=300)
    spec_sha256 = models.CharField(max_length=64)  # pinned at submission; a later change is refused (E-030)
    authority_revision = models.JSONField(default=dict)  # ADR tree and AGENTS.md hashes at start_commit
    base_ref = models.CharField(max_length=200, default="main")
    start_commit = models.CharField(max_length=40)
    controller_id = models.CharField(max_length=100)
    controller_version = models.CharField(max_length=100)
    mode = models.CharField(max_length=30, default=ControllerMode.DETERMINISTIC)
    execution_profile_id = models.CharField(max_length=100)
    profile_revision = models.PositiveIntegerField()
    sandbox_profile_id = models.CharField(max_length=100, default="none-r0-012")  # sandbox arrives with R0-012
    gate_policy_id = models.CharField(max_length=100)
    gate_policy_revision = models.PositiveIntegerField()
    pins = models.JSONField(default=dict)  # harness version, provider model ID, reasoning, credential class
    allowed_paths = models.JSONField(default=list)
    allowed_tools = models.JSONField(default=list)
    network = models.CharField(max_length=30, default="provider-only")
    limits = models.JSONField(default=dict)
    state = models.CharField(max_length=30, choices=STATES, default=State.PLANNED)
    state_reason = models.CharField(max_length=200, blank=True, default="")
    version = models.PositiveIntegerField(default=1)  # optimistic concurrency
    started_by = models.CharField(max_length=200)  # "operator:<id>" or "schedule:<name>"; a label, not authority
    approval_id = models.UUIDField(null=True, blank=True)  # a RunApproval for task_id (E-061)
    cancel_requested = models.BooleanField(default=False)
    workspace_path = models.CharField(max_length=500, blank=True, default="")
    worker_session_id = models.CharField(max_length=200, blank=True, default="")
    worker_host = models.CharField(max_length=200, blank=True, default="")
    process_group_id = models.IntegerField(null=True, blank=True)
    worker_started_at = models.DateTimeField(null=True, blank=True)
    previous_run = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT)
    result = models.JSONField(default=dict)  # gate exit codes, review findings, candidate branch and commit
    artifact_ref = models.CharField(max_length=500, blank=True, default="")  # sanitised raw events, by reference
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(state__in=[s.value for s in State]), name="devrun_state"),
            models.CheckConstraint(condition=Q(mode__in=[m.value for m in ControllerMode]), name="devrun_mode"),
        ]

    def __str__(self) -> str:
        return f"{self.task_id}:{self.id}"


class TaskLease(models.Model):
    """At most one unreleased lease per task: the database refuses a second active worker (E-027)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    task_id = models.CharField(max_length=100)
    run = models.ForeignKey(DevelopmentRun, on_delete=models.PROTECT)
    holder = models.CharField(max_length=200)  # controller instance
    acquired_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()  # renewed while the run is monitored
    released_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["task_id"], condition=Q(released_at__isnull=True), name="one_active_lease")
        ]

    def __str__(self) -> str:
        return f"{self.task_id}@{self.holder}"


class DevelopmentEvent(models.Model):
    """One normalised event, redacted before storage. Raw sanitised events live at run.artifact_ref."""

    id = models.BigAutoField(primary_key=True)
    run = models.ForeignKey(DevelopmentRun, on_delete=models.PROTECT)
    seq = models.PositiveIntegerField()
    type = models.CharField(max_length=40)
    actor = models.CharField(max_length=200)
    data = models.JSONField(default=dict)
    occurred_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["run", "seq"], name="devevent_seq")]

    def __str__(self) -> str:
        return f"{self.run_id}#{self.seq} {self.type}"


class UsageRecord(models.Model):
    """Usage per actor class, never summed into one bucket. Each value carries its provenance grade."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4)  # the usage ID (controller usage has its own)
    run = models.ForeignKey(DevelopmentRun, on_delete=models.PROTECT)
    actor_class = models.CharField(max_length=20, choices=[(a, a) for a in ACTOR_CLASSES])
    actor_ref = models.CharField(max_length=200)
    usage = models.JSONField()  # gateway.Usage.to_json()
    measures = models.JSONField(default=dict)  # reasoning tokens, compactions, retries, wall seconds (graded)
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(actor_class__in=ACTOR_CLASSES), name="usage_actor_class")]

    def __str__(self) -> str:
        return f"{self.run_id}:{self.actor_class}:{self.actor_ref}"
