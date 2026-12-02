"""Model, harness, controller and execution-profile registries, and PresenceBench runs (R0-007).

Platform-level, not tenant-scoped: no tenant_id and no RLS. The runtime role reads the registries and appends
evaluation runs (grants in migration 0003); registry rows change only during migrate (registry.sync_registry).
Credentials are referenced by name only.
"""

import uuid
from collections.abc import Iterable
from datetime import timedelta

from django.db import models
from django.db.models import F, Q
from django.db.models.functions import Now

from presence_core.ai.gateway import CredentialClass, Status

STATUS_CHOICES = [(s.value, s.value) for s in Status]


def _in(field: str, values: Iterable[str]) -> Q:
    return Q(**{f"{field}__in": [str(v) for v in values]})


class AiModel(models.Model):
    id = models.CharField(primary_key=True, max_length=100)  # registry key; names are data, never code
    provider = models.CharField(max_length=100)
    provider_model_id = models.CharField(max_length=200)
    version = models.CharField(max_length=100, blank=True, default="")
    locality = models.CharField(max_length=10, choices=[("cloud", "cloud"), ("local", "local")], default="cloud")
    capabilities = models.JSONField(default=list)  # gateway.Operation values
    features = models.JSONField(default=list)  # e.g. "tools", "structured_output"
    pricing = models.JSONField(default=dict)  # with source and as_of; revalidate before relying on it
    notes = models.TextField(blank=True)
    revision = models.PositiveIntegerField(default=1)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(locality__in=["cloud", "local"]), name="aimodel_locality")]

    def __str__(self) -> str:
        return self.id


class Harness(models.Model):
    id = models.CharField(primary_key=True, max_length=100)
    name = models.CharField(max_length=200)
    version = models.CharField(max_length=100)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES)
    role = models.CharField(max_length=50)  # e.g. primary, second, fallback, challenger, specialist, direct
    notes = models.TextField(blank=True)
    revision = models.PositiveIntegerField(default=1)

    class Meta:
        verbose_name_plural = "harnesses"
        constraints = [models.CheckConstraint(condition=_in("status", Status), name="harness_status")]

    def __str__(self) -> str:
        return self.id


class DevelopmentController(models.Model):
    """Project-level controller. Deliberately a separate registry from worker harnesses."""

    id = models.CharField(primary_key=True, max_length=100)
    name = models.CharField(max_length=200)
    version = models.CharField(max_length=100)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES)
    selected = models.BooleanField(default=False)
    notes = models.TextField(blank=True)
    revision = models.PositiveIntegerField(default=1)

    class Meta:
        constraints = [models.CheckConstraint(condition=_in("status", Status), name="controller_status")]

    def __str__(self) -> str:
        return self.id


class ExecutionProfile(models.Model):
    """Model x Harness x reasoning x context strategy. Contract: contracts/schemas/execution-profile.schema.json."""

    id = models.CharField(primary_key=True, max_length=100)
    model = models.ForeignKey(AiModel, on_delete=models.PROTECT)
    harness = models.ForeignKey(Harness, on_delete=models.PROTECT)
    reasoning = models.JSONField(default=dict)
    context_strategy = models.CharField(max_length=100)
    cache_strategy = models.CharField(max_length=100, blank=True, default="")
    qualified_roles = models.JSONField(default=list)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES)
    credential_class = models.CharField(max_length=30, choices=[(c.value, c.value) for c in CredentialClass])
    credential_ref = models.CharField(max_length=200, blank=True, default="")  # secret name, never the secret
    adapter = models.CharField(max_length=100, blank=True, default="")  # gateway adapter key; empty: harness-only
    benchmark_summary = models.JSONField(default=dict)
    revision = models.PositiveIntegerField(default=1)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=_in("status", Status), name="profile_status"),
            models.CheckConstraint(condition=_in("credential_class", CredentialClass), name="profile_credential"),
        ]

    def __str__(self) -> str:
        return self.id


class TaskClassRoute(models.Model):
    """Task class -> execution profiles in preference order. Changing routing is a data change only."""

    task_class = models.CharField(primary_key=True, max_length=100)
    profiles = models.JSONField(default=list)
    notes = models.TextField(blank=True)
    revision = models.PositiveIntegerField(default=1)

    def __str__(self) -> str:
        return self.task_class


class EvaluationRun(models.Model):
    """One PresenceBench trial. Summary rows are kept without limit; artifacts live in the object store."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    task_id = models.CharField(max_length=100)
    task_version = models.CharField(max_length=50)
    verifier_sha256 = models.CharField(max_length=64)
    profile = models.ForeignKey(ExecutionProfile, on_delete=models.PROTECT)
    profile_revision = models.PositiveIntegerField()
    identity = models.JSONField()  # model, harness, reasoning, prompt hash, context strategy, tools, trial, env
    trial = models.PositiveIntegerField(default=1)
    success = models.BooleanField()
    failure_reason = models.CharField(max_length=100, blank=True, default="")
    usage = models.JSONField()  # RunUsage.to_json(): every value carries its provenance grade
    wall_seconds = models.FloatField()
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField()
    artifact_ref = models.CharField(max_length=500, blank=True, default="")  # object-store key, kept 180 days

    def __str__(self) -> str:
        return f"{self.task_id}@{self.profile_id}#{self.trial}"


class RunApproval(models.Model):
    """An operator's recorded approval for one task's run on an OPERATOR_SUBSCRIPTION profile (E-061).

    The runtime role can only read this table (migration 0004), so runtime code cannot forge an approval. R0-011
    records approvals through `devctl approve`, which needs a terminal and the owner's database role. For a
    development run the approval names the run and the execution profile: a reroute needs a new approval.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    task_id = models.CharField(max_length=200)
    run_id = models.UUIDField(null=True, blank=True)  # the DevelopmentRun approved (R0-011)
    execution_profile_id = models.CharField(max_length=100, blank=True, default="")
    approved_by = models.CharField(max_length=200)  # "operator:<id>", from the operator's authenticated session
    approved_at = models.DateTimeField(db_default=Now())
    expires_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(expires_at__lte=F("approved_at") + timedelta(hours=24)), name="approval_max_24h"
            )
        ]

    def __str__(self) -> str:
        return f"{self.task_id} by {self.approved_by}"
