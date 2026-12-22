from typing import Any

from django.contrib.auth.signals import user_logged_in, user_logged_out
from django.db import transaction
from django.dispatch import receiver
from django.http import HttpRequest

from presence_core.identity.audit import AuditEvent, emit_audit
from presence_core.identity.models import Person
from presence_core.identity.services import memberships_of
from presence_core.tenancy import tenant_context

ACTING_SESSION_KEY = "presence_acting_membership"
SESSION_EPOCH_KEY = "presence_session_epoch"


@receiver(user_logged_in)
def on_login(sender: Any, request: HttpRequest, user: Person, **kwargs: Any) -> None:
    memberships = memberships_of(user)
    default = memberships[0] if memberships else None
    # One transaction: the signed-in session is stored only together with its audit row.
    with tenant_context(default.tenant_id) if default else transaction.atomic():
        # Locked, so a revocation in progress commits first and this session gets the new epoch, or it waits for
        # this login and then invalidates it.
        epoch = Person.objects.select_for_update().values_list("session_epoch", flat=True).get(pk=user.pk)
        request.session[ACTING_SESSION_KEY] = str(default.id) if default else ""
        request.session[SESSION_EPOCH_KEY] = epoch
        request.session.save()
        emit_audit(
            AuditEvent(
                action="auth.login",
                result="success",
                actor=f"user:{user.pk}",
                tenant_id=default.tenant_id if default else None,
                profile_id=default.profile_id if default else None,
            )
        )


@receiver(user_logged_out)
def on_logout(sender: Any, request: HttpRequest, user: Person | None, **kwargs: Any) -> None:
    if user is not None:
        with transaction.atomic():
            emit_audit(AuditEvent(action="auth.logout", result="success", actor=f"user:{user.pk}"))
