import uuid

from django.db import models

# AI registries live in their own module (R0-007); imported here so Django finds them.
from presence_core.ai.models import (  # noqa: F401
    AiModel,
    DevelopmentController,
    EvaluationRun,
    ExecutionProfile,
    Harness,
    TaskClassRoute,
)
from presence_core.devctl.models import DevelopmentEvent, DevelopmentRun, TaskLease, UsageRecord  # noqa: F401


# Fixture tables that prove the tenant pattern (R0-003); real entities arrive with R0-004.
class RlsFixtureParent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    tenant_id = models.UUIDField()
    name = models.CharField(max_length=50)

    class Meta:
        # Target of the composite (tenant_id, id) foreign key from children.
        constraints = [models.UniqueConstraint(fields=["tenant_id", "id"], name="rlsfixtureparent_tenant_id")]

    def __str__(self) -> str:
        return self.name


class RlsFixtureChild(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    tenant_id = models.UUIDField()
    # The real constraint is the composite foreign key in migration 0001, so a child can only point at a
    # parent of its own tenant and the check cannot reveal another tenant's rows.
    parent = models.ForeignKey(RlsFixtureParent, on_delete=models.CASCADE, db_constraint=False)
    note = models.CharField(max_length=50)

    def __str__(self) -> str:
        return self.note


class FileState(models.TextChoices):
    """File quarantine states (R0-008, contracts/schemas/file-object.schema.json). Only AVAILABLE is readable."""

    UPLOADED = "uploaded"
    QUARANTINED = "quarantined"
    TYPE_VALIDATED = "type_validated"
    LIMITS_CHECKED = "limits_checked"
    SCANNED = "scanned"
    PARSED = "parsed"
    AVAILABLE = "available"
    REJECTED = "rejected"


class FileObject(models.Model):
    """An uploaded file. The bytes live in the object store under a generated key, never under the upload's name."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    tenant_id = models.UUIDField()
    state = models.CharField(max_length=20, choices=FileState.choices, default=FileState.UPLOADED)
    declared_name = models.CharField(max_length=255)  # shown to people only; never a path
    declared_type = models.CharField(max_length=100)
    detected_type = models.CharField(max_length=100, blank=True)
    size = models.BigIntegerField()
    sha256 = models.CharField(max_length=64)
    scan_version = models.CharField(max_length=200, blank=True)
    rejection_reason = models.CharField(max_length=100, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return str(self.id)


class SecretReference(models.Model):
    """Where a secret lives in the secrets store. Never the value (docs/security/secrets.md, E-022)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    tenant_id = models.UUIDField()
    property_key = models.CharField(max_length=63, blank=True)  # empty: shared by the tenant's properties
    environment = models.CharField(max_length=20)
    name = models.CharField(max_length=63)
    backend = models.CharField(max_length=20)
    path = models.CharField(max_length=300)
    version = models.PositiveIntegerField()
    created_by = models.CharField(max_length=100)
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant_id", "property_key", "environment", "name"], name="secretreference_namespace"
            ),
            models.UniqueConstraint(fields=["tenant_id", "path"], name="secretreference_tenant_path"),
            models.CheckConstraint(
                condition=models.Q(property_key="") | models.Q(property_key__regex=r"^[a-z][a-z0-9_-]{0,62}$"),
                name="secretreference_property_key_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(name__regex=r"^[a-z][a-z0-9_-]{0,62}$"),
                name="secretreference_name_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(environment__in=("production", "staging", "development")),
                name="secretreference_environment_valid",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.environment}/{self.name}"
