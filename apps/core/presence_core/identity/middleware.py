from collections.abc import Callable

from django.contrib.auth import logout
from django.http import HttpRequest, HttpResponse

from presence_core.identity.services import acting_from, memberships_of
from presence_core.identity.signals import ACTING_SESSION_KEY, SESSION_EPOCH_KEY


class ActingContextMiddleware:
    """Resolve the acting profile on every request, from current memberships (fails closed).

    A session without the person's current `session_epoch` is signed out, tracked by allauth or not. A removed
    membership or revoked access takes effect on the next request: a person left with no membership (and not the
    operator) is signed out; a session pointing at a removed membership falls back to the default.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        request.acting = None  # type: ignore[attr-defined]
        user = request.user
        if user.is_authenticated:
            # Whatever else the person still holds: a session from before the last invalidation is over.
            stale = request.session.get(SESSION_EPOCH_KEY) != user.session_epoch
            memberships = [] if stale else memberships_of(user)
            if stale or (not memberships and not user.is_operator):
                logout(request)
            elif memberships:
                chosen = request.session.get(ACTING_SESSION_KEY)
                membership = next((m for m in memberships if str(m.id) == chosen), memberships[0])
                request.acting = acting_from(membership)  # type: ignore[attr-defined]
            acting = request.acting  # type: ignore[attr-defined]
            request.log_fields = {  # type: ignore[attr-defined]
                "person_id": str(user.pk) if request.user.is_authenticated else None,
                "tenant_id": str(acting.tenant_id) if acting else None,
                "profile_id": str(acting.profile_id) if acting else None,
            }
        return self.get_response(request)
