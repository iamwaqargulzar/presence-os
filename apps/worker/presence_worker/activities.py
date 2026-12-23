"""Activities: every side effect lives here, is idempotent, and runs inside tenant_scope.

Tenant-scoped activities are plain `def` and run on the worker's thread pool (`activity_executor`), so the
synchronous Django transaction of R0-003's tenant_context() can run inside them."""

import errno
import hashlib
import json
import logging
import os
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import uuid4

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
from presence_worker.observability import redact_exception

logger = logging.getLogger("presence.worker")
# shortcut: a fixed allowlist of known-harmless actions; the Action Broker (R1-003) replaces it with real checks.
_ALLOWED_ACTIONS = frozenset({"reference.apply"})
_MAX_CHECKPOINT_BYTES = 4096
_MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
_O_TMPFILE = getattr(os, "O_TMPFILE", 0)
_UNSUPPORTED_TMPFILE_ERRNOS = frozenset({errno.EOPNOTSUPP, errno.EINVAL, errno.EISDIR, errno.ENOENT})


def _root() -> Path:
    # shortcut: artifacts and effect records are local files; move to the object store and Postgres in R0-009/R1,
    # keeping the tenant in the key (under RLS).
    return Path(os.environ.get("PRESENCE_ARTIFACT_DIR", "var/artifacts"))


def _open_at(path: Path | str, flags: int, dir_fd: int | None = None) -> int:
    """Opens one path component. A symlink, or anything else of the wrong kind, is a ValueError."""
    try:
        return os.open(path, flags | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
    except OSError as err:
        if err.errno in (errno.ELOOP, errno.ENOTDIR, errno.ENXIO):  # symlink, not a directory, socket
            raise ValueError("storage path is a symlink or not the expected kind of file") from err
        raise


@contextmanager
def _tenant_dir(kind: str, ctx: TenantContext) -> Iterator[int]:
    """Yields a descriptor of <root>/<kind>/<tenant>. File access relative to it stays in that directory, even if a
    path component is swapped for a symlink meanwhile. Activities shield it from cancels, so descriptors do not leak."""
    root = _root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fds = [_open_at(root, os.O_RDONLY | os.O_DIRECTORY)]
    try:
        for name in (kind, str(ctx.tenant_id)):
            with suppress(FileExistsError):
                os.mkdir(name, mode=0o700, dir_fd=fds[-1])
            fds.append(_open_at(name, os.O_RDONLY | os.O_DIRECTORY, fds[-1]))
        yield fds[-1]
    finally:
        first_err: OSError | None = None
        for fd in reversed(fds):
            try:
                os.close(fd)
            except OSError as err:
                if first_err is None:
                    first_err = err
        if first_err is not None:
            raise first_err


def _read_at(dir_fd: int, name: str, *, max_bytes: int) -> bytes:
    fd = _open_at(name, os.O_RDONLY | os.O_NONBLOCK, dir_fd)  # O_NONBLOCK: opening a FIFO must not hang
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("stored object is not a regular file")
        if st.st_size > max_bytes:
            raise ValueError("stored object exceeds expected size")
        with os.fdopen(fd, "rb", closefd=False) as f:
            data = f.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("stored object exceeds expected size")
        return data
    finally:
        os.close(fd)


@contextmanager
def _staged_file(dir_fd: int, data: bytes) -> Iterator[tuple[int, str | None]]:
    """Writes and syncs `data`, closes the writable descriptor, and yields `(pin_fd, tmp_name)`.

    On Linux filesystems supporting O_TMPFILE, `tmp_name` is None and the inode has no directory entry until
    published directly from `/proc/self/fd/<pin_fd>`, eliminating temporary-name substitution races. On fallback
    filesystems, `pin_fd` stays open so callers verify the inode survived publication.
    """
    tmp: str | None = None
    fd = -1
    if _O_TMPFILE:
        try:
            fd = os.open(".", _O_TMPFILE | os.O_WRONLY, 0o600, dir_fd=dir_fd)
        except OSError as err:
            if err.errno not in _UNSUPPORTED_TMPFILE_ERRNOS:
                raise
    if fd < 0:
        tmp = f".tmp.{uuid4().hex}"
        fd = _open_at(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, dir_fd)
    pin_fd = -1
    try:
        try:
            with os.fdopen(fd, "wb", closefd=False) as f:
                f.write(data)
                f.flush()
                os.fsync(fd)
            if tmp is None:
                pin_fd = os.open(f"/proc/self/fd/{fd}", os.O_RDONLY)
            else:
                pin_fd = _open_at(tmp, os.O_RDONLY | os.O_NONBLOCK, dir_fd)
                st_w, st_r = os.fstat(fd), os.fstat(pin_fd)
                if (st_w.st_dev, st_w.st_ino) != (st_r.st_dev, st_r.st_ino):
                    raise ValueError("temporary file was substituted before publication")
        finally:
            os.close(fd)
        yield pin_fd, tmp
    finally:
        if pin_fd >= 0:
            with suppress(OSError):
                os.close(pin_fd)
        if tmp is not None:
            with suppress(FileNotFoundError):  # os.replace already moved it
                os.unlink(tmp, dir_fd=dir_fd)


def _write_atomic(dir_fd: int, name: str, data: bytes) -> None:
    with _staged_file(dir_fd, data) as (pin_fd, tmp):
        staged = tmp
        linked_tmp = False
        if staged is None:
            staged = f".tmp.{uuid4().hex}"
            os.link(f"/proc/self/fd/{pin_fd}", staged, dst_dir_fd=dir_fd, follow_symlinks=True)
            linked_tmp = True
        try:
            os.replace(staged, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            st_pin = os.fstat(pin_fd)
            st_dst = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            if (st_dst.st_dev, st_dst.st_ino) != (st_pin.st_dev, st_pin.st_ino):
                raise ValueError("temporary file was substituted before publication")
        finally:
            if linked_tmp:
                with suppress(FileNotFoundError):
                    os.unlink(staged, dir_fd=dir_fd)


def _publish_once(dir_fd: int, name: str, data: bytes) -> bool:
    """True if this call created the record, False if the same record was already there."""
    with _staged_file(dir_fd, data) as (pin_fd, tmp):
        try:  # link, not replace: it fails if the name exists, and the record appears complete or not at all
            if tmp is None:
                os.link(f"/proc/self/fd/{pin_fd}", name, dst_dir_fd=dir_fd, follow_symlinks=True)
            else:
                os.link(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
                st_pin = os.fstat(pin_fd)
                st_dst = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                if (st_dst.st_dev, st_dst.st_ino) != (st_pin.st_dev, st_pin.st_ino):
                    raise ValueError("temporary file was substituted before publication")
        except FileExistsError:
            # Records written before 2026-12-23 have no final newline.
            if _read_at(dir_fd, name, max_bytes=len(data)) not in (data, data.rstrip(b"\n")):
                raise ValueError("existing record does not match") from None
            return False
        return True


def _key_name(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _ref(data: bytes) -> ArtifactRef:
    return ArtifactRef(hashlib.sha256(data).hexdigest(), len(data))


def put_artifact(ctx: TenantContext, data: bytes) -> ArtifactRef:
    """Content-addressed per tenant: the same bytes give the same reference, and tenants never share a blob."""
    ref = _ref(data)
    with _tenant_dir("blobs", ctx) as blobs:
        _write_atomic(blobs, ref.sha256, data)
    return ref


def read_artifact(ctx: TenantContext, ref: ArtifactRef) -> bytes:
    """Reads only the given tenant's blobs, so a reference taken from another tenant finds nothing.
    FileNotFoundError if the blob is missing, ValueError if it is not exactly what the reference names."""
    # Checked again, so a caller that bypasses ArtifactRef still cannot leave the tenant's directory.
    if not isinstance(ref.sha256, str) or not SHA256_HEX.fullmatch(ref.sha256):
        raise ValueError("artifact reference is not a sha256 digest")
    if ref.size > _MAX_ARTIFACT_BYTES:
        raise ValueError("artifact exceeds maximum allowed size")
    with _tenant_dir("blobs", ctx) as blobs:
        data = _read_at(blobs, ref.sha256, max_bytes=ref.size)
    if _ref(data) != ref:
        raise ValueError("artifact does not match its reference")
    return data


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
        failure = {"duration_ms": duration_ms, "error_type": type(err).__name__, "error": redact_exception(err)}
        with suppress(Exception):  # a logging problem must not replace the activity's own error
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
        marker = _key_name(f"{activity.info().workflow_id}/{inp.request_key}")
        recorded: ArtifactRef | None = None
        try:
            with activity.shield_thread_cancel_exception():
                with _tenant_dir("checkpoints", inp.ctx) as checkpoints:
                    recorded = ArtifactRef(**json.loads(_read_at(checkpoints, marker, max_bytes=_MAX_CHECKPOINT_BYTES)))
                read_artifact(inp.ctx, recorded)
            return recorded  # an earlier attempt finished the work; do not recompute it
        except FileNotFoundError:
            pass  # no checkpoint yet, or its blob is gone: (re)build the draft
        except (ValueError, TypeError) as err:  # retrying cannot repair a bad record
            raise ApplicationError(
                "checkpoint or its artifact is corrupt", type="BadCheckpoint", non_retryable=True
            ) from err
        # Heartbeats report liveness and let a cancel reach this thread. A stage that can run longer than the
        # workflow's heartbeat_timeout must also heartbeat while it works.
        draft = build_draft(inp.request_key)
        activity.heartbeat("draft built")
        if recorded and recorded != _ref(draft):
            raise ApplicationError(
                "rebuilt artifact does not match its checkpoint", type="BadCheckpoint", non_retryable=True
            )
        with activity.shield_thread_cancel_exception():
            ref = put_artifact(inp.ctx, draft)
        activity.heartbeat("draft stored")
        with activity.shield_thread_cancel_exception(), _tenant_dir("checkpoints", inp.ctx) as checkpoints:
            _write_atomic(checkpoints, marker, json.dumps({"sha256": ref.sha256, "size": ref.size}).encode())
        return ref


@activity.defn
def apply_effect(inp: EffectInput) -> EffectResult:
    with tenant_scope(inp.ctx):
        revalidate(inp.ctx, "reference.apply")
        activity.heartbeat("authorized")
        # A cancel is raised inside this thread; the shield holds it back until the record is published or refused.
        with activity.shield_thread_cancel_exception():
            try:
                read_artifact(inp.ctx, inp.draft)
            except (ValueError, FileNotFoundError) as err:
                raise ApplicationError(
                    "artifact is corrupt or missing", type="BadArtifact", non_retryable=True
                ) from err
            try:  # creating the record is the effect; a second attempt with the same key is a no-op
                with _tenant_dir("effects", inp.ctx) as effects:
                    record = f"{inp.draft.sha256}\n".encode()
                    first_time = _publish_once(effects, _key_name(inp.idempotency_key), record)
            except ValueError as err:
                raise ApplicationError(
                    "effect record is corrupt or belongs to another artifact", type="BadEffect", non_retryable=True
                ) from err
        activity.heartbeat("effect recorded")
        return EffectResult(inp.idempotency_key, first_time)
