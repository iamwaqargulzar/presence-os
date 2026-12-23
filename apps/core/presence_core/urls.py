from allauth.account import views as account_views
from allauth.socialaccount import views as social_views
from django.db import transaction
from django.http import HttpRequest, JsonResponse
from django.urls import include, path
from django.views.decorators.http import require_safe

from presence_core.devctl import views as dev


@require_safe
def healthz(request: HttpRequest) -> JsonResponse:
    # Unauthenticated: must never return tenant, build or secret data.
    return JsonResponse({"status": "ok"})


# Only the allauth views in use (ADR-0039): no connections page, no social signup form, no other provider.
accounts = [
    # Atomic logout so auth.logout audit and session deletion commit or roll back together.
    path("logout/", transaction.atomic(account_views.logout), name="account_logout"),
    path("", include("allauth.account.urls")),  # login page, logout and inactive only (SOCIALACCOUNT_ONLY)
    path("3rdparty/login/cancelled/", social_views.login_cancelled, name="socialaccount_login_cancelled"),
    path("3rdparty/login/error/", social_views.login_error, name="socialaccount_login_error"),
    path("", include("allauth.socialaccount.providers.google.urls")),
    path("sessions/", include("allauth.usersessions.urls")),
]

urlpatterns = [
    path("healthz", healthz),
    path("accounts/", include(accounts)),
    path("api/dev/runs", dev.submit),
    path("api/dev/runs/<uuid:run_id>", dev.detail),
    path("api/dev/runs/<uuid:run_id>/cancel", dev.cancel),
    path("api/dev/runs/<uuid:run_id>/resume", dev.resume),
    path("api/", include("presence_core.identity.urls")),
]
