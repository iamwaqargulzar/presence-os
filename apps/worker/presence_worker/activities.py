"""Activities: every side effect lives here, is idempotent, and runs inside tenant_scope.

Tenant-scoped activities are plain `def` and run on the worker's thread pool (`activity_executor`), so the
synchronous Django transaction of R0-003's tenant_context() can run inside them."""

import hashlib
import json
import logging
import os
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from temporalio import activity
from temporalio.exceptions import ApplicationError

from presence_worker.contracts import (
    SHA256_HEX,
    ArtifactRef,
    EffectInput,
    EffectResult,
    PrepareInput,
    TenantContext,
)
from presence_worker.observability import redact

logger = logging.getLogger("presence.worker")
# shortcut: a fixed allowlist of known-harmless actions; the Action Broker (R1-003) replaces it with real checks.
_ALLOWED_ACTIONS = frozenset({"reference.apply"})


def _root() -> Path:
    # shortcut: artifacts and effect records are local files; move to the object store and Postgres in R0-009/R1,
    # keeping the tenant in the key (under RLS).
    return Path(os.environ.get("PRESENCE_ARTIFACT_DIR", "var/artifacts"))


def _key_path(kind: str, ctx: TenantContext, key: str) -> Path:
    return _root() / kind / str(ctx.tenant_id) / hashlib.sha256(key.encode()).hexdigest()


def _write_atomic(path: Path, data: bytes) -> None:
    """A crash mid-write leaves a temp file, never a truncated target."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def _blob_path(ctx: TenantContext, ref_sha256: str) -> Path:
    """Checks the digest again, so a caller that bypasses ArtifactRef still cannot leave the tenant's directory."""
    if not isinstance(ref_sha256, str) or not SHA256_HEX.fullmatch(ref_sha256):
        raise ValueError("artifact reference is not a sha256 digest")
    blobs = _root() / "blobs"
    path = blobs / str(ctx.tenant_id) / ref_sha256
    # Any symlink below blobs/ (the tenant directory or the blob itself) resolves somewhere else and is refused.
    if path.resolve() != blobs.resolve() / str(ctx.tenant_id) / ref_sha256:
        raise ValueError("artifact path leaves the tenant's directory")
    return path


def put_artifact(ctx: TenantContext, data: bytes) -> ArtifactRef:
    """Content-addressed per tenant: the same bytes give the same reference, and tenants never share a blob."""
    sha = hashlib.sha256(data).hexdigest()
    path = _blob_path(ctx, sha)
    if not path.exists():
        _write_atomic(path, data)
    return ArtifactRef(sha, len(data))


def read_artifact(ctx: TenantContext, ref: ArtifactRef) -> bytes:
    """Reads only the given tenant's blobs, so a reference taken from another tenant finds nothing."""
    # O_NOFOLLOW: a symlink planted after the check in _blob_path is refused too.
    with os.fdopen(os.open(_blob_path(ctx, ref.sha256), os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
        return f.read()


@contextmanager
def tenant_scope(ctx: TenantContext) -> Iterator[None]:
    """Everything an activity does for a tenant runs inside this scope."""
    # shortcut: only logs; no activity uses the database yet. The first one that does calls django.setup() in the
    # worker, then here presence_core.tenancy.reset_tenant_setting() and wraps the yield in tenant_context().
    info = activity.info()
    fields = {
        "workflow_id": info.workflow_id,
        "run_id": info.workflow_run_id,
        "activity": info.activity_type,
        "attempt": info.attempt,
        "tenant_id": str(ctx.tenant_id),
        "profile_id": ctx.profile_id,
        "trace_id": ctx.trace_id,
    }
    logger.info("activity_start", extra={"fields": fields})
    started = time.monotonic()
    try:
        yield
    except Exception as err:  # includes Temporal's CancelledError
        duration_ms = round((time.monotonic() - started) * 1000)
        failure = {"duration_ms": duration_ms, "error_type": type(err).__name__, "error": redact(str(err))}
        logger.warning("activity_failed", extra={"fields": {**fields, **failure}})
        raise
    duration_ms = round((time.monotonic() - started) * 1000)
    logger.info("activity_complete", extra={"fields": {**fields, "duration_ms": duration_ms}})


def revalidate(ctx: TenantContext, action: str) -> None:
    """Called before every delayed side effect, because authority may have changed while the workflow waited.
    Fails closed: an action not on the allowlist is refused until the Action Broker (R1-003) lands."""
    if action not in _ALLOWED_ACTIONS:
        raise ApplicationError(f"action {action!r} is not authorized", type="NotAuthorized", non_retryable=True)


def build_draft(request_key: str) -> bytes:
    """Stands in for an expensive stage (model call, research, rendering). Output is deliberately large."""
    return (request_key.encode() + b"\n") * ((1 << 20) // (len(request_key) + 1))


@activity.defn
def prepare_draft(inp: PrepareInput) -> ArtifactRef:
    with tenant_scope(inp.ctx):
        marker = _key_path("checkpoints", inp.ctx, f"{activity.info().workflow_id}/{inp.request_key}")
        if marker.exists():  # an earlier attempt finished the work; do not recompute it
            try:
                return ArtifactRef(**json.loads(marker.read_text()))
            except (ValueError, TypeError, KeyError) as err:  # retrying cannot repair a bad record
                raise ApplicationError(
                    "checkpoint record is unreadable", type="BadCheckpoint", non_retryable=True
                ) from err
        # Heartbeats report liveness and let a cancel reach this thread. A stage that can run longer than the
        # workflow's heartbeat_timeout must also heartbeat while it works.
        draft = build_draft(inp.request_key)
        activity.heartbeat("draft built")
        ref = put_artifact(inp.ctx, draft)
        activity.heartbeat("draft stored")
        _write_atomic(marker, json.dumps({"sha256": ref.sha256, "size": ref.size}).encode())
        return ref


@activity.defn
def apply_effect(inp: EffectInput) -> EffectResult:
    with tenant_scope(inp.ctx):
        revalidate(inp.ctx, "reference.apply")
        activity.heartbeat("authorized")
        path = _key_path("effects", inp.ctx, inp.idempotency_key)
        path.parent.mkdir(parents=True, exist_ok=True)
        # A cancel is raised inside this thread; the shield keeps it from landing between create and write.
        with activity.shield_thread_cancel_exception():
            try:  # creating the record is the effect; O_EXCL makes a second attempt with the same key a no-op
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                return EffectResult(inp.idempotency_key, first_time=False)
            with os.fdopen(fd, "w") as f:
                f.write(inp.draft.sha256)
        activity.heartbeat("effect recorded")
        return EffectResult(inp.idempotency_key, first_time=True)
