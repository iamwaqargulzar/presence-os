from typing import Any

from django.contrib.auth.signals import user_logged_in, user_logged_out
from django.dispatch import receiver
from django.http import HttpRequest

from presence_core.identity.audit import AuditEvent, emit_audit
from presence_core.identity.models import Person
from presence_core.identity.services import memberships_of

ACTING_SESSION_KEY = "presence_acting_membership"


@receiver(user_logged_in)
def on_login(sender: Any, request: HttpRequest, user: Person, **kwargs: Any) -> None:
    memberships = memberships_of(user.pk)
    default = memberships[0] if memberships else None
    request.session[ACTING_SESSION_KEY] = str(default.id) if default else ""
    emit_audit(
        AuditEvent(
            action="auth.login",
            result="success",
            actor=str(user.pk),
            tenant_id=default.tenant_id if default else None,
            profile_id=default.profile_id if default else None,
        )
    )


@receiver(user_logged_out)
def on_logout(sender: Any, request: HttpRequest, user: Person | None, **kwargs: Any) -> None:
    if user is not None:
        emit_audit(AuditEvent(action="auth.logout", result="success", actor=str(user.pk)))
