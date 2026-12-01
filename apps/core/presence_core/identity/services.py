"""Tenant creation, invitations and membership lookup (R0-004). Every query runs as the runtime role.

Tenant data is read in `tenant_context()`. Two narrower, transaction-scoped settings let a person find their own
rows across tenants (migration 0001): `presence.person_id` shows their memberships and those memberships'
profiles and tenants; `presence.login_email` shows pending invitations to that verified email.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from uuid import UUID, uuid4

from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.db.models import F
from django.utils import timezone

from presence_core.identity.audit import AuditEvent, emit_audit
from presence_core.identity.models import Invitation, Membership, Person, Profile, Role, Tenant, TenantState
from presence_core.tenancy import tenant_context

PERSON_SETTING = "presence.person_id"
EMAIL_SETTING = "presence.login_email"


@contextmanager
def person_context(person_id: UUID | None = None, email: str = "") -> Iterator[None]:
    """Run the block in a transaction that sees `person_id`'s memberships and `email`'s pending invitations."""
    with transaction.atomic(using=DEFAULT_DB_ALIAS):
        _set_person_settings(str(person_id or ""), email)
        yield
        # On error the rollback restores the settings; on success clear them for the rest of an outer transaction.
        _set_person_settings("", "")


def _set_person_settings(person_id: str, email: str) -> None:
    with connections[DEFAULT_DB_ALIAS].cursor() as cursor:
        cursor.execute(
            "SELECT set_config(%s, %s, true), set_config(%s, %s, true)",
            [PERSON_SETTING, person_id, EMAIL_SETTING, email],
        )


@dataclass(frozen=True)
class Acting:
    """The profile a request acts as. Every tenant-scoped action uses `tenant_id` from here, never from input."""

    person_id: UUID
    membership_id: UUID
    tenant_id: UUID
    profile_id: UUID
    role: str


def memberships_of(person_id: UUID) -> list[Membership]:
    """The person's memberships in active tenants, oldest first: the first is the default acting profile."""
    with person_context(person_id):
        return list(
            Membership.objects.filter(person_id=person_id, tenant__state=TenantState.ACTIVE)
            .select_related("tenant", "profile")
            .order_by("created_at", "id")
        )


def acting_from(membership: Membership) -> Acting:
    return Acting(membership.person_id, membership.id, membership.tenant_id, membership.profile_id, membership.role)


def create_tenant(
    *, name: str, kind: str, owner_email: str, actor: str, grants_operator: bool = False
) -> tuple[Tenant, Profile, Invitation]:
    """Create an active tenant, its profile and an OWNER invitation. Only the operator may call this."""
    tenant_id = uuid4()
    with tenant_context(tenant_id):
        tenant = Tenant.objects.create(tenant_id=tenant_id, name=name)
        tenant.transition(TenantState.ACTIVE)
        tenant.save(update_fields=["state", "version"])
        profile = Profile.objects.create(tenant=tenant, kind=kind, name=name)
        invitation = Invitation.objects.create(
            tenant=tenant, profile=profile, email=owner_email.lower(), role=Role.OWNER, grants_operator=grants_operator
        )
        emit_audit(
            AuditEvent(
                action="tenant.created", result="success", actor=actor, tenant_id=tenant_id, profile_id=profile.id
            )
        )
    return tenant, profile, invitation


def has_pending_invitation(email: str) -> bool:
    with person_context(email=email):
        return Invitation.objects.filter(email=email, accepted_by=None, revoked_at=None).exists()


def accept_invitations(person: Person, email: str) -> int:
    """Turn every pending invitation to `email` (verified by Google) into a membership of `person`."""
    with person_context(email=email):
        pending = list(Invitation.objects.filter(email=email, accepted_by=None, revoked_at=None))
    accepted = 0
    for invitation in pending:
        with tenant_context(invitation.tenant_id):
            # Re-checked under the tenant: a revocation since the lookup wins.
            claimed = Invitation.objects.filter(id=invitation.id, accepted_by=None, revoked_at=None).update(
                accepted_by=person, accepted_at=timezone.now(), version=F("version") + 1
            )
            if not claimed:
                continue
            Membership.objects.get_or_create(
                person=person,
                profile_id=invitation.profile_id,
                defaults={"tenant_id": invitation.tenant_id, "role": invitation.role},
            )
            if invitation.grants_operator and not person.is_operator:
                person.is_operator = True
                person.save(update_fields=["is_operator"])
            emit_audit(
                AuditEvent(
                    action="membership.changed",
                    result="success",
                    actor=str(person.pk),
                    tenant_id=invitation.tenant_id,
                    profile_id=invitation.profile_id,
                    detail={"change": "joined", "role": invitation.role},
                )
            )
            accepted += 1
    return accepted
