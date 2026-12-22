"""Google sign-in by invitation only (R0-004, ADR-0039).

A Google account is a Person by its subject (SocialAccount.uid), never by email, so a recycled address on a new
Google account inherits nothing. A new subject gets in only with a pending invitation to its verified email; a
denial creates no person, account, email or session row.
"""

from typing import Any, NoReturn

from allauth.core.exceptions import ImmediateHttpResponse
from allauth.core.internal import ratelimit
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from allauth.socialaccount.models import SocialLogin
from allauth.socialaccount.providers.base.constants import AuthError, AuthProcess
from django.db import transaction
from django.http import HttpRequest, JsonResponse

from presence_core.identity.audit import AuditEvent, emit_audit
from presence_core.identity.models import Person
from presence_core.identity.services import accept_invitations, has_pending_invitation, memberships_of


def verified_email(sociallogin: SocialLogin) -> str:
    claims = sociallogin.account.extra_data
    email = str(claims.get("email") or "").strip().lower()
    return email if claims.get("email_verified") is True else ""


def deny(request: HttpRequest, reason: str, actor: str = "anonymous", status: int = 403) -> NoReturn:
    with transaction.atomic():  # closed before the raise, which would otherwise roll both back
        request.session.flush()
        emit_audit(AuditEvent(action="auth.login_failed", result="denied", actor=actor, detail={"reason": reason}))
    raise ImmediateHttpResponse(JsonResponse({"error": "sign_in_denied"}, status=status))


def consume_sign_in_attempt(request: HttpRequest) -> bool:
    # The Google callback is a GET, which allauth's public ratelimit.consume never counts; limit_get counts it.
    # shortcut: internal allauth API, pinned at 65.22.1; recheck on every allauth upgrade.
    return ratelimit.consume(request, app="allauth.account", action="login", limit_get=True) is not None


class InvitationOnlyAdapter(DefaultSocialAccountAdapter):
    def pre_social_login(self, request: HttpRequest, sociallogin: SocialLogin) -> None:
        if not consume_sign_in_attempt(request):
            deny(request, "rate_limited", status=429)
        if sociallogin.state.get("process") != AuthProcess.LOGIN:
            deny(request, "connect_disabled")  # one Google subject per person (ADR-0039); no linking or redirect flow
        email = verified_email(sociallogin)
        if sociallogin.is_existing:
            person: Person = sociallogin.user
            if not person.is_active:
                deny(request, "inactive", actor=f"user:{person.pk}")
            if email:
                accept_invitations(person, email)
            if not person.is_operator and not memberships_of(person):
                deny(request, "no_access", actor=f"user:{person.pk}")
        elif not email or not has_pending_invitation(email):
            deny(request, "not_invited")
        sociallogin.email_addresses = []  # allauth keeps no email table; see settings

    def populate_user(self, request: HttpRequest, sociallogin: SocialLogin, data: dict[str, Any]) -> Person:
        person: Person = super().populate_user(request, sociallogin, data)
        person.email = verified_email(sociallogin)
        person.display_name = " ".join(filter(None, [data.get("first_name"), data.get("last_name")]))[:200]
        return person

    def save_user(self, request: HttpRequest, sociallogin: SocialLogin, form: Any = None) -> Person:
        # One transaction: if the invitation was revoked since pre_social_login, the new person and social account
        # are rolled back and nothing is left behind.
        with transaction.atomic():
            person: Person = super().save_user(request, sociallogin, form)
            accepted = accept_invitations(person, verified_email(sociallogin))
            if not accepted:
                transaction.set_rollback(True)
        if not accepted:
            deny(request, "not_invited")  # outside the rollback, so the session flush sticks
        return person

    def on_authentication_error(
        self,
        request: HttpRequest,
        provider: Any,
        error: Any = None,
        exception: Any = None,
        extra_context: Any = None,
    ) -> None:
        consume_sign_in_attempt(request)
        # Provider-supplied text never reaches the audit stream; only allauth's own error codes do.
        code = error if error in (AuthError.UNKNOWN, AuthError.CANCELLED, AuthError.DENIED) else "other"
        with transaction.atomic():
            emit_audit(
                AuditEvent(action="auth.login_failed", result="failure", actor="anonymous", detail={"error": code})
            )
