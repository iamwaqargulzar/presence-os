"""Operator endpoints for development runs (R0-011). Only an operator may submit, cancel or resume.

R0-004 provides Google sign-in. Only active accounts with Person.is_operator may access these endpoints.
Client roles receive 403. Approvals require `devctl approve` at a terminal (E-061).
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


class InvalidRequest(Exception):
    """The request body is malformed or has invalid fields."""


MAX_ALLOWED_PATHS = 100
MAX_PATH_LENGTH = 256
SUBMIT_KEYS = frozenset({"task_id", "execution_profile_id", "gate_policy_id", "allowed_paths"})
RESUME_KEYS = frozenset({"execution_profile_id"})


def _clean_str(value: object) -> str:
    if not isinstance(value, str) or "\x00" in value or not value.strip():
        raise InvalidRequest
    try:
        value.encode("utf-8")  # reject lone surrogates that PostgreSQL refuses (review m4)
    except UnicodeEncodeError as exc:
        raise InvalidRequest from exc
    return value


def _clean_allowed_paths(value: object) -> list[str]:
    if not isinstance(value, list) or len(value) > MAX_ALLOWED_PATHS:
        raise InvalidRequest
    out: list[str] = []
    for item in value:
        pattern = _clean_str(item)
        if len(pattern) > MAX_PATH_LENGTH or pattern.startswith(("/", "\\")):
            raise InvalidRequest
        parts = pattern.replace("\\", "/").split("/")
        if ".." in parts:
            raise InvalidRequest
        out.append(pattern)
    return out


def _body(request: HttpRequest, *, allowed_keys: frozenset[str], allow_empty: bool = False) -> dict[str, Any]:
    raw = request.body
    if allow_empty and not raw.strip():
        return {}
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise InvalidRequest from exc
    if not isinstance(body, dict) or not set(body).issubset(allowed_keys):
        raise InvalidRequest
    for field in ("task_id", "execution_profile_id"):
        if field in body:
            _clean_str(body[field])
    if "gate_policy_id" in body:
        _clean_str(body["gate_policy_id"])
    if "allowed_paths" in body:
        body["allowed_paths"] = _clean_allowed_paths(body["allowed_paths"])
    return body


def _operator(request: HttpRequest) -> str | None:
    user = getattr(request, "user", None)
    if not (
        bool(getattr(user, "is_authenticated", False))
        and bool(getattr(user, "is_active", False))
        and bool(getattr(user, "is_operator", False))
    ):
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
        except InvalidRequest:
            return JsonResponse({"error": "invalid_request"}, status=400)
        except controller.Refused as e:
            return JsonResponse({"error": e.reason}, status=409)
        except DevelopmentRun.DoesNotExist:
            return JsonResponse({"error": "not_found"}, status=404)

    return wrapped


@require_POST
@operator_only
def submit(request: HttpRequest, operator: str) -> dict[str, Any]:
    body = _body(request, allowed_keys=SUBMIT_KEYS)
    if "task_id" not in body or "execution_profile_id" not in body:
        raise InvalidRequest
    run = controller.submit(
        controller.Config.from_settings(),
        task_id=body["task_id"],
        execution_profile_id=body["execution_profile_id"],
        gate_policy_id=body.get("gate_policy_id", "r0-default"),
        started_by=operator,
        allowed_paths=body.get("allowed_paths", []),
    )
    return controller.run_report(run)


@require_safe
@operator_only
def detail(request: HttpRequest, operator: str, run_id: uuid.UUID) -> dict[str, Any]:
    return controller.run_report(DevelopmentRun.objects.get(id=run_id))


@require_POST
@operator_only
def cancel(request: HttpRequest, operator: str, run_id: uuid.UUID) -> dict[str, Any]:
    return controller.run_report(controller.request_cancel(run_id, operator))


@require_http_methods(["POST"])
@operator_only
def resume(request: HttpRequest, operator: str, run_id: uuid.UUID) -> dict[str, Any]:
    body = _body(request, allowed_keys=RESUME_KEYS, allow_empty=True)
    return controller.run_report(controller.requeue(run_id, operator, body.get("execution_profile_id")))
