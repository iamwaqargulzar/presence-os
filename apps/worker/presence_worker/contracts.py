"""Small typed values that cross the workflow/activity boundary. Large data travels as an ArtifactRef, never inline."""

import re
from dataclasses import dataclass
from uuid import UUID

# No leading dot, so "." and ".." can never act as a path segment.
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}$")
SHA256_HEX = re.compile(r"[0-9a-f]{64}")  # use with fullmatch


@dataclass(frozen=True)
class TenantContext:
    """Who a workflow runs for. Passed explicitly in every workflow and activity input, so a retry on any worker
    sees the same tenant. tenant_id is the UUID R0-003's tenant_context() takes (see activities.tenant_scope).
    Trust boundary: start helpers must build it from the authenticated server-side session, never from request data."""

    tenant_id: UUID
    profile_id: str
    trace_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.tenant_id, UUID):
            raise ValueError("tenant_id must be a UUID")
        for name in ("profile_id", "trace_id"):
            if not _SAFE_ID.fullmatch(getattr(self, name)):
                raise ValueError(f"{name} must match {_SAFE_ID.pattern}")


@dataclass(frozen=True)
class ArtifactRef:
    """sha256 becomes a file name, so only a plain digest is accepted (no path traversal into another tenant)."""

    sha256: str
    size: int

    def __post_init__(self) -> None:
        if not isinstance(self.sha256, str) or not SHA256_HEX.fullmatch(self.sha256):
            raise ValueError("sha256 must be 64 lowercase hex characters")
        if type(self.size) is not int or self.size < 0:  # type(), because bool is an int
            raise ValueError("size must be a non-negative integer")


@dataclass(frozen=True)
class ReferenceInput:
    ctx: TenantContext
    request_key: str
    approval_timeout_s: float = 7 * 24 * 3600


@dataclass(frozen=True)
class PrepareInput:
    ctx: TenantContext
    request_key: str


@dataclass(frozen=True)
class EffectInput:
    ctx: TenantContext
    idempotency_key: str
    draft: ArtifactRef


@dataclass(frozen=True)
class EffectResult:
    idempotency_key: str
    first_time: bool


@dataclass(frozen=True)
class Decision:
    approved: bool
    decided_by: str  # claimed by the sender and unverified until the Action Broker (R1-003) checks it


@dataclass(frozen=True)
class ReferenceResult:
    outcome: str  # completed | rejected | timed_out
    draft: ArtifactRef
    effect: EffectResult | None = None
