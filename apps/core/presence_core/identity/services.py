"""Tenant creation, invitations and membership lookup (R0-004). Every query runs as the runtime role.

Tenant data is read only in `tenant_context()`; no tenant table has a cross-tenant policy. A person's tenants come
from pointers (`Person.tenant_ids`, `InvitedEmail`) and every row they lead to is re-read under that tenant's RLS.
"""

from dataclasses import dataclass
from uuid import UUID, uuid4

from allauth.usersessions.models import UserSession
from django.db import connection
from django.db.models import F, QuerySet
from django.utils import timezone

from presence_core.identity.audit import AuditEvent, emit_audit
from presence_core.identity.models import (
    OPERATOR_INVITATION_LIFETIME,
    Invitation,
    InvitedEmail,
    Membership,
    Person,
    Profile,
    Role,
    Tenant,
    TenantState,
)
from presence_core.tenancy import tenant_context


@dataclass(frozen=True)
class Acting:
    """The profile a request acts as. Every tenant-scoped action uses `tenant_id` from here, never from input."""

    person_id: UUID
    membership_id: UUID
    tenant_id: UUID
    profile_id: UUID
    role: str


def memberships_of(person: Person) -> list[Membership]:
    """The person's memberships in active tenants, oldest first: the first is the default acting profile."""
    found: list[Membership] = []
    for tenant_id in person.tenant_ids:
        with tenant_context(tenant_id):
            found += Membership.objects.filter(person_id=person.pk, tenant__state=TenantState.ACTIVE).select_related(
                "tenant", "profile"
            )
    return sorted(found, key=lambda m: (m.created_at, m.id))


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
        invitation = invite(tenant_id, profile.id, owner_email, Role.OWNER, grants_operator=grants_operator)
        emit_audit(
            AuditEvent(
                action="tenant.created", result="success", actor=actor, tenant_id=tenant_id, profile_id=profile.id
            )
        )
    return tenant, profile, invitation


def _lock_invited_email(email: str, tenant_id: UUID) -> None:
    """Serialize work on one address's invitations and pointer in one tenant until the transaction ends.

    Lock order everywhere: this, then memberships, then the invitation, then the person.
    """
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [f"{tenant_id}:{email.lower()}"])


def invite(tenant_id: UUID, profile_id: UUID, email: str, role: str, grants_operator: bool = False) -> Invitation:
    """Create a pending invitation; call inside tenant_context(tenant_id)."""
    email = email.lower()
    _lock_invited_email(email, tenant_id)
    invitation = Invitation(
        tenant_id=tenant_id, profile_id=profile_id, email=email, role=role, grants_operator=grants_operator
    )
    if grants_operator:
        invitation.expires_at = timezone.now() + OPERATOR_INVITATION_LIFETIME
    invitation.save()
    InvitedEmail.objects.get_or_create(email=email, tenant_ref=tenant_id)
    return invitation


def _pending(email: str) -> QuerySet[Invitation]:
    return Invitation.objects.filter(email=email, accepted_by=None, revoked_at=None, expires_at__gt=timezone.now())


def _invited_tenants(email: str) -> list[UUID]:
    return list(InvitedEmail.objects.filter(email=email).order_by("id").values_list("tenant_ref", flat=True))


def prune_invited_email(email: str, tenant_id: UUID) -> None:
    """Drop the pointer once nothing is pending for `email`; call inside tenant_context(tenant_id)."""
    _lock_invited_email(email, tenant_id)
    if not _pending(email).exists():  # accepted, revoked or expired: the pointer has nothing left to find
        InvitedEmail.objects.filter(email=email, tenant_ref=tenant_id).delete()


def end_person_sessions(person_id: UUID) -> bool:
    """Invalidate every session of the person, in every tenant, in the caller's transaction."""
    # The epoch is what invalidates: it also covers sessions allauth has no UserSession row for. The UPDATE holds
    # the person's row until commit, so a concurrent sign-in (on_login) runs wholly before or wholly after it.
    ended = Person.objects.filter(pk=person_id).update(session_epoch=F("session_epoch") + 1) == 1
    for session in UserSession.objects.filter(user_id=person_id):
        session.end()  # clean-up of the stored rows
    return ended


def has_pending_invitation(email: str) -> bool:
    for tenant_id in _invited_tenants(email):
        with tenant_context(tenant_id):
            _lock_invited_email(email, tenant_id)
            if _pending(email).exists():
                return True
            InvitedEmail.objects.filter(email=email, tenant_ref=tenant_id).delete()  # expired: nothing left to find
    return False


def accept_invitations(person: Person, email: str) -> int:
    """Turn every pending invitation to `email` (verified by Google) into a membership of `person`."""
    accepted = 0
    for tenant_id in _invited_tenants(email):
        with tenant_context(tenant_id):
            _lock_invited_email(email, tenant_id)
            for invitation in list(_pending(email)):
                # Claimed conditionally: a concurrent revocation or acceptance wins.
                claimed = (
                    _pending(email)
                    .filter(id=invitation.id)
                    .update(accepted_by=person, accepted_at=timezone.now(), version=F("version") + 1)
                )
                if not claimed:
                    continue
                membership, created = Membership.objects.get_or_create(
                    person=person,
                    profile_id=invitation.profile_id,
                    defaults={"tenant_id": tenant_id, "role": invitation.role},
                )
                if created:  # only the invitation that gave the membership may later take it away
                    Invitation.objects.filter(id=invitation.id).update(granted_membership=membership)
                # Lock and reload Person so concurrent acceptances never overwrite tenant_ids or is_operator.
                locked_person = Person.objects.select_for_update().get(pk=person.pk)
                if tenant_id not in locked_person.tenant_ids:
                    locked_person.tenant_ids.append(tenant_id)
                locked_person.is_operator = locked_person.is_operator or invitation.grants_operator
                locked_person.save(update_fields=["tenant_ids", "is_operator"])
                person.tenant_ids = list(locked_person.tenant_ids)
                person.is_operator = locked_person.is_operator
                emit_audit(
                    AuditEvent(
                        action="membership.changed",
                        result="success",
                        actor=f"user:{person.pk}",
                        tenant_id=tenant_id,
                        profile_id=invitation.profile_id,
                        detail={
                            "change": "joined" if created else "already_member",
                            "invitation_id": str(invitation.id),
                            "membership_id": str(membership.id),
                            "role": membership.role,  # the role held; a duplicate invitation does not change it
                        },
                    )
                )
                accepted += 1
            prune_invited_email(email, tenant_id)
    return accepted
