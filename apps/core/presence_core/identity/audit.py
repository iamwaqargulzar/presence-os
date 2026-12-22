"""Audit events emitted by the identity kernel (R0-004), stored in R0-006's append-only ledger."""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from presence_core.audit import AuditEvent as LedgerEvent
from presence_core.audit import Result, append_audit


@dataclass(frozen=True, kw_only=True)
class AuditEvent:
    action: str  # auth.login, auth.login_failed, auth.logout, auth.profile_switch, tenant.created, membership.changed
    result: Result
    actor: str  # "user:<person id>", "service:<name>" or "anonymous"
    tenant_id: UUID | None = None
    profile_id: UUID | None = None
    detail: dict[str, Any] = field(default_factory=dict)  # never emails, tokens or names


def emit_audit(event: AuditEvent) -> None:
    """Store `event` in the caller's transaction; a failed write raises, so the operation rolls back.

    Call inside tenant_context(event.tenant_id), or transaction.atomic() when there is no tenant.
    """
    append_audit(
        LedgerEvent(
            action=event.action,
            result=event.result,
            actor=event.actor,
            tenant_id=event.tenant_id,
            profile_id=str(event.profile_id) if event.profile_id else None,
            detail=event.detail,
        )
    )
