"""Controller-to-worker dispatch (E-093). Verify the original headers and bytes before acting.

Nothing in production calls this yet. Wiring controller.py:launch_worker to SignedWorkerAdapter, and
controller.py:execute_gate_policy to require_pinned_gate_policy, is intentionally sequenced after PRs #14 and #20
merge, so that controller.py stays free of conflicts across PRs #14, #20 and #21. The remote-dispatch part of E-093
stays open until that integration lands.
"""

import hashlib
import heapq
import hmac
import json
import math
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
from django.db.models import Q

from presence_core.devctl.adapters import ADAPTERS, ProcessWorkerAdapter, kill_run_processes

if TYPE_CHECKING:
    from presence_core.devctl.contracts import RunSpec
    from presence_core.devctl.controller import Config, GatePolicy
    from presence_core.devctl.models import DevelopmentRun

DISPATCH_VERSION = "v1"
DOMAIN_PREFIX = b"presence-devctl-dispatch-v1\n"
NONCE_DOMAIN_PREFIX = b"presence-dispatch-nonce-v1\n"
HIGH_WATER_DOMAIN_PREFIX = b"presence-dispatch-high-water-v1\n"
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
DISPATCH_HIGH_WATER_PREFIX = "dh:"
NEVER_EXPIRES = datetime(9999, 1, 1, tzinfo=UTC)  # clearsessions must not remove the high-water row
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
    def consume(
        self,
        key: str,
        expires_at: int,
        *,
        now: int,
        dispatch_expires_at: int | None = None,
        now_exact: float | None = None,
    ) -> bool: ...


class MemoryReplayCache:
    """Single-process cache. Multiple verifiers must share a DatabaseReplayCache."""

    def __init__(self, max_entries: int = 10_000) -> None:
        self._limit = max_entries
        self._lock = threading.Lock()
        self._high_water_now: int = 0
        self._live: set[str] = set()
        self._expiry: list[tuple[int, str]] = []

    def consume(
        self,
        key: str,
        expires_at: int,
        *,
        now: int,
        dispatch_expires_at: int | None = None,
        now_exact: float | None = None,
    ) -> bool:
        effective_expiry = expires_at if dispatch_expires_at is None else min(expires_at, dispatch_expires_at)
        started = time.monotonic()
        with self._lock:
            elapsed = max(0.0, time.monotonic() - started)
            exact_now = (float(now) if now_exact is None else now_exact) + elapsed
            effective_now = max(int(exact_now), self._high_water_now)
            self._high_water_now = effective_now
            if effective_expiry <= exact_now or effective_expiry <= effective_now:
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

    Rows live in Django's session table with non-session numeric data (the retention deadline), so they hold no
    login and decode as empty dicts. Both nonce rows and the high-water mark use NEVER_EXPIRES as `expire_date`,
    so Django's `clearsessions` never removes a nonce without advancing the high-water mark: only `_advance()`
    and `prune_expired()` delete expired nonces, atomically alongside updating the mark.

    A session cookie that names a row can flush it, so row keys are HMACs under the dispatch signing key, never
    SECRET_KEY. All verifiers need the same key. Changing it forgets live nonces: stop dispatching first and wait
    MAX_DISPATCH_TTL_SECONDS + MAX_DISPATCH_CLOCK_SKEW_SECONDS.

    One more row holds the high-water mark: the latest time any verifier has seen, which is also the cutoff up to
    which nonces were pruned. It only moves forward, and anything that expires at or before it is refused, so a
    clock that steps back cannot revive a pruned nonce. A clock that once ran fast therefore blocks dispatches until
    real time passes the mark; changing the signing key starts a new one.
    """

    def __init__(self, *, signing_key: bytes | str | None = None, using: str = DEFAULT_DB_ALIAS) -> None:
        self._mac_key = resolve_signing_key(signing_key)
        self.using = using
        self._high_water_key = self._row_key(DISPATCH_HIGH_WATER_PREFIX, HIGH_WATER_DOMAIN_PREFIX)

    def _row_key(self, prefix: str, message: bytes) -> str:
        return prefix + hmac.new(self._mac_key, message, hashlib.sha256).hexdigest()[:36]

    def _require_autocommit(self) -> None:
        # durable=True catches an open atomic block, but not autocommit turned off by hand: there it only makes a
        # savepoint, and the caller's rollback would make the nonce usable again.
        if not transaction.get_autocommit(using=self.using):
            raise DispatchConfigError("replay_cache_requires_autocommit")

    def _advance(self, now: int, *, now_exact: float | None = None) -> tuple[int, float, int]:
        """Lock the mark, raise it to `now`, prune what expired by then. Returns mark, exact time and rows pruned."""
        rows = Session.objects.using(self.using)
        started = time.monotonic()
        row, _ = rows.select_for_update().get_or_create(
            session_key=self._high_water_key,
            defaults={"session_data": str(now), "expire_date": NEVER_EXPIRES},
        )
        # Waiting for the lock takes time too. Keep sub-second precision so separate truncations cannot mask expiry.
        elapsed = max(0.0, time.monotonic() - started)
        exact_now = (float(now) if now_exact is None else now_exact) + elapsed
        mark = max(int(exact_now), int(row.session_data))
        if mark > int(row.session_data):
            row.session_data = str(mark)
            row.save(using=self.using, update_fields=["session_data"])
        cutoff_str = f"{mark:020d}"
        cutoff_dt = datetime.fromtimestamp(mark, tz=UTC)
        # Prune both new fixed-width-deadline rows (expire_date=NEVER_EXPIRES) and any legacy rows with expire_date.
        pruned, _ = (
            rows.filter(session_key__startswith=DISPATCH_NONCE_PREFIX)
            .filter(Q(session_data__gt="", session_data__lte=cutoff_str) | Q(expire_date__lte=cutoff_dt))
            .delete()
        )
        return mark, exact_now, pruned

    def consume(
        self,
        key: str,
        expires_at: int,
        *,
        now: int,
        dispatch_expires_at: int | None = None,
        now_exact: float | None = None,
    ) -> bool:
        if not isinstance(key, str) or not key or type(expires_at) is not int or type(now) is not int:
            return False
        if dispatch_expires_at is not None and type(dispatch_expires_at) is not int:
            return False
        if now_exact is not None and (
            isinstance(now_exact, bool) or not isinstance(now_exact, int | float) or not math.isfinite(now_exact)
        ):
            return False
        effective_expiry = expires_at if dispatch_expires_at is None else min(expires_at, dispatch_expires_at)
        initial_exact = float(now) if now_exact is None else float(now_exact)
        if effective_expiry <= initial_exact or effective_expiry <= now:
            return False
        self._require_autocommit()
        with transaction.atomic(durable=True, using=self.using):
            mark, exact_now, _ = self._advance(now, now_exact=initial_exact)
            # Recheck the actual dispatch expiry (including fractional lock wait) after lock acquisition.
            if effective_expiry <= exact_now or effective_expiry <= mark:
                return False
            _, created = Session.objects.using(self.using).get_or_create(
                session_key=self._row_key(DISPATCH_NONCE_PREFIX, NONCE_DOMAIN_PREFIX + key.encode("utf-8")),
                defaults={"session_data": f"{expires_at:020d}", "expire_date": NEVER_EXPIRES},
            )
        return bool(created)

    def prune_expired(self, *, now: int | None = None) -> int:
        """Prune without a claim. This also moves the high-water mark to `now`."""
        self._require_autocommit()
        with transaction.atomic(durable=True, using=self.using):
            return self._advance(int(time.time()) if now is None else now)[2]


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
    spec_path: str,
    sandbox_profile_id: str,
    worker_session_id: str,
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


def _validate_run_for_action(run: DevelopmentRun, action: Action) -> None:
    """Refuse to sign or execute a run whose pinned fields are empty or malformed."""
    if type(run.profile_revision) is not int or run.profile_revision <= 0:
        raise DispatchRejected("invalid_profile_revision")
    if not isinstance(run.pins, Mapping) or not run.pins:
        raise DispatchRejected("invalid_pins")
    paths = run.allowed_paths
    if (
        not isinstance(paths, Sequence)
        or isinstance(paths, str | bytes)
        or not paths
        or any(not isinstance(p, str) or not p.strip() or not p.isprintable() for p in paths)
    ):
        raise DispatchRejected("invalid_allowed_paths")
    path = run.spec_path
    if (
        not isinstance(path, str)
        or not path.isprintable()
        or path != path.strip()
        or "\\" in path
        # An empty part is an empty path, a leading, trailing or double slash.
        or any(not part.strip() or part in (".", "..") for part in path.split("/"))
    ):
        raise DispatchRejected("invalid_spec_path")
    # R0-012 names sandbox profiles "<id>@<revision>".
    if not _matches(run.sandbox_profile_id, r"[A-Za-z0-9][A-Za-z0-9._@-]{0,99}"):
        raise DispatchRejected("invalid_sandbox_profile_id")
    policy = run.gate_policy_id
    if not isinstance(policy, str) or not policy.strip() or not policy.isprintable():
        raise DispatchRejected("invalid_gate_policy_id")
    if type(run.gate_policy_revision) is not int or run.gate_policy_revision <= 0:
        raise DispatchRejected("invalid_gate_policy_revision")
    session = run.worker_session_id
    if not isinstance(session, str) or not session.isprintable():
        raise DispatchRejected("invalid_worker_session_id")
    if action == "start" and session != "":
        raise DispatchRejected("invalid_worker_session_id")
    if action == "resume" and not session.strip():
        raise DispatchRejected("invalid_worker_session_id")
    if action == "cancel" and session != "" and not session.strip():
        raise DispatchRejected("invalid_worker_session_id")


def require_pinned_gate_policy(run: DevelopmentRun, gate_policies: Mapping[str, GatePolicy]) -> GatePolicy:
    """The configured gate policy, only if it is still the revision this run was signed and stored with."""
    policy = gate_policies.get(run.gate_policy_id)
    if policy is None:
        raise DispatchRejected("unknown_gate_policy")
    if type(policy.revision) is not int or policy.revision != run.gate_policy_revision:
        raise DispatchRejected("gate_policy_revision_mismatch")
    return policy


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
        spec_path=run.spec_path,
        sandbox_profile_id=run.sandbox_profile_id,
        worker_session_id=run.worker_session_id,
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
    _validate_run_for_action(run, action)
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
    exact_now = time.time() if now is None else float(now)
    current = int(exact_now)
    if request.issued_at > exact_now + max_skew_seconds:
        raise DispatchRejected("issued_in_future")
    if exact_now >= request.expires_at:
        raise DispatchRejected("expired")

    # Keep the eviction deadline stable across verifiers with different clock tolerances, while still
    # enforcing the real dispatch expiry (including sub-second lock wait) inside the replay cache.
    if not replay_cache.consume(
        f"{key_id}:{request.nonce}",
        expires_at=request.expires_at + MAX_DISPATCH_CLOCK_SKEW_SECONDS,
        now=current,
        dispatch_expires_at=request.expires_at,
        now_exact=exact_now,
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
    expected_action: Action,
    signing_key: bytes | str | None = None,
    keyring: Mapping[str, bytes | str] | None = None,
    expected_key_id: str = "default",
    now: float | None = None,
) -> DispatchRequest:
    # None disables the optional routing check for generic verification only.
    if run.id is None:
        raise DispatchRejected("run_id_mismatch")
    _validate_run_for_action(run, expected_action)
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
class SignedProcessExecutor:
    """Runs verified DevelopmentRuns on the harness process adapters, which take a RunSpec instead of a run.

    Call it only through SignedWorkerAdapter: it checks no signature itself. The lease, the operator approval and the
    protected-path check of the workspace stay with controller.py:launch_worker; see the module docstring.
    """

    config: Config
    # Whoever monitors a worker reads it here and removes it when it ends, as Controller.workers does.
    workers: dict[uuid.UUID, ProcessWorkerAdapter] = field(default_factory=dict)
    _guard: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _run_locks: dict[uuid.UUID, threading.Lock] = field(default_factory=dict, init=False, repr=False)

    def _lock_for(self, run_id: uuid.UUID) -> threading.Lock:
        with self._guard:
            lock = self._run_locks.get(run_id)
            if lock is None:
                lock = threading.Lock()
                self._run_locks[run_id] = lock
            return lock

    def _spec(self, run: DevelopmentRun) -> RunSpec:
        from presence_core.devctl.controller import Controller  # controller.py will import this module

        spec = Controller(self.config)._spec(run)
        if hashlib.sha256(spec.task_contract.encode()).hexdigest() != run.spec_sha256:
            raise DispatchRejected("spec_sha256_mismatch")
        return spec

    def _new_worker(self, run: DevelopmentRun) -> ProcessWorkerAdapter:
        if run.id in self.workers:
            raise DispatchRejected("worker_already_running")  # E-027: never a second worker for one run
        harness = run.pins["harness"]
        return ADAPTERS[harness](self.config.harness_commands[harness])

    def start(self, run: DevelopmentRun) -> str:
        with self._lock_for(run.id):
            worker = self._new_worker(run)
            session_id = worker.start(self._spec(run))
            self.workers[run.id] = worker
            return session_id

    def resume(self, run: DevelopmentRun) -> str:
        with self._lock_for(run.id):
            worker = self._new_worker(run)
            session_id = worker.resume(self._spec(run), run.worker_session_id)
            self.workers[run.id] = worker
            return session_id

    def cancel(self, run: DevelopmentRun) -> bool:
        """True when no process of the run survives, including one that an earlier executor process started."""
        with self._lock_for(run.id):
            worker = self.workers.get(run.id)
            if worker is not None:
                stopped = worker.stop_tree()
            else:
                # Never trust unsigned worker_host/process_group_id fields: match processes solely by the
                # verified run ID marker in /proc/<pid>/environ.
                stopped = kill_run_processes(str(run.id), None)
            if stopped:
                self.workers.pop(run.id, None)
            return stopped


@dataclass(frozen=True)
class SignedWorkerAdapter:
    adapter: WorkerExecutor
    expected_audience: str
    replay_cache: ReplayCache
    gate_policies: Mapping[str, GatePolicy]
    signing_key: bytes | str | None = field(default=None, repr=False)
    keyring: Mapping[str, bytes | str] | None = field(default=None, repr=False)
    expected_key_id: str = "default"

    def _verify(self, run: DevelopmentRun, action: Action, signed_dispatch: SignedDispatch | None) -> None:
        if not isinstance(signed_dispatch, SignedDispatch):
            raise DispatchRejected("signed_dispatch_required")
        if action != "cancel":  # a changed gate policy must never keep a worker from being stopped
            require_pinned_gate_policy(run, self.gate_policies)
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
