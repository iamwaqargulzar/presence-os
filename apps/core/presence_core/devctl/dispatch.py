"""Controller-to-worker dispatch (E-093). Verify the original headers and bytes before acting."""

import hashlib
import heapq
import hmac
import json
import os
import re
import secrets
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, Never, Protocol

from django.conf import settings
from django.contrib.sessions.models import Session
from django.db import DEFAULT_DB_ALIAS, transaction

if TYPE_CHECKING:
    from presence_core.devctl.models import DevelopmentRun

DISPATCH_VERSION = "v1"
DOMAIN_PREFIX = b"presence-devctl-dispatch-v1\n"
NONCE_DOMAIN_PREFIX = b"presence-dispatch-nonce-v1\n"
HEADER_VERSION = "X-Presence-Dispatch-Version"
HEADER_KEY_ID = "X-Presence-Dispatch-Key-Id"
HEADER_SIGNATURE = "X-Presence-Dispatch-Signature"
MIN_SIGNING_KEY_BYTES = 32
MIN_SIGNING_KEY_UNIQUE_BYTES = 8
MAX_DISPATCH_BODY_BYTES = 16384
DEFAULT_DISPATCH_TTL_SECONDS = 60
MAX_DISPATCH_TTL_SECONDS = 120
MAX_DISPATCH_CLOCK_SKEW_SECONDS = 15
DISPATCH_NONCE_PREFIX = "dn:"  # no Django session key or step-up tombstone contains a colon
ALLOWED_ACTIONS = frozenset({"start", "cancel", "resume"})
ALLOWED_DISPATCH_HEADERS = frozenset(
    {
        HEADER_VERSION.lower(),
        HEADER_KEY_ID.lower(),
        HEADER_SIGNATURE.lower(),
        "content-type",
        "content-length",
        "host",
        "accept",
        "accept-encoding",
        "user-agent",
        "connection",
        "x-request-id",
        "traceparent",
        "tracestate",
    }
)
_BROWSER_HEADERS = (
    "cookie",
    "session",
    "origin",
    "referer",
    "authorization",
    "sec-",
    "x-csrf",
    "x-xsrf",
    "access-control-",
    "x-requested-with",
    "x-forwarded-",
    "forwarded",
    "x-auth-",
    "x-api-key",
    "token",
)
type Action = Literal["start", "cancel", "resume"]
_KEY_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


class DispatchConfigError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class DispatchRejected(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def validate_signing_key(key: bytes | str) -> bytes:
    if key is None or key == "" or key == b"":
        raise DispatchConfigError("signing_key_missing")
    if not isinstance(key, (str, bytes)) or not key.strip():
        raise DispatchConfigError("signing_key_invalid")
    try:
        raw = key.encode() if isinstance(key, str) else key
    except UnicodeEncodeError as exc:
        raise DispatchConfigError("signing_key_invalid") from exc
    for secret in (settings.SECRET_KEY, *getattr(settings, "SECRET_KEY_FALLBACKS", ())):
        material = secret.encode() if isinstance(secret, str) else secret
        if hmac.compare_digest(raw, material) or hmac.compare_digest(raw.strip(), material.strip()):
            raise DispatchConfigError("signing_key_reuses_secret_key")
    if raw != raw.strip() or len(raw) < MIN_SIGNING_KEY_BYTES or len(set(raw)) < MIN_SIGNING_KEY_UNIQUE_BYTES:
        raise DispatchConfigError("signing_key_invalid")
    return raw


def resolve_signing_key(explicit_key: bytes | str | None = None) -> bytes:
    key = explicit_key
    if key is None:
        key = getattr(settings, "PRESENCE_DEVCTL_SIGNING_KEY", None)
    if key is None:
        key = os.environ.get("PRESENCE_DEVCTL_SIGNING_KEY", "")
    return validate_signing_key(key)


def _matches(value: object, pattern: str) -> bool:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


@dataclass(frozen=True, kw_only=True)
class DispatchRequest:
    version: Literal["v1"] = "v1"
    action: Action
    run_id: str
    task_id: str
    spec_sha256: str
    start_commit: str
    execution_profile_id: str
    actor: str
    run_contract_sha256: str
    audience: str
    key_id: str = "default"
    issued_at: int
    expires_at: int
    nonce: str

    def __post_init__(self) -> None:
        if self.version != DISPATCH_VERSION:
            raise DispatchRejected("unsupported_version")
        if not isinstance(self.action, str) or self.action not in ALLOWED_ACTIONS:
            raise DispatchRejected("invalid_action")
        if not _matches(self.run_id, r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"):
            raise DispatchRejected("invalid_run_id")
        for name, value in (("task_id", self.task_id), ("execution_profile_id", self.execution_profile_id)):
            if not isinstance(value, str) or not value.strip() or not value.isprintable():
                raise DispatchRejected(f"invalid_{name}")
        if not _matches(self.spec_sha256, r"[0-9a-f]{64}"):
            raise DispatchRejected("invalid_spec_sha256")
        if not _matches(self.run_contract_sha256, r"[0-9a-f]{64}"):
            raise DispatchRejected("invalid_run_contract_sha256")
        if not isinstance(self.audience, str) or not _KEY_ID.fullmatch(self.audience):
            raise DispatchRejected("invalid_audience")
        if not _matches(self.start_commit, r"[0-9a-f]{40}(?:[0-9a-f]{24})?"):
            raise DispatchRejected("invalid_start_commit")
        if not _matches(self.actor, r"(operator|schedule|controller):[^\s\x00-\x1f]+") or not self.actor.isprintable():
            raise DispatchRejected("invalid_actor")
        if not isinstance(self.key_id, str) or not _KEY_ID.fullmatch(self.key_id):
            raise DispatchRejected("invalid_key_id")
        if type(self.issued_at) is not int or type(self.expires_at) is not int:
            raise DispatchRejected("invalid_timestamp")
        if not _matches(self.nonce, r"[A-Za-z0-9_-]{32,128}"):
            raise DispatchRejected("invalid_nonce")

    def canonical_bytes(self) -> bytes:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


@dataclass(frozen=True)
class SignedDispatch:
    request: DispatchRequest
    headers: dict[str, str]
    body: bytes


class ReplayCache(Protocol):
    def consume(self, key: str, expires_at: int, *, now: int) -> bool: ...


class MemoryReplayCache:
    """Single-process cache. Multiple verifiers must share a DatabaseReplayCache."""

    def __init__(self, max_entries: int = 10_000) -> None:
        self._limit = max_entries
        self._lock = threading.Lock()
        self._high_water_now: int = 0
        self._live: set[str] = set()
        self._expiry: list[tuple[int, str]] = []

    def consume(self, key: str, expires_at: int, *, now: int) -> bool:
        with self._lock:
            effective_now = max(now, self._high_water_now)
            self._high_water_now = effective_now
            if expires_at <= effective_now:
                return False
            while self._expiry and self._expiry[0][0] <= effective_now:
                _, expired = heapq.heappop(self._expiry)
                self._live.remove(expired)
            if key in self._live:
                return False
            if len(self._live) >= self._limit:
                raise DispatchRejected("replay_cache_full")
            self._live.add(key)
            heapq.heappush(self._expiry, (expires_at, key))
            return True


class DatabaseReplayCache:
    """Nonces claimed in PostgreSQL, shared by every worker process and kept across restarts.

    Rows live in Django's session table with empty data, so they hold no login. `clearsessions` removes them
    too, but only once expired.

    A session cookie that names a row can flush it, so row keys are HMACs under the dispatch signing key, never
    SECRET_KEY. All verifiers need the same key. Changing it forgets live nonces: stop dispatching first and wait
    MAX_DISPATCH_TTL_SECONDS + MAX_DISPATCH_CLOCK_SKEW_SECONDS.
    """

    def __init__(self, *, signing_key: bytes | str | None = None, using: str = DEFAULT_DB_ALIAS) -> None:
        self._mac_key = resolve_signing_key(signing_key)
        self.using = using

    def consume(self, key: str, expires_at: int, *, now: int) -> bool:
        if not isinstance(key, str) or not key or type(expires_at) is not int or type(now) is not int:
            return False
        if expires_at <= now:
            return False
        digest = hmac.new(self._mac_key, NONCE_DOMAIN_PREFIX + key.encode("utf-8"), hashlib.sha256).hexdigest()[:36]
        db_key = f"{DISPATCH_NONCE_PREFIX}{digest}"
        # durable: refuse to run inside a caller's transaction, whose rollback would make the nonce usable again.
        with transaction.atomic(durable=True, using=self.using):
            _, created = Session.objects.using(self.using).get_or_create(
                session_key=db_key,
                defaults={"session_data": "", "expire_date": datetime.fromtimestamp(expires_at, tz=UTC)},
            )
        return bool(created)

    def prune_expired(self, *, now: int | None = None) -> int:
        cutoff = datetime.fromtimestamp(int(time.time()) if now is None else now, tz=UTC)
        expired = Session.objects.using(self.using).filter(
            session_key__startswith=DISPATCH_NONCE_PREFIX, expire_date__lte=cutoff
        )
        return expired.delete()[0]


def _signature(key: bytes, body: bytes) -> str:
    return "sha256=" + hmac.new(key, DOMAIN_PREFIX + body, "sha256").hexdigest()


def compute_run_contract_sha256(
    *,
    profile_revision: int,
    pins: Mapping[str, Any],
    gate_policy_id: str,
    gate_policy_revision: int,
    allowed_paths: Sequence[str],
    allowed_tools: Sequence[str],
    network: str,
    limits: Mapping[str, Any],
    spec_path: str = "",
    sandbox_profile_id: str = "",
    worker_session_id: str = "",
) -> str:
    contract = {
        "profile_revision": profile_revision,
        "pins": dict(pins),
        "gate_policy_id": gate_policy_id,
        "gate_policy_revision": gate_policy_revision,
        "allowed_paths": list(allowed_paths),
        "allowed_tools": list(allowed_tools),
        "network": network,
        "limits": dict(limits),
        "spec_path": spec_path,
        "sandbox_profile_id": sandbox_profile_id,
        "worker_session_id": worker_session_id,
    }
    raw = json.dumps(contract, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _run_digest(run: DevelopmentRun) -> str:
    return compute_run_contract_sha256(
        profile_revision=run.profile_revision,
        pins=run.pins,
        gate_policy_id=run.gate_policy_id,
        gate_policy_revision=run.gate_policy_revision,
        allowed_paths=run.allowed_paths,
        allowed_tools=run.allowed_tools,
        network=run.network,
        limits=run.limits,
        spec_path=getattr(run, "spec_path", ""),
        sandbox_profile_id=getattr(run, "sandbox_profile_id", ""),
        worker_session_id=getattr(run, "worker_session_id", ""),
    )


def sign_dispatch(
    *,
    action: Action,
    run_id: uuid.UUID | str,
    task_id: str,
    spec_sha256: str,
    start_commit: str,
    execution_profile_id: str,
    actor: str,
    run_contract_sha256: str,
    audience: str = "worker-vm",
    signing_key: bytes | str | None = None,
    key_id: str = "default",
    ttl_seconds: int = DEFAULT_DISPATCH_TTL_SECONDS,
    now: float | None = None,
    nonce: str | None = None,
) -> SignedDispatch:
    key = resolve_signing_key(signing_key)
    if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= MAX_DISPATCH_TTL_SECONDS:
        raise DispatchRejected("invalid_ttl")
    issued = int(time.time() if now is None else now)
    request = DispatchRequest(
        action=action,
        run_id=str(run_id) if isinstance(run_id, uuid.UUID) else run_id,
        task_id=task_id,
        spec_sha256=spec_sha256,
        start_commit=start_commit,
        execution_profile_id=execution_profile_id,
        actor=actor,
        audience=audience,
        run_contract_sha256=run_contract_sha256,
        key_id=key_id,
        issued_at=issued,
        expires_at=issued + ttl_seconds,
        nonce=secrets.token_urlsafe(32) if nonce is None else nonce,
    )
    body = request.canonical_bytes()
    if len(body) > MAX_DISPATCH_BODY_BYTES:
        raise DispatchRejected("body_too_large")
    return SignedDispatch(
        request,
        {
            "Content-Type": "application/json",
            HEADER_VERSION: DISPATCH_VERSION,
            HEADER_KEY_ID: key_id,
            HEADER_SIGNATURE: _signature(key, body),
        },
        body,
    )


def dispatch_from_run(
    run: DevelopmentRun,
    *,
    action: Action,
    actor: str,
    audience: str = "worker-vm",
    signing_key: bytes | str | None = None,
    key_id: str = "default",
    ttl_seconds: int = DEFAULT_DISPATCH_TTL_SECONDS,
    now: float | None = None,
) -> SignedDispatch:
    return sign_dispatch(
        action=action,
        run_id=run.id,
        task_id=run.task_id,
        spec_sha256=run.spec_sha256,
        start_commit=run.start_commit,
        execution_profile_id=run.execution_profile_id,
        actor=actor,
        audience=audience,
        run_contract_sha256=_run_digest(run),
        signing_key=signing_key,
        key_id=key_id,
        ttl_seconds=ttl_seconds,
        now=now,
    )


def _headers(headers: Mapping[str, str] | Sequence[tuple[str, str]]) -> dict[str, str]:
    normalized: dict[str, str] = {}
    if not isinstance(headers, (Mapping, Sequence)):
        raise DispatchRejected("invalid_header_name")
    for pair in headers.items() if isinstance(headers, Mapping) else headers:
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise DispatchRejected("invalid_header_name")
        name, value = pair
        if not _matches(name, r"[A-Za-z0-9-]+"):
            raise DispatchRejected("invalid_header_name")
        if not isinstance(value, str) or any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
            raise DispatchRejected("invalid_header_value")
        lower = name.lower()
        if lower not in ALLOWED_DISPATCH_HEADERS:
            if any(marker in lower for marker in _BROWSER_HEADERS):
                raise DispatchRejected("browser_request_forbidden")
            raise DispatchRejected("unexpected_header")
        if lower in normalized:
            raise DispatchRejected("duplicate_header")
        normalized[lower] = value
    return normalized


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise DispatchRejected("duplicate_json_key")
    return obj


def _invalid_constant(value: str) -> Never:
    raise DispatchRejected("invalid_json")


def _parse_request(body: bytes) -> DispatchRequest:
    try:
        obj = json.loads(body.decode(), object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    except (ValueError, RecursionError) as exc:
        raise DispatchRejected("invalid_json") from exc
    if not isinstance(obj, dict) or obj.keys() != {field.name for field in fields(DispatchRequest)}:
        raise DispatchRejected("invalid_schema")
    request = DispatchRequest(**obj)
    if body != request.canonical_bytes():
        raise DispatchRejected("non_canonical_body")
    return request


def verify_dispatch(
    *,
    headers: Mapping[str, str] | Sequence[tuple[str, str]],
    body: bytes,
    replay_cache: ReplayCache,
    expected_audience: str,
    expected_key_id: str = "default",
    expected_run_contract_sha256: str | None = None,
    expected_action: Action | None = None,
    expected_run_id: uuid.UUID | str | None = None,
    signing_key: bytes | str | None = None,
    keyring: Mapping[str, bytes | str] | None = None,
    now: float | None = None,
    max_ttl_seconds: int = MAX_DISPATCH_TTL_SECONDS,
    max_skew_seconds: int = MAX_DISPATCH_CLOCK_SKEW_SECONDS,
) -> DispatchRequest:
    if keyring is not None and signing_key is not None:
        raise DispatchConfigError("ambiguous_signing_key_config")
    normalized = _headers(headers)
    if not isinstance(body, (bytes, bytearray)) or not body:
        raise DispatchRejected("empty_body")
    if len(body) > MAX_DISPATCH_BODY_BYTES:
        raise DispatchRejected("body_too_large")
    raw = bytes(body)
    content_type = normalized.get("content-type", "")
    if not re.fullmatch(r"application/json(?:;[ \t]*charset=utf-8)?", content_type, re.IGNORECASE | re.ASCII):
        raise DispatchRejected("invalid_content_type")
    if normalized.get(HEADER_VERSION.lower()) != DISPATCH_VERSION:
        raise DispatchRejected("unsupported_version")
    key_id = normalized.get(HEADER_KEY_ID.lower())
    if not key_id:
        raise DispatchRejected("missing_key_id")
    if not _KEY_ID.fullmatch(key_id):
        raise DispatchRejected("invalid_key_id")
    if keyring is not None:
        keys = {}
        for name, material in keyring.items():
            if not isinstance(name, str) or not _KEY_ID.fullmatch(name):
                raise DispatchConfigError("invalid_key_id")
            keys[name] = validate_signing_key(material)
        if key_id not in keys:
            raise DispatchRejected("unknown_key_id")
        key = keys[key_id]
    else:
        if not isinstance(expected_key_id, str) or not _KEY_ID.fullmatch(expected_key_id):
            raise DispatchConfigError("invalid_key_id")
        if not hmac.compare_digest(key_id, expected_key_id):
            raise DispatchRejected("unknown_key_id")
        key = resolve_signing_key(signing_key)
    signature = normalized.get(HEADER_SIGNATURE.lower(), "")
    if not re.fullmatch(r"sha256=[0-9a-f]{64}", signature):
        raise DispatchRejected("invalid_signature_format")
    if not hmac.compare_digest(signature, _signature(key, raw)):
        raise DispatchRejected("invalid_signature")

    request = _parse_request(raw)
    if not hmac.compare_digest(key_id, request.key_id):
        raise DispatchRejected("key_id_mismatch")
    if not isinstance(expected_audience, str) or not hmac.compare_digest(
        request.audience.encode(), expected_audience.encode()
    ):
        raise DispatchRejected("audience_mismatch")
    if expected_action is not None and request.action != expected_action:
        raise DispatchRejected("action_mismatch")
    if expected_run_id is not None and request.run_id != str(expected_run_id):
        raise DispatchRejected("run_id_mismatch")
    if expected_run_contract_sha256 is not None and (
        not isinstance(expected_run_contract_sha256, str)
        or not hmac.compare_digest(request.run_contract_sha256.encode(), expected_run_contract_sha256.encode())
    ):
        raise DispatchRejected("run_contract_mismatch")
    # A negative grace period would evict nonces while their requests are still valid.
    if type(max_skew_seconds) is not int or not 0 <= max_skew_seconds <= MAX_DISPATCH_CLOCK_SKEW_SECONDS:
        raise DispatchConfigError("invalid_max_skew")
    if type(max_ttl_seconds) is not int or not 1 <= max_ttl_seconds <= MAX_DISPATCH_TTL_SECONDS:
        raise DispatchConfigError("invalid_max_ttl")
    ttl = request.expires_at - request.issued_at
    if ttl <= 0:
        raise DispatchRejected("invalid_ttl")
    if ttl > max_ttl_seconds:
        raise DispatchRejected("ttl_exceeded")
    current = int(time.time() if now is None else now)
    if request.issued_at > current + max_skew_seconds:
        raise DispatchRejected("issued_in_future")
    if current >= request.expires_at:
        raise DispatchRejected("expired")

    # Keep the eviction deadline stable across verifiers with different clock tolerances.
    if not replay_cache.consume(
        f"{key_id}:{request.nonce}", expires_at=request.expires_at + MAX_DISPATCH_CLOCK_SKEW_SECONDS, now=current
    ):
        raise DispatchRejected("replayed_nonce")
    return request


def verify_dispatch_for_run(
    run: DevelopmentRun,
    *,
    headers: Mapping[str, str] | Sequence[tuple[str, str]],
    body: bytes,
    replay_cache: ReplayCache,
    expected_audience: str,
    expected_action: Action | None = None,
    signing_key: bytes | str | None = None,
    keyring: Mapping[str, bytes | str] | None = None,
    expected_key_id: str = "default",
    now: float | None = None,
) -> DispatchRequest:
    # None disables the optional routing check for generic verification only.
    if run.id is None:
        raise DispatchRejected("run_id_mismatch")
    request = verify_dispatch(
        headers=headers,
        body=body,
        expected_audience=expected_audience,
        replay_cache=replay_cache,
        expected_action=expected_action,
        expected_run_id=run.id,
        expected_run_contract_sha256=_run_digest(run),
        signing_key=signing_key,
        keyring=keyring,
        expected_key_id=expected_key_id,
        now=now,
    )
    if (
        request.task_id != run.task_id
        or request.spec_sha256 != run.spec_sha256
        or request.start_commit != run.start_commit
        or request.execution_profile_id != run.execution_profile_id
    ):
        raise DispatchRejected("run_mismatch")
    return request


class WorkerExecutor(Protocol):
    """The executor derives its harness RunSpec from this verified run."""

    def start(self, run: DevelopmentRun) -> Any: ...
    def resume(self, run: DevelopmentRun) -> Any: ...
    def cancel(self, run: DevelopmentRun) -> Any: ...


@dataclass(frozen=True)
class SignedWorkerAdapter:
    adapter: WorkerExecutor
    expected_audience: str
    replay_cache: ReplayCache
    signing_key: bytes | str | None = field(default=None, repr=False)
    keyring: Mapping[str, bytes | str] | None = field(default=None, repr=False)
    expected_key_id: str = "default"

    def _verify(self, run: DevelopmentRun, action: Action, signed_dispatch: SignedDispatch | None) -> None:
        if not isinstance(signed_dispatch, SignedDispatch):
            raise DispatchRejected("signed_dispatch_required")
        verified = verify_dispatch_for_run(
            run,
            headers=signed_dispatch.headers,
            body=signed_dispatch.body,
            expected_action=action,
            expected_audience=self.expected_audience,
            replay_cache=self.replay_cache,
            signing_key=self.signing_key,
            keyring=self.keyring,
            expected_key_id=self.expected_key_id,
        )
        if verified != signed_dispatch.request:
            raise DispatchRejected("request_mismatch")

    def start(self, run: DevelopmentRun, signed_dispatch: SignedDispatch | None = None) -> Any:
        self._verify(run, "start", signed_dispatch)
        return self.adapter.start(run)

    def resume(self, run: DevelopmentRun, signed_dispatch: SignedDispatch | None = None) -> Any:
        self._verify(run, "resume", signed_dispatch)
        return self.adapter.resume(run)

    def cancel(self, run: DevelopmentRun, signed_dispatch: SignedDispatch | None = None) -> Any:
        self._verify(run, "cancel", signed_dispatch)
        return self.adapter.cancel(run)
