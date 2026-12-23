"""Identity JSON endpoints (R0-004). Tenant-scoped actions use the acting profile, never a tenant from input."""

import json
from collections.abc import Callable
from functools import wraps
from typing import Any
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.http import HttpRequest, JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_POST, require_safe

from presence_core.identity.audit import AuditEvent, emit_audit
from presence_core.identity.models import MANAGING_ROLES, Invitation, Membership, ProfileKind, Role
from presence_core.identity.services import (
    Acting,
    _lock_invited_email,
    acting_from,
    create_tenant,
    end_person_sessions,
    memberships_of,
    prune_invited_email,
)
from presence_core.identity.services import invite as invite_person
from presence_core.identity.signals import ACTING_SESSION_KEY
from presence_core.tenancy import tenant_context

View = Callable[..., JsonResponse]


def _error(code: str, status: int) -> JsonResponse:
    return JsonResponse({"error": code}, status=status)


def signed_in(view: View) -> View:
    @wraps(view)
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> JsonResponse:
        if not request.user.is_authenticated:
            return _error("not_signed_in", 401)
        return view(request, *args, **kwargs)

    return wrapper


def managing(view: View) -> View:
    """Only an OWNER or ADMIN of the acting tenant. The operator flag alone grants nothing here."""

    @wraps(view)
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> JsonResponse:
        acting: Acting | None = request.acting  # type: ignore[attr-defined]
        if acting is None or acting.role not in MANAGING_ROLES:
            return _error("forbidden", 403)
        return view(request, acting, *args, **kwargs)

    return signed_in(wrapper)


def _body(request: HttpRequest) -> dict[str, Any]:
    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _context_json(acting: Acting | None) -> dict[str, Any]:
    if acting is None:
        return {"acting": None}
    return {
        "acting": {
            "membership_id": str(acting.membership_id),
            "tenant_id": str(acting.tenant_id),
            "profile_id": str(acting.profile_id),
            "role": acting.role,
        }
    }


@require_safe
@signed_in
def me(request: HttpRequest) -> JsonResponse:
    person = request.user
    return JsonResponse(
        {
            "id": str(person.pk),
            "display_name": person.display_name,  # type: ignore[union-attr]
            "email": person.email,  # type: ignore[union-attr]
            "is_operator": person.is_operator,  # type: ignore[union-attr]
        }
    )


@require_safe
@signed_in
def profiles(request: HttpRequest) -> JsonResponse:
    acting: Acting | None = request.acting  # type: ignore[attr-defined]
    return JsonResponse(
        {
            "profiles": [
                {
                    "membership_id": str(m.id),
                    "tenant_id": str(m.tenant_id),
                    "tenant_name": m.tenant.name,
                    "profile_id": str(m.profile_id),
                    "profile_name": m.profile.name,
                    "kind": m.profile.kind,
                    "role": m.role,
                    "acting": acting is not None and acting.membership_id == m.id,
                }
                for m in memberships_of(request.user)  # type: ignore[arg-type]
            ]
        }
    )


@require_safe
@signed_in
def context(request: HttpRequest) -> JsonResponse:
    return JsonResponse(_context_json(request.acting))  # type: ignore[attr-defined]


@require_POST
@signed_in
def switch_profile(request: HttpRequest) -> JsonResponse:
    wanted = str(_body(request).get("membership_id", ""))
    membership = next((m for m in memberships_of(request.user) if str(m.id) == wanted), None)  # type: ignore[arg-type]
    actor = f"user:{request.user.pk}"
    if membership is None:
        with transaction.atomic():
            emit_audit(AuditEvent(action="auth.profile_switch", result="denied", actor=actor))
        return _error("forbidden", 403)
    with tenant_context(membership.tenant_id):
        # Saved here, not by SessionMiddleware later: the switch and its audit row commit together or not at all.
        request.session[ACTING_SESSION_KEY] = str(membership.id)
        request.session.save()
        if request.COOKIES.get(settings.SESSION_COOKIE_NAME) == request.session.session_key:
            # Clear modified so a delayed response cannot re-save stale session state over a newer switch.
            request.session.modified = False
        emit_audit(
            AuditEvent(
                action="auth.profile_switch",
                result="success",
                actor=actor,
                tenant_id=membership.tenant_id,
                profile_id=membership.profile_id,
            )
        )
    return JsonResponse(_context_json(acting_from(membership)))


@require_POST
@signed_in
def tenants(request: HttpRequest) -> JsonResponse:
    if not request.user.is_operator:  # type: ignore[union-attr]
        return _error("forbidden", 403)
    data = _body(request)
    name, kind, email = str(data.get("name", "")).strip(), data.get("kind"), str(data.get("owner_email", "")).strip()
    try:
        validate_email(email)
    except ValidationError:
        return _error("invalid_owner_email", 400)
    if not name or len(name) > 200 or kind not in ProfileKind.values:
        return _error("invalid_tenant", 400)
    tenant, profile, invitation = create_tenant(
        name=name, kind=kind, owner_email=email, actor=f"user:{request.user.pk}"
    )
    return JsonResponse(
        {"tenant_id": str(tenant.tenant_id), "profile_id": str(profile.id), "invitation_id": str(invitation.id)},
        status=201,
    )


@require_POST
@managing
def invite(request: HttpRequest, acting: Acting) -> JsonResponse:
    data = _body(request)
    email, role = str(data.get("email", "")).strip().lower(), data.get("role")
    try:
        validate_email(email)
    except ValidationError:
        return _error("invalid_email", 400)
    if role not in Role.values:
        return _error("invalid_role", 400)
    with tenant_context(acting.tenant_id):
        _lock_invited_email(email, acting.tenant_id)  # before the memberships: the lock order in services.py
        caller = _managing_caller(acting, _locked_members(acting))
        if caller is None:
            return _error("forbidden", 403)
        if role == Role.OWNER and caller.role != Role.OWNER:
            return _error("invalid_role", 400)
        invitation = invite_person(acting.tenant_id, acting.profile_id, email, role)
        _audit_membership(acting, "invited", invitation_id=str(invitation.id), role=role)
    return JsonResponse(
        {"invitation_id": str(invitation.id), "version": invitation.version, "expires_at": invitation.expires_at},
        status=201,
    )


def _version(request: HttpRequest) -> int | None:
    version = _body(request).get("version")
    return version if isinstance(version, int) and not isinstance(version, bool) else None


def _locked_members(acting: Acting) -> list[Membership]:
    """The acting profile's memberships, locked in one order so concurrent removals neither both pass nor deadlock."""
    return list(Membership.objects.select_for_update().filter(profile_id=acting.profile_id).order_by("id"))


def _managing_caller(acting: Acting, members: list[Membership]) -> Membership | None:
    """The caller's membership among the locked `members`; None if it was removed or demoted since `acting` was read."""
    return next(
        (
            m
            for m in members
            if m.id == acting.membership_id and m.person_id == acting.person_id and m.role in MANAGING_ROLES
        ),
        None,
    )


def _removal_refusal(caller: Membership, found: Membership, members: list[Membership]) -> JsonResponse | None:
    """Only an owner removes an owner, and a profile always keeps one."""
    if found.role != Role.OWNER:
        return None
    if caller.role != Role.OWNER:
        return _error("forbidden", 403)
    if sum(m.role == Role.OWNER for m in members) <= 1:
        return _error("last_owner", 409)
    return None


@require_POST
@managing
def revoke_invitation(request: HttpRequest, acting: Acting, invitation_id: UUID) -> JsonResponse:
    """Revoke a pending invitation, or an accepted one together with the membership it gave (E-073).

    An accepted invitation whose membership is already gone, or that never gave one, is only marked revoked: a
    membership the person has from another invitation is left alone.
    """
    version = _version(request)
    if version is None:
        return _error("version_required", 400)
    self_removed = False
    with tenant_context(acting.tenant_id):
        # An invitation's address never changes, so it can be read unlocked to take the locks in the usual order.
        email = Invitation.objects.filter(id=invitation_id).values_list("email", flat=True).first()
        if email is not None:
            _lock_invited_email(email, acting.tenant_id)
        members = _locked_members(acting)
        caller = _managing_caller(acting, members)
        if caller is None:
            return _error("forbidden", 403)
        found = (
            Invitation.objects.select_for_update()
            .filter(id=invitation_id, profile_id=acting.profile_id, revoked_at=None)
            .first()
        )
        if found is None:
            return _error("not_found", 404)
        accepted = found.accepted_by_id is not None
        # Operator privilege is the platform's: no tenant role takes it away, and only an operator withdraws an offer.
        if found.grants_operator and (accepted or not request.user.is_operator):  # type: ignore[union-attr]
            return _error("forbidden", 403)
        if found.role == Role.OWNER and caller.role != Role.OWNER:
            return _error("forbidden", 403)
        if found.version != version:
            return _error("version_conflict", 409)
        detail: dict[str, str | bool] = {"membership_removed": False, "logins_invalidated": False}
        if found.granted_membership_id is not None:
            # Always among `members`: same profile, and no acceptance can commit while we hold the address lock.
            granted = next(m for m in members if m.id == found.granted_membership_id)
            refusal = _removal_refusal(caller, granted, members)
            if refusal is not None:
                return refusal
            self_removed = granted.person_id == acting.person_id
            granted.delete()
            detail = {
                "membership_id": str(found.granted_membership_id),
                "membership_removed": True,
                "logins_invalidated": end_person_sessions(granted.person_id),
            }
        found.revoked_at = timezone.now()
        found.version += 1  # the row is locked
        found.save(update_fields=["revoked_at", "version"])
        prune_invited_email(found.email, acting.tenant_id)
        _audit_membership(acting, "invitation_revoked", invitation_id=str(found.id), role=found.role, **detail)
    if self_removed:
        _forget_own_session(request)
    return JsonResponse({"revoked": True})


@require_POST
@managing
def remove_membership(request: HttpRequest, acting: Acting, membership_id: UUID) -> JsonResponse:
    version = _version(request)
    if version is None:
        return _error("version_required", 400)
    with tenant_context(acting.tenant_id):
        members = _locked_members(acting)
        caller = _managing_caller(acting, members)
        if caller is None:
            return _error("forbidden", 403)
        found = next((m for m in members if m.id == membership_id), None)
        if found is None:
            return _error("not_found", 404)
        refusal = _removal_refusal(caller, found, members)
        if refusal is not None:
            return refusal
        if found.version != version:
            return _error("version_conflict", 409)
        found.delete()
        _audit_membership(
            acting,
            "removed",
            membership_id=str(membership_id),
            role=found.role,
            membership_removed=True,
            logins_invalidated=end_person_sessions(found.person_id),
        )
    if found.person_id == acting.person_id:
        _forget_own_session(request)
    return JsonResponse({"removed": True})


def _forget_own_session(request: HttpRequest) -> None:
    """After the caller ended their own sessions: drop this one too, or SessionMiddleware may fail to save it.

    Call after the commit: a rolled-back removal must leave the caller signed in.
    """
    request.session.flush()


def _audit_membership(acting: Acting, change: str, **detail: str | bool) -> None:
    # Never name a key "...session...": the ledger redacts its value.
    emit_audit(
        AuditEvent(
            action="membership.changed",
            result="success",
            actor=f"user:{acting.person_id}",
            tenant_id=acting.tenant_id,
            profile_id=acting.profile_id,
            detail={"change": change, **detail},
        )
    )
