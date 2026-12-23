"""AI Capability Gateway (R0-007, docs/ai/capability-gateway.md). This is a long-lived internal contract.

Product code asks for a capability (an `Operation`) on an `ExecutionProfile`; it never names a vendor. The gateway
repeats every check at call time, hands the call to the profile's adapter, and records usage with a provenance
grade. Adapters are the only code that may import a vendor SDK (ruff rule TID251 in pyproject.toml).
Model output is untrusted (`GENERATED`) and never authorizes anything.
"""

import logging
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field, fields
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal, Protocol
from uuid import UUID

from django.conf import settings
from django.utils.module_loading import import_string

from presence_core.observability import correlate, correlation

if TYPE_CHECKING:
    from presence_core.ai.models import ExecutionProfile

logger = logging.getLogger("presence.ai")


class Operation(StrEnum):
    REASON = "reason"
    GENERATE_TEXT = "generate_text"
    CODE = "code"
    IMAGE = "image"
    VIDEO = "video"
    EMBED = "embed"
    RERANK = "rerank"
    VISION = "vision"
    STT = "stt"
    TTS = "tts"
    REALTIME_VOICE = "realtime_voice"


class RoutingMode(StrEnum):
    LOCAL_FIRST = "LOCAL_FIRST"
    CLOUD_FIRST = "CLOUD_FIRST"
    CLOUD_ONLY = "CLOUD_ONLY"
    LOCAL_ONLY = "LOCAL_ONLY"
    SMART = "SMART"  # also called AUTO


DEFAULT_ROUTING_MODE = RoutingMode.CLOUD_ONLY  # ADR-0030: the inference host is off by default
LOCAL_MODES = frozenset({RoutingMode.LOCAL_FIRST, RoutingMode.LOCAL_ONLY})


class CredentialClass(StrEnum):
    OPERATOR_SUBSCRIPTION = "OPERATOR_SUBSCRIPTION"  # only for runs the operator started or approved
    API = "API"


class Status(StrEnum):
    """Lifecycle of execution profiles, harnesses and controllers."""

    DISCOVERED = "DISCOVERED"
    CANDIDATE = "CANDIDATE"
    QUALIFIED = "QUALIFIED"
    SHADOW = "SHADOW"
    CANARY = "CANARY"
    ACTIVE = "ACTIVE"
    RETIRED = "RETIRED"
    REJECTED = "REJECTED"


S = Status
TRANSITIONS: Mapping[Status, frozenset[Status]] = {
    S.DISCOVERED: frozenset({S.CANDIDATE, S.REJECTED}),
    S.CANDIDATE: frozenset({S.QUALIFIED, S.REJECTED}),
    S.QUALIFIED: frozenset({S.SHADOW, S.CANARY, S.RETIRED, S.REJECTED}),
    S.SHADOW: frozenset({S.CANARY, S.QUALIFIED, S.REJECTED}),
    S.CANARY: frozenset({S.ACTIVE, S.QUALIFIED, S.REJECTED}),  # back to QUALIFIED is a canary rollback
    S.ACTIVE: frozenset({S.RETIRED}),
    S.RETIRED: frozenset(),  # a changed model or harness is a new profile, qualified again
    S.REJECTED: frozenset(),
}
ROUTABLE = frozenset({S.QUALIFIED, S.CANARY, S.ACTIVE})  # task-class routing picks only these
EVALUABLE = frozenset(S) - {S.RETIRED, S.REJECTED}  # PresenceBench may run these directly


def check_transition(current: str, new: str) -> None:
    if Status(new) not in TRANSITIONS[Status(current)]:
        raise ValueError(f"invalid status transition {current} -> {new}")


class Grade(StrEnum):
    """Provenance of a usage value (docs/ai/model-harness-registry.md#telemetry-provenance)."""

    A = "A"  # provider exact
    B = "B"  # provider usage persisted by the harness
    C = "C"  # harness calculation
    D = "D"  # derived estimate
    X = "X"  # unavailable


@dataclass(frozen=True)
class Measure:
    value: int | Decimal | None
    grade: Grade

    def __post_init__(self) -> None:
        if self.value is not None and not (
            (type(self.value) is int and self.value >= 0)
            or (isinstance(self.value, Decimal) and self.value.is_finite() and not self.value.is_signed())
        ):
            raise ValueError("measure value must be a finite non-negative int or Decimal")
        # Unavailable is stored as unavailable, never as zero.
        if (self.value is None) != (self.grade is Grade.X):
            raise ValueError("a value is unavailable (None) exactly when its grade is X")

    def to_json(self) -> dict[str, Any]:
        value = str(self.value) if isinstance(self.value, Decimal) else self.value
        return {"value": value, "grade": self.grade.value}


UNAVAILABLE = Measure(None, Grade.X)


@dataclass(frozen=True, kw_only=True)
class Usage:
    input_tokens: Measure = UNAVAILABLE
    output_tokens: Measure = UNAVAILABLE
    provider_cache_read_tokens: Measure = UNAVAILABLE
    provider_cache_write_tokens: Measure = UNAVAILABLE
    harness_cache_tokens: Measure = UNAVAILABLE  # a local harness cache; never merged with the provider's
    cost_usd: Measure = UNAVAILABLE
    model_calls: Measure = UNAVAILABLE
    tool_calls: Measure = UNAVAILABLE

    def to_json(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name).to_json() for f in fields(self)}


@dataclass(frozen=True, kw_only=True)
class RunUsage:
    """DevelopmentRun usage, attributed separately to each part of the run (never summed into one bucket)."""

    controller: Usage = Usage()
    worker_parent: Usage = Usage()
    worker_children: tuple[Usage, ...] = ()
    reviewer: Usage = Usage()
    external: Usage = Usage()  # build, test and tool resources outside the model

    def to_json(self) -> dict[str, Any]:
        return {
            "controller": self.controller.to_json(),
            "worker_parent": self.worker_parent.to_json(),
            "worker_children": [u.to_json() for u in self.worker_children],
            "reviewer": self.reviewer.to_json(),
            "external": self.external.to_json(),
        }


@dataclass(frozen=True, kw_only=True)
class RunContext:
    """Who started the run. Actors use the audit form: "operator:<id>", "schedule:<name>", "client:<id>"."""

    started_by: str  # a label for logs and audit only; it authorizes nothing
    task_id: str | None = None
    tenant_id: UUID | None = None
    approval_id: UUID | None = None  # a recorded operator approval (models.RunApproval) for this task_id


# Only a database lookup can confirm approval for this task and execution profile.
ApprovalCheck = Callable[[RunContext, str], bool]


def no_recorded_approvals(ctx: RunContext, profile_id: str) -> bool:
    return False


class ResolutionDenied(Exception):
    """A profile cannot serve this run. Fails closed; `reasons` say why for each candidate."""

    def __init__(self, *reasons: str) -> None:
        super().__init__(", ".join(reasons))
        self.reasons = reasons


def denial_reasons(
    profile: ExecutionProfile,
    ctx: RunContext,
    *,
    operation: Operation,
    features: Collection[str] = (),
    mode: RoutingMode = DEFAULT_ROUTING_MODE,
    local_available: bool = False,
    allowed_providers: Collection[str] | None = None,
    statuses: Collection[Status] = ROUTABLE,
    approval_recorded: ApprovalCheck = no_recorded_approvals,
) -> list[str]:
    """Every reason this profile may not serve the call; empty means allowed. All checks are hard filters.

    `allowed_providers` is the tenant's provider policy. It may be None only for a platform run (no tenant_id).
    """
    reasons = []
    active_tenant = correlation().get("tenant_id")
    if active_tenant and (ctx.tenant_id is None or active_tenant != str(ctx.tenant_id)):
        reasons.append("tenant_context_mismatch")
    try:
        mode = RoutingMode(mode)
    except ValueError:
        reasons.append("routing_mode")
        return reasons
    model = profile.model
    if profile.status not in set(statuses) & EVALUABLE:  # RETIRED and REJECTED are never callable
        reasons.append(f"status:{profile.status}")
    if profile.harness.status not in EVALUABLE:
        reasons.append(f"harness_status:{profile.harness.status}")
    if profile.harness.version in ("", "unpinned"):
        reasons.append("harness_unpinned")
    if profile.credential_class == CredentialClass.OPERATOR_SUBSCRIPTION and not (
        ctx.approval_id is not None and ctx.task_id is not None and approval_recorded(ctx, profile.id)
    ):
        reasons.append("credential_class")  # E-061: only a recorded operator approval, never a claimed actor
    if mode in LOCAL_MODES and not local_available:
        reasons.append("local_inference_unavailable")
    if mode == RoutingMode.LOCAL_ONLY and model.locality != "local":
        reasons.append("locality")
    if model.locality == "local" and (mode == RoutingMode.CLOUD_ONLY or not local_available):
        reasons.append("locality")
    if allowed_providers is None:
        if ctx.tenant_id is not None:
            reasons.append("provider_policy_missing")  # a tenant run without its policy fails closed
    elif isinstance(allowed_providers, str | bytes) or model.provider not in allowed_providers:
        reasons.append("provider_policy")
    if operation not in model.capabilities or not set(features) <= set(model.features):
        reasons.append("capability")  # E-006
    return reasons


@dataclass(frozen=True)
class Registry:
    """A read snapshot of the registries (see registry.load_registry)."""

    profiles: Mapping[str, ExecutionProfile]
    routes: Mapping[str, list[str]]  # task class -> profile IDs in preference order
    approval_recorded: ApprovalCheck = no_recorded_approvals


def resolve(
    registry: Registry,
    task_class: str,
    ctx: RunContext,
    *,
    operation: Operation,
    features: Collection[str] = (),
    mode: RoutingMode = DEFAULT_ROUTING_MODE,
    local_available: bool = False,
    allowed_providers: Collection[str] | None = None,
) -> ExecutionProfile:
    """The first profile configured for `task_class` that passes every filter. Raises ResolutionDenied."""
    try:
        mode = RoutingMode(mode)
    except ValueError:
        raise ResolutionDenied("invalid_routing_mode") from None
    if mode in LOCAL_MODES and not local_available:
        raise ResolutionDenied("local_inference_unavailable")  # E-062: the run pauses with this reason
    profile_ids = registry.routes.get(task_class)
    if not profile_ids:
        raise ResolutionDenied("unmapped_task_class")
    reasons = []
    for profile_id in profile_ids:
        profile = registry.profiles.get(profile_id)
        if profile is None:
            reasons.append(f"{profile_id}:unknown_profile")
            continue
        found = denial_reasons(
            profile,
            ctx,
            operation=operation,
            features=features,
            mode=mode,
            local_available=local_available,
            allowed_providers=allowed_providers,
            approval_recorded=registry.approval_recorded,
        )
        if not found:
            return profile
        reasons += [f"{profile_id}:{r}" for r in found]
    raise ResolutionDenied(*reasons)


@dataclass(frozen=True, kw_only=True)
class AdapterCall:
    operation: Operation
    provider_model_id: str
    inputs: Mapping[str, Any]
    reasoning: Mapping[str, Any]
    max_output_tokens: int
    timeout_seconds: float
    credential_ref: str | None  # a name the adapter resolves through the secrets broker; never the secret


@dataclass(frozen=True, kw_only=True)
class AdapterResult:
    output: Any
    usage: Usage


class Adapter(Protocol):
    """Plug-in contract. One adapter per provider, in presence_core/ai/adapters/, named in PRESENCE_AI_ADAPTERS."""

    def invoke(self, call: AdapterCall) -> AdapterResult: ...


class GatewayAdapterError(Exception):
    def __init__(self, error_type: str) -> None:
        self.error_type = error_type
        super().__init__(f"adapter failed: {error_type}")


@dataclass(frozen=True, kw_only=True)
class GatewayResult:
    output: Any
    usage: Usage
    profile_id: str
    provider: str
    model: str
    latency_ms: int
    trust: Literal["GENERATED"] = "GENERATED"


@dataclass
class Gateway:
    adapters: Mapping[str, Adapter] = field(default_factory=dict)
    approval_recorded: ApprovalCheck = no_recorded_approvals

    @classmethod
    def from_settings(cls) -> Gateway:
        from presence_core.ai.registry import approval_recorded

        adapters = {key: import_string(path)() for key, path in settings.PRESENCE_AI_ADAPTERS.items()}
        return cls(adapters, approval_recorded)

    def call(
        self,
        profile: ExecutionProfile,
        operation: Operation,
        inputs: Mapping[str, Any],
        ctx: RunContext,
        *,
        max_output_tokens: int,
        timeout_seconds: float,
        features: Iterable[str] = (),
        mode: RoutingMode = DEFAULT_ROUTING_MODE,
        local_available: bool = False,
        statuses: Collection[Status] = ROUTABLE,
        allowed_providers: Collection[str] | None = None,  # the tenant's provider policy; None only without a tenant
    ) -> GatewayResult:
        model = profile.model
        fields_ = {"operation": operation.value, "execution_profile_id": profile.id, "provider": model.provider}
        fields_["model"] = model.provider_model_id
        # Keep the caller's tenant visible to the policy checks and denial log.
        outer_tenant = correlation().get("tenant_id")
        with correlate(task_id=ctx.task_id, tenant_id=outer_tenant or ctx.tenant_id):
            reasons = denial_reasons(
                profile,
                ctx,
                operation=operation,
                features=tuple(features),
                mode=mode,
                local_available=local_available,
                statuses=statuses,
                allowed_providers=allowed_providers,
                approval_recorded=self.approval_recorded,
            )
            adapter = self.adapters.get(profile.adapter or "")
            if adapter is None:
                reasons.append("adapter_unavailable")
            if reasons:
                logger.warning("gateway_call", extra={"fields": {**fields_, "outcome": "denied", "reasons": reasons}})
                raise ResolutionDenied(*reasons)
            assert adapter is not None  # noqa: S101 (narrowing for mypy; checked above)
            started = time.monotonic()
            error_type = None
            try:
                result = adapter.invoke(
                    AdapterCall(
                        operation=operation,
                        provider_model_id=model.provider_model_id,
                        inputs=inputs,
                        reasoning=profile.reasoning,
                        max_output_tokens=max_output_tokens,
                        timeout_seconds=timeout_seconds,
                        credential_ref=profile.credential_ref or None,
                    )
                )
                # Keep measure names in values because the log redactor blanks keys containing "token".
                usage_log = [{"measure": name, **m} for name, m in result.usage.to_json().items()]
            except Exception as exc:
                error_type = type(exc).__name__
            latency = int((time.monotonic() - started) * 1000)
            if error_type is not None:
                logger.error(
                    "gateway_call",
                    extra={"fields": {**fields_, "outcome": "error", "error_type": error_type, "latency_ms": latency}},
                )
                # Raise outside the handler so __context__ cannot retain the upstream exception.
                raise GatewayAdapterError(error_type) from None
            logger.info(
                "gateway_call",
                extra={"fields": {**fields_, "outcome": "success", "latency_ms": latency, "usage": usage_log}},
            )
        return GatewayResult(
            output=result.output,
            usage=result.usage,
            profile_id=profile.id,
            provider=model.provider,
            model=model.provider_model_id,
            latency_ms=latency,
        )
