from django.http import HttpRequest, JsonResponse
from django.urls import path
from django.views.decorators.http import require_safe

from presence_core.devctl import views as dev


@require_safe
def healthz(request: HttpRequest) -> JsonResponse:
    # Unauthenticated: must never return tenant, build or secret data.
    return JsonResponse({"status": "ok"})


urlpatterns = [
    path("healthz", healthz),
    path("api/dev/runs", dev.submit),
    path("api/dev/runs/<uuid:run_id>", dev.detail),
    path("api/dev/runs/<uuid:run_id>/approve", dev.approve),
    path("api/dev/runs/<uuid:run_id>/cancel", dev.cancel),
    path("api/dev/runs/<uuid:run_id>/resume", dev.resume),
]
