"""Identity JSON endpoints (R0-004). Tenant-scoped actions use the acting profile, never a tenant from input."""

import json
from collections.abc import Callable
from functools import wraps
from typing import Any
from uuid import UUID

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import F
from django.http import HttpRequest, JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_POST, require_safe

from presence_core.identity.audit import AuditEvent, emit_audit
from presence_core.identity.models import MANAGING_ROLES, Invitation, Membership, ProfileKind, Role
from presence_core.identity.services import Acting, acting_from, create_tenant, memberships_of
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
    actor = str(request.user.pk)
    if membership is None:
        emit_audit(AuditEvent(action="auth.profile_switch", result="denied", actor=actor))
        return _error("forbidden", 403)
    request.session[ACTING_SESSION_KEY] = str(membership.id)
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
    tenant, profile, invitation = create_tenant(name=name, kind=kind, owner_email=email, actor=str(request.user.pk))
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
    if role not in Role.values or (role == Role.OWNER and acting.role != Role.OWNER):
        return _error("invalid_role", 400)
    with tenant_context(acting.tenant_id):
        invitation = invite_person(acting.tenant_id, acting.profile_id, email, role)
        _audit_membership(acting, "invited", role=role)
    return JsonResponse(
        {"invitation_id": str(invitation.id), "version": invitation.version, "expires_at": invitation.expires_at},
        status=201,
    )


def _version(request: HttpRequest) -> int | None:
    version = _body(request).get("version")
    return version if isinstance(version, int) and not isinstance(version, bool) else None


@require_POST
@managing
def revoke_invitation(request: HttpRequest, acting: Acting, invitation_id: UUID) -> JsonResponse:
    version = _version(request)
    if version is None:
        return _error("version_required", 400)
    with tenant_context(acting.tenant_id):
        pending = Invitation.objects.filter(
            id=invitation_id, profile_id=acting.profile_id, accepted_by=None, revoked_at=None
        )
        if not pending.exists():
            return _error("not_found", 404)
        if not pending.filter(version=version).update(revoked_at=timezone.now(), version=F("version") + 1):
            return _error("version_conflict", 409)
        _audit_membership(acting, "invitation_revoked")
    return JsonResponse({"revoked": True})


@require_POST
@managing
def remove_membership(request: HttpRequest, acting: Acting, membership_id: UUID) -> JsonResponse:
    version = _version(request)
    if version is None:
        return _error("version_required", 400)
    with tenant_context(acting.tenant_id):
        target = Membership.objects.filter(id=membership_id, profile_id=acting.profile_id)
        found = target.first()
        if found is None:
            return _error("not_found", 404)
        if found.role == Role.OWNER:
            if acting.role != Role.OWNER:
                return _error("forbidden", 403)
            # Locked so two concurrent removals cannot both pass; a profile always keeps an owner.
            owners = Membership.objects.select_for_update().filter(profile_id=acting.profile_id, role=Role.OWNER)
            if len(owners) <= 1:
                return _error("last_owner", 409)
        if not target.filter(version=version).delete()[0]:
            return _error("version_conflict", 409)
        _audit_membership(acting, "removed", role=found.role)
    # The removed person's next request re-reads memberships (ActingContextMiddleware) and loses this profile.
    return JsonResponse({"removed": True})


def _audit_membership(acting: Acting, change: str, **detail: str) -> None:
    emit_audit(
        AuditEvent(
            action="membership.changed",
            result="success",
            actor=str(acting.person_id),
            tenant_id=acting.tenant_id,
            profile_id=acting.profile_id,
            detail={"change": change, **detail},
        )
    )
