from django.http import HttpRequest, JsonResponse
from django.urls import include, path
from django.views.decorators.http import require_safe


@require_safe
def healthz(request: HttpRequest) -> JsonResponse:
    # Unauthenticated: must never return tenant, build or secret data.
    return JsonResponse({"status": "ok"})


urlpatterns = [
    path("healthz", healthz),
    path("accounts/", include("allauth.urls")),  # Google sign-in and session list only (SOCIALACCOUNT_ONLY)
    path("api/", include("presence_core.identity.urls")),
]
