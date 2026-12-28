"""One-use reauthentication grants and explicit confirmation for operator mutations (E-093)."""

import hashlib
import hmac
import json
import os
import re
import secrets
import time
import uuid
from collections.abc import Mapping, Sequence
from typing import Any, Literal, Never
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.sessions.models import Session
from django.db import transaction
from django.http import HttpRequest
from django.utils import timezone
from django.utils.crypto import salted_hmac

from presence_core.audit import AuditEvent, append_audit

AUTH_TIME_SESSION_KEY = "presence_auth_time"
STEP_UP_PENDING_SESSION_KEY = "presence_step_up_pending"
STEP_UP_GRANT_SESSION_KEY = "presence_step_up_grant"
SOCIALLOGIN_REQUEST_KEY = "presence_sociallogin"
DEFAULT_STEP_UP_MAX_AGE_SECONDS = 120
MAX_PENDING_STEP_UP_AGE_SECONDS = 120
MIN_STEP_UP_MAX_AGE_SECONDS = 1
MAX_STEP_UP_MAX_AGE_SECONDS = 300
MAX_AUTH_CLOCK_SKEW_SECONDS = 30
MAX_PENDING_STEP_UPS = 8
DEFAULT_GATE_POLICY_ID = "r0-default"
OIDC_PROVIDER = "google"
CHALLENGE_NEXT_PREFIX = "/?step_up_challenge="
# allauth forwards these to Google. The browser can strip them, so auth_time is checked on return.
# Google's OIDC documentation lists only none, consent and select_account for `prompt`, and says auth_time emission is
# configurable. Reauthentication with prompt=login, max_age=0 and an essential auth_time MUST therefore be verified
# in the live R0-010 OAuth drill. Until then, and if Google ignores them, an absent or stale auth_time fails closed.
_GOOGLE_STEP_UP_PARAMS = urlencode(
    {
        "prompt": "login",
        "max_age": "0",
        "claims": '{"id_token":{"auth_time":{"essential":true}}}',
    }
)


type Action = Literal["submit", "cancel", "resume"]


class StepUpError(Exception):
    def __init__(
        self, code: Literal["step_up_required", "confirmation_required", "step_up_requires_autocommit"]
    ) -> None:
        super().__init__(code)
        self.code = code


def max_age_seconds() -> int:
    value = getattr(settings, "PRESENCE_STEP_UP_MAX_AGE_SECONDS", None)
    if value is None:
        value = os.environ.get("PRESENCE_STEP_UP_MAX_AGE_SECONDS")
        if not value:
            return DEFAULT_STEP_UP_MAX_AGE_SECONDS
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        try:
            value = int(value)
        except ValueError as exc:
            raise StepUpError("step_up_required") from exc
    if type(value) is not int or not MIN_STEP_UP_MAX_AGE_SECONDS <= value <= MAX_STEP_UP_MAX_AGE_SECONDS:
        raise StepUpError("step_up_required")
    return value


def action_contract_sha256(
    action: Action,
    *,
    task_id: str | None = None,
    run_id: uuid.UUID | str | None = None,
    execution_profile_id: str | None = None,
    gate_policy_id: str = DEFAULT_GATE_POLICY_ID,
    allowed_paths: Sequence[str] = (),
) -> str:
    contract: dict[str, Any] = {"action": action}
    if action == "submit":
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("submit requires a task")
        if not isinstance(execution_profile_id, str) or not execution_profile_id.strip():
            raise ValueError("submit requires an execution profile")
        contract.update(
            task_id=task_id,
            execution_profile_id=execution_profile_id,
            gate_policy_id=gate_policy_id,
            allowed_paths=list(allowed_paths),
        )
    elif action in ("cancel", "resume") and run_id is not None:
        contract["run_id"] = str(uuid.UUID(str(run_id)))
        if action == "resume":
            contract["execution_profile_id"] = execution_profile_id or ""
    else:
        raise ValueError("cancel and resume require a run")
    raw = json.dumps(contract, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode()).hexdigest()


def expected_confirmation(
    action: Action,
    *,
    task_id: str | None = None,
    run_id: uuid.UUID | str | None = None,
    execution_profile_id: str | None = None,
    gate_policy_id: str = DEFAULT_GATE_POLICY_ID,
    allowed_paths: Sequence[str] = (),
) -> str:
    digest = action_contract_sha256(
        action,
        task_id=task_id,
        run_id=run_id,
        execution_profile_id=execution_profile_id,
        gate_policy_id=gate_policy_id,
        allowed_paths=allowed_paths,
    )
    if action == "submit":
        return f"submit:{task_id}:{execution_profile_id}:{digest[:12]}"
    canonical = uuid.UUID(str(run_id))
    return f"cancel:{canonical}" if action == "cancel" else f"resume:{canonical}:{digest[:12]}"


def reauth_url(challenge_id: str) -> str:
    """Start a Google login for one challenge. allauth keeps `next` in the session under its OAuth state nonce."""
    query = {"auth_params": _GOOGLE_STEP_UP_PARAMS, "next": CHALLENGE_NEXT_PREFIX + challenge_id}
    return "/accounts/google/login/?" + urlencode(query)


def _intents(value: object) -> dict[str, dict[str, Any]]:
    return {k: v for k, v in value.items() if isinstance(v, dict)} if isinstance(value, dict) else {}


def _fresh_intent(intent: dict[str, Any], current: float) -> bool:
    created = intent.get("created_at")
    return (
        type(created) is int
        and current - MAX_PENDING_STEP_UP_AGE_SECONDS <= created <= current + MAX_AUTH_CLOCK_SKEW_SECONDS
    )


def begin_step_up(
    request: HttpRequest, *, user_id: Any, action: Action, target: str, contract_sha256: str, now: float | None = None
) -> str:
    """Record a pending intent and return its challenge ID, which one OAuth flow must carry."""
    current = int(time.time() if now is None else now)
    pending = _intents(request.session.get(STEP_UP_PENDING_SESSION_KEY))
    live = [(k, v) for k, v in pending.items() if _fresh_intent(v, current)]
    challenge_id = secrets.token_urlsafe(18)
    request.session.pop(STEP_UP_GRANT_SESSION_KEY, None)
    request.session[STEP_UP_PENDING_SESSION_KEY] = {
        **dict(live[-(MAX_PENDING_STEP_UPS - 1) :]),
        challenge_id: {
            "user_id": str(user_id),
            "action": action,
            "target": target,
            "contract_sha256": contract_sha256,
            "created_at": current,
        },
    }
    return challenge_id


def preserve_pending_intent(sender: Any, request: HttpRequest, sociallogin: Any, **kwargs: Any) -> None:
    """Allauth logs out an already signed-in user before login. Bridge the pending intents over that logout.

    Django's user_logged_in, which record_auth_time receives, does not carry the sociallogin, so bridge that too.
    """
    request.__dict__[SOCIALLOGIN_REQUEST_KEY] = sociallogin
    pending = request.session.pop(STEP_UP_PENDING_SESSION_KEY, None)
    if pending and request.user.is_authenticated and request.user == sociallogin.user:
        request.__dict__[STEP_UP_PENDING_SESSION_KEY] = pending


def _state_challenge(sociallogin: Any) -> str | None:
    """The challenge bound to this OAuth state. Never read it from the callback's own query string."""
    state = getattr(sociallogin, "state", None)
    target = state.get("next") if isinstance(state, Mapping) else None
    if not isinstance(target, str) or not target.startswith(CHALLENGE_NEXT_PREFIX):
        return None
    return target.removeprefix(CHALLENGE_NEXT_PREFIX)


def _valid_binding(value: dict[str, Any]) -> bool:
    target = value.get("target")
    digest = value.get("contract_sha256")
    return (
        value.get("action") in ("submit", "cancel", "resume")
        and isinstance(target, str)
        and bool(target.strip())
        and target.isprintable()
        and isinstance(digest, str)
        and re.fullmatch(r"[0-9a-f]{64}", digest) is not None
    )


def _check_oidc_auth_time(auth_time: object, *, created: int, current: int) -> int | str:
    """Return the valid auth_time, or the audit decision that refuses it."""
    if auth_time is None:
        return "missing_oidc_auth_time"
    if type(auth_time) is not int or auth_time <= 0:
        return "invalid_oidc_auth_time"
    if auth_time < created - MAX_AUTH_CLOCK_SKEW_SECONDS:
        return "stale_oidc_auth_time"
    if auth_time > current + MAX_AUTH_CLOCK_SKEW_SECONDS:
        return "future_oidc_auth_time"
    return auth_time


def record_auth_time(sender: Any, request: HttpRequest | None, user: Any, **kwargs: Any) -> None:
    """Grant the one intent this Google sign-in was started for. Any other login grants nothing."""
    if request is None or (session := getattr(request, "session", None)) is None:
        return
    current = int(time.time())
    session[AUTH_TIME_SESSION_KEY] = current
    session.pop(STEP_UP_GRANT_SESSION_KEY, None)
    bridged = request.__dict__.pop(STEP_UP_PENDING_SESSION_KEY, None)
    pending = _intents(session.pop(STEP_UP_PENDING_SESSION_KEY, None) or bridged)
    bridged_login = request.__dict__.pop(SOCIALLOGIN_REQUEST_KEY, None)
    sociallogin = kwargs.get("sociallogin") or bridged_login
    if getattr(user, "pk", None) is None:
        return
    user_id = str(user.pk)

    def deny(decision: str, intent: dict[str, Any] | None = None) -> None:
        known = intent if intent is not None and _valid_binding(intent) else {}
        record_step_up_audit(
            actor=f"{'operator' if getattr(user, 'is_operator', False) else 'person'}:{user_id}",
            action=known.get("action", "unknown"),
            result="denied",
            target=known.get("target", "devctl:step-up"),
            decision=decision,
            detail={"contract_sha256": known["contract_sha256"]} if known else None,
            durable=False,  # login may already be inside a transaction, where a durable block raises
        )

    account = getattr(sociallogin, "account", None)
    if getattr(account, "provider", None) != OIDC_PROVIDER:
        for abandoned in pending.values():
            deny("missing_oidc_evidence", abandoned)
        return
    challenge = _state_challenge(sociallogin)
    intent = pending.pop(challenge, None) if challenge is not None else None
    if pending:  # other tabs' flows are still running
        session[STEP_UP_PENDING_SESSION_KEY] = pending
    if intent is None:
        if challenge is not None or pending:  # an ordinary sign-in is not a refused step-up
            deny("missing_challenge" if challenge is None else "unknown_challenge")
        return
    if not _valid_binding(intent) or intent.get("user_id") != user_id:
        return deny("invalid_intent", intent)
    if not _fresh_intent(intent, current):
        return deny("expired_challenge", intent)
    extra = getattr(account, "extra_data", None)
    claim = extra.get("auth_time") if isinstance(extra, Mapping) else None
    auth_time = _check_oidc_auth_time(claim, created=intent["created_at"], current=current)
    if isinstance(auth_time, str):
        return deny(auth_time, intent)
    try:
        age = max_age_seconds()
    except StepUpError:
        return deny("step_up_misconfigured", intent)
    if hasattr(session, "cycle_key") and getattr(session, "session_key", None):
        session.cycle_key()
    session[STEP_UP_GRANT_SESSION_KEY] = {
        "grant_id": secrets.token_hex(16),
        "user_id": user_id,
        "action": intent["action"],
        "target": intent["target"],
        "contract_sha256": intent["contract_sha256"],
        "issued_at": current,
        "expires_at": current + age,
        "oidc_provider": OIDC_PROVIDER,
        "oidc_auth_time": auth_time,
    }


def _event(
    *,
    actor: str,
    action: str,
    result: Literal["success", "denied"],
    target: str,
    decision: str,
    detail: Mapping[str, Any] | None,
) -> AuditEvent:
    metadata = dict(detail or {})
    for field in ("confirm", "expected_confirm", "provided_confirm"):
        metadata.pop(field, None)
    return AuditEvent(
        action="devctl.step_up",
        result=result,
        actor=actor,
        authority_source="session",
        target=target,
        policy_decision=decision,
        detail={**metadata, "control_action": action},
    )


def record_step_up_audit(
    *,
    actor: str,
    action: str,
    result: Literal["success", "denied"],
    target: str,
    decision: str,
    detail: Mapping[str, Any] | None = None,
    durable: bool = True,
) -> None:
    """Commits on return, unless durable=False and the caller holds a transaction: then it commits with that."""
    if durable and not transaction.get_autocommit():
        raise StepUpError("step_up_requires_autocommit")
    with transaction.atomic(durable=durable):
        append_audit(_event(actor=actor, action=action, result=result, target=target, decision=decision, detail=detail))


def _usable(grant: dict[str, Any], current: float, max_age: int) -> bool:
    """Unexpired, and backed by a Google sign-in that was fresh when the grant was issued."""
    issued, expires, auth_time = grant.get("issued_at"), grant.get("expires_at"), grant.get("oidc_auth_time")
    oldest_auth = MAX_PENDING_STEP_UP_AGE_SECONDS + MAX_AUTH_CLOCK_SKEW_SECONDS
    return (
        type(issued) is int
        and type(expires) is int
        and 0 < expires - issued <= max_age
        and 0 < issued <= current + MAX_AUTH_CLOCK_SKEW_SECONDS
        and current < expires
        and grant.get("oidc_provider") == OIDC_PROVIDER
        and type(auth_time) is int
        and 0 < auth_time
        and issued - oldest_auth <= auth_time <= issued + MAX_AUTH_CLOCK_SKEW_SECONDS
    )


def check_step_up_present(
    request: HttpRequest, *, actor: str, user_id: Any, action: Action, target: str, now: float | None = None
) -> dict[str, Any]:
    try:
        max_age = max_age_seconds()
    except StepUpError:
        record_step_up_audit(
            actor=actor, action=action, result="denied", target=target, decision="step_up_misconfigured"
        )
        raise
    session = getattr(request, "session", None)
    grant = session.get(STEP_UP_GRANT_SESSION_KEY) if session is not None else None
    if (
        isinstance(grant, dict)
        and _valid_binding(grant)
        and grant.get("user_id") == str(user_id)
        and grant["action"] == action
        and isinstance(grant.get("grant_id"), str)
        and re.fullmatch(r"[0-9a-f]{32}", grant["grant_id"])
        and _usable(grant, time.time() if now is None else now, max_age)
    ):
        return grant
    record_step_up_audit(
        actor=actor,
        action=action,
        result="denied",
        target=target,
        decision="grant_missing" if grant is None else "grant_invalid",
    )
    raise StepUpError("step_up_required")


def verify_and_consume_step_up(
    request: HttpRequest,
    *,
    actor: str,
    user_id: Any,
    action: Action,
    target: str,
    contract_sha256: str,
    expected_confirm: str,
    provided_confirm: str | None,
    audit_detail: Mapping[str, Any] | None = None,
    now: float | None = None,
) -> str:
    grant = check_step_up_present(request, actor=actor, user_id=user_id, action=action, target=target, now=now)
    grant_id: str = grant["grant_id"]
    detail = {
        **(audit_detail or {}),
        "contract_sha256": contract_sha256,
        "grant_id": grant_id,
        "oidc_auth_time": grant["oidc_auth_time"],
    }

    def deny(decision: str, *, confirmation: bool = False) -> Never:
        record_step_up_audit(
            actor=actor, action=action, result="denied", target=target, decision=decision, detail=detail
        )
        raise StepUpError("confirmation_required" if confirmation else "step_up_required")

    if grant["target"] != target or not hmac.compare_digest(
        grant["contract_sha256"].encode(), contract_sha256.encode()
    ):
        deny("grant_mismatch")
    if not isinstance(provided_confirm, str) or not hmac.compare_digest(
        provided_confirm.encode(), expected_confirm.encode()
    ):
        deny("confirmation_missing" if provided_confirm is None else "confirmation_mismatch", confirmation=True)

    session = request.session
    session_key = getattr(session, "session_key", None)
    if not session_key:
        # Audit durably before popping the grant so disabled autocommit fails closed before consumption.
        record_step_up_audit(
            actor=actor, action=action, result="success", target=target, decision="step_up_verified", detail=detail
        )
        session.pop(STEP_UP_GRANT_SESSION_KEY, None)
        return grant_id

    # durable=True catches an open atomic block, but not autocommit turned off by hand: there it only makes a
    # savepoint, and the caller's rollback would make the grant usable again.
    if not transaction.get_autocommit():
        raise StepUpError("step_up_requires_autocommit")
    failure = None
    with transaction.atomic(durable=True):
        row = Session.objects.select_for_update().filter(session_key=session_key).first()
        if row is None or row.expire_date <= timezone.now():
            failure = "session_not_found"
        else:
            data = session.decode(row.session_data)
            persisted = data.get(STEP_UP_GRANT_SESSION_KEY)
            current = time.time() if now is None else now
            if (
                not isinstance(persisted, dict)
                or not hmac.compare_digest(str(persisted.get("grant_id", "")).encode(), grant_id.encode())
                or persisted != grant
                or not _usable(persisted, current, max_age_seconds())
            ):
                failure = "grant_already_consumed"
            else:
                # A concurrent SessionMiddleware save can restore the old grant. Keep its ID consumed
                # independently until the session expires. The audit log shows grant_id and a session cookie
                # can flush any row it names, so the row key must not be computable from grant_id alone.
                digest = salted_hmac("presence.devctl.step_up.tombstone", grant_id, algorithm="sha256").hexdigest()
                tombstone_key = "used" + digest[:36]
                _, created = Session.objects.get_or_create(
                    session_key=tombstone_key,
                    defaults={"session_data": "", "expire_date": row.expire_date},
                )
                if not created:
                    failure = "grant_already_consumed"
            if failure is None:
                del data[STEP_UP_GRANT_SESSION_KEY]
                row.session_data = session.encode(data)
                row.save(update_fields=["session_data"])
                append_audit(
                    _event(
                        actor=actor,
                        action=action,
                        result="success",
                        target=target,
                        decision="step_up_verified",
                        detail=detail,
                    )
                )
        # Discard our copy without triggering a middleware save of a stale snapshot.
        modified = session.modified
        session.pop(STEP_UP_GRANT_SESSION_KEY, None)
        session.modified = modified
    if failure:
        deny(failure)
    return grant_id
