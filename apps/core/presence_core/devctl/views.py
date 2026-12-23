"""Operator endpoints for development runs (R0-011). Only an operator may submit, cancel or resume.

R0-004 provides Google sign-in. Only active accounts with Person.is_operator may access these endpoints.
Client roles receive 403. Approvals require `devctl approve` at a terminal (E-061).
"""

import json
import uuid
from collections.abc import Callable
from typing import Any

from django.conf import settings
from django.core.exceptions import RequestDataTooBig
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from presence_core.devctl import controller, step_up
from presence_core.devctl.models import DevelopmentRun

View = Callable[..., HttpResponse]


class InvalidRequest(Exception):
    """The request body is malformed or has invalid fields."""


MAX_BODY_BYTES = 16384
MAX_ID_LENGTH = 100
MAX_CONFIRM_LENGTH = 300
MAX_ALLOWED_PATHS = 100
MAX_PATH_LENGTH = 256
ACTION_FIELDS = {
    "submit": {"task_id", "execution_profile_id", "gate_policy_id", "allowed_paths"},
    "cancel": set(),
    "resume": {"execution_profile_id"},
}


def _clean_str(value: object, limit: int) -> str:
    if not isinstance(value, str) or len(value) > limit or not value.isprintable() or not value.strip():
        raise InvalidRequest
    return value


def _clean_allowed_paths(value: object) -> list[str]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_ALLOWED_PATHS:
        raise InvalidRequest
    out: list[str] = []
    for item in value:
        pattern = _clean_str(item, MAX_PATH_LENGTH)
        if pattern.startswith(("/", "\\")):
            raise InvalidRequest
        parts = pattern.replace("\\", "/").split("/")
        if ".." in parts:
            raise InvalidRequest
        out.append(pattern)
    return out


def _bounded_body(request: HttpRequest) -> bytes:
    try:
        raw = request.body
    except RequestDataTooBig as exc:
        raise InvalidRequest from exc
    if len(raw) > MAX_BODY_BYTES:
        raise InvalidRequest
    return raw


def _json_object(raw: bytes) -> dict[str, Any]:
    def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise InvalidRequest
        return fields

    try:
        body = json.loads(raw, object_pairs_hook=unique_fields)
    except (ValueError, RecursionError) as exc:
        raise InvalidRequest from exc
    if not isinstance(body, dict):
        raise InvalidRequest
    return body


def _validate_fields(action: step_up.Action, body: dict[str, Any]) -> None:
    """Shared by step-up and execution, so nobody reauthenticates for a request that execution must refuse."""
    if not body.keys() <= ACTION_FIELDS[action]:
        raise InvalidRequest
    if action == "submit":
        if not {"task_id", "execution_profile_id"} <= body.keys():
            raise InvalidRequest
        body.setdefault("gate_policy_id", step_up.DEFAULT_GATE_POLICY_ID)
        body["allowed_paths"] = _clean_allowed_paths(body.get("allowed_paths"))
    for field in ("task_id", "execution_profile_id", "gate_policy_id"):
        if field in body:
            _clean_str(body[field], MAX_ID_LENGTH)
    if action == "submit" and body["gate_policy_id"] not in settings.PRESENCE_DEVCTL["gate_policies"]:
        raise InvalidRequest


def _target(action: step_up.Action, body: dict[str, Any], run_id: uuid.UUID | None) -> str:
    return f"devctl:task:{body['task_id']}" if action == "submit" else f"devctl:run:{run_id}"


def _audit_detail(body: dict[str, Any]) -> dict[str, Any]:
    return {
        "gate_policy_id": body.get("gate_policy_id"),
        "allowed_paths": body.get("allowed_paths", []),
        "execution_profile_id": body.get("execution_profile_id"),
    }


def _confirmed_body(
    request: HttpRequest, operator: str, action: step_up.Action, run_id: uuid.UUID | None = None
) -> dict[str, Any]:
    raw = _bounded_body(request)
    step_up.check_step_up_present(
        request,
        actor=operator,
        user_id=request.user.pk,
        action=action,
        target="devctl:submit" if action == "submit" else f"devctl:run:{run_id}",
    )
    body = {} if action != "submit" and not raw.strip() else _json_object(raw)
    confirm = _clean_str(body.pop("confirm"), MAX_CONFIRM_LENGTH) if "confirm" in body else None
    _validate_fields(action, body)
    step_up.verify_and_consume_step_up(
        request,
        actor=operator,
        user_id=request.user.pk,
        action=action,
        target=_target(action, body, run_id),
        contract_sha256=step_up.action_contract_sha256(action, run_id=run_id, **body),
        expected_confirm=step_up.expected_confirmation(action, run_id=run_id, **body),
        provided_confirm=confirm,
        audit_detail=_audit_detail(body),
    )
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
        except step_up.StepUpError as e:
            return JsonResponse({"error": e.code}, status=403)
        except InvalidRequest:
            return JsonResponse({"error": "invalid_request"}, status=400)
        except controller.Refused as e:
            return JsonResponse({"error": e.reason}, status=409)
        except DevelopmentRun.DoesNotExist:
            return JsonResponse({"error": "not_found"}, status=404)

    return wrapped


@require_POST
@operator_only
def step_up_begin(request: HttpRequest, operator: str) -> dict[str, Any]:
    body = _json_object(_bounded_body(request))
    action = body.pop("action", None)
    if action not in ("submit", "cancel", "resume"):
        raise InvalidRequest
    run_id = None
    if action != "submit":
        raw_id = _clean_str(body.pop("run_id", None), MAX_ID_LENGTH)
        try:
            run_id = uuid.UUID(raw_id)
        except ValueError as exc:
            raise InvalidRequest from exc
    _validate_fields(action, body)
    target = _target(action, body, run_id)
    contract_sha256 = step_up.action_contract_sha256(action, run_id=run_id, **body)
    expected_confirm = step_up.expected_confirmation(action, run_id=run_id, **body)
    challenge_id = step_up.begin_step_up(
        request, user_id=request.user.pk, action=action, target=target, contract_sha256=contract_sha256
    )
    step_up.record_step_up_audit(
        actor=operator,
        action=action,
        result="success",
        target=target,
        decision="step_up_initiated",
        detail={**_audit_detail(body), "contract_sha256": contract_sha256},
    )
    return {
        "reauth_url": step_up.reauth_url(challenge_id),
        "confirm": expected_confirm,
        "contract_sha256": contract_sha256,
        "expires_in_seconds": step_up.MAX_PENDING_STEP_UP_AGE_SECONDS,
    }


@require_POST
@operator_only
def submit(request: HttpRequest, operator: str) -> dict[str, Any]:
    body = _confirmed_body(request, operator, "submit")
    run = controller.submit(
        controller.Config.from_settings(),
        task_id=body["task_id"],
        execution_profile_id=body["execution_profile_id"],
        gate_policy_id=body["gate_policy_id"],
        started_by=operator,
        allowed_paths=body["allowed_paths"],
    )
    return controller.run_report(run)


@require_safe
@operator_only
def detail(request: HttpRequest, operator: str, run_id: uuid.UUID) -> dict[str, Any]:
    return controller.run_report(DevelopmentRun.objects.get(id=run_id))


@require_POST
@operator_only
def cancel(request: HttpRequest, operator: str, run_id: uuid.UUID) -> dict[str, Any]:
    _confirmed_body(request, operator, "cancel", run_id)
    return controller.run_report(controller.request_cancel(run_id, operator))


@require_http_methods(["POST"])
@operator_only
def resume(request: HttpRequest, operator: str, run_id: uuid.UUID) -> dict[str, Any]:
    body = _confirmed_body(request, operator, "resume", run_id)
    return controller.run_report(controller.requeue(run_id, operator, body.get("execution_profile_id")))
