"""Operator endpoints for development runs (R0-011). Only an operator may submit, approve, cancel or resume.

Operator identity comes from R0-004 (Google sign-in, ADR-0030). Until it lands no request carries an operator,
so every endpoint answers 403; the controller command on the Worker VM is the only way to drive runs.
"""

import json
import uuid
from collections.abc import Callable
from typing import Any

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from presence_core.devctl import controller
from presence_core.devctl.models import DevelopmentRun

View = Callable[..., HttpResponse]


def _operator(request: HttpRequest) -> str | None:
    user = getattr(request, "user", None)
    if not getattr(user, "is_operator", False):
        return None
    return f"operator:{getattr(user, 'pk', '')}"


def operator_only(view: Callable[..., dict[str, Any]]) -> View:
    """403 unless an operator is signed in; a client role can never start AI work (ADR-0030)."""

    def wrapped(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        operator = _operator(request)
        if operator is None:
            return JsonResponse({"error": "forbidden"}, status=403)
        try:
            return JsonResponse(view(request, operator, *args, **kwargs))
        except controller.Refused as e:
            return JsonResponse({"error": e.reason}, status=409)
        except DevelopmentRun.DoesNotExist:
            return JsonResponse({"error": "not_found"}, status=404)

    return wrapped


@require_POST
@operator_only
def submit(request: HttpRequest, operator: str) -> dict[str, Any]:
    body = json.loads(request.body or b"{}")
    run = controller.submit(
        controller.Config.from_settings(),
        task_id=str(body["task_id"]),
        execution_profile_id=str(body["execution_profile_id"]),
        gate_policy_id=str(body.get("gate_policy_id", "r0-default")),
        started_by=operator,
        allowed_paths=body.get("allowed_paths", ["*"]),
    )
    return controller.run_report(run)


@require_safe
@operator_only
def detail(request: HttpRequest, operator: str, run_id: uuid.UUID) -> dict[str, Any]:
    return controller.run_report(DevelopmentRun.objects.get(id=run_id))


@require_POST
@operator_only
def approve(request: HttpRequest, operator: str, run_id: uuid.UUID) -> dict[str, Any]:
    return controller.run_report(controller.approve(run_id, operator))


@require_POST
@operator_only
def cancel(request: HttpRequest, operator: str, run_id: uuid.UUID) -> dict[str, Any]:
    return controller.run_report(controller.request_cancel(run_id, operator))


@require_http_methods(["POST"])
@operator_only
def resume(request: HttpRequest, operator: str, run_id: uuid.UUID) -> dict[str, Any]:
    body = json.loads(request.body or b"{}")
    return controller.run_report(controller.requeue(run_id, operator, body.get("execution_profile_id")))
