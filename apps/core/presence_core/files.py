"""File quarantine pipeline (R0-008, docs/security/file-ingestion.md).

UPLOADED → QUARANTINED → TYPE_VALIDATED → LIMITS_CHECKED → SCANNED → PARSED → AVAILABLE, or REJECTED from any
step. Business code reads a file only through `read_text`/`read_original`, which refuse anything not AVAILABLE.
Each step commits on its own, so a scanner outage leaves the file where it stopped (never AVAILABLE) and
`process()` can be run again. Every read and write runs inside the tenant's context, so RLS scopes it.
"""

import hashlib
import io
import logging
import os
import re
import socket
import struct
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol
from uuid import UUID

from presence_core.audit import AuditEvent, append_audit
from presence_core.fetch_broker import EXTERNAL_UNTRUSTED
from presence_core.models import FileObject, FileState
from presence_core.tenancy import tenant_context

logger = logging.getLogger("presence.files")

MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # ADR-0033
MAX_ARCHIVE_ENTRIES = 1000
MAX_EXPANDED_BYTES = 100 * 1024 * 1024
MAX_EXPANSION_RATIO = 100
# Supported types in R0, by detected type: the extensions and declared MIME types that must agree with it.
SUPPORTED = {
    "text/plain": ({".txt", ".md", ".csv"}, {"text/plain", "text/markdown", "text/csv"}),
    "application/zip": ({".zip"}, {"application/zip", "application/x-zip-compressed"}),
}
_ZIP_MAGIC = (b"PK\x03\x04", b"PK\x05\x06")
_KEY = re.compile(r"^[0-9a-f-]{36}/[0-9a-f-]{36}(\.text)?$")


class FileNotAvailable(Exception):
    """The file does not exist for this tenant, or has not reached AVAILABLE."""


class ScannerUnavailable(Exception):
    pass


class ObjectStore(Protocol):
    def put(self, key: str, data: bytes) -> None: ...
    def get(self, key: str) -> bytes: ...


class Scanner(Protocol):
    def scan(self, data: bytes) -> tuple[str | None, str]:
        """Return (signature name or None if clean, scanner version). Raise ScannerUnavailable on any error."""
        ...


class LocalObjectStore:
    """Files in a directory outside any web root, named only by generated IDs.

    shortcut: local directory, not S3. ADR-0033 puts objects in Garage behind the S3 API; an S3 adapter with the
    same two methods replaces this when the Garage service is deployed (R0-009/R1).
    """

    def __init__(self, root: Path) -> None:
        if not root.is_absolute():
            raise ValueError("object store root must be absolute")
        self.root = root

    def _path(self, key: str) -> Path:
        if not _KEY.match(key):
            raise ValueError("invalid object key")
        return self.root / key

    def put(self, key: str, data: bytes) -> None:
        path = self._path(key)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # O_EXCL: an object is written once and never replaced.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(data)

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()


class ClamdScanner:
    """ClamAV daemon over TCP (INSTREAM). ClamAV runs as its own service (ADR-0033); its StreamMaxLength must be
    at least MAX_UPLOAD_BYTES."""

    def __init__(self, host: str, port: int = 3310, timeout: float = 60.0) -> None:
        self.address = (host, port)
        self.timeout = timeout

    def _command(self, command: bytes, payload: bytes = b"") -> str:
        try:
            with socket.create_connection(self.address, timeout=self.timeout) as sock:
                sock.sendall(b"z" + command + b"\0")
                for start in range(0, len(payload), 65536):
                    chunk = payload[start : start + 65536]
                    sock.sendall(struct.pack(">I", len(chunk)) + chunk)
                if command == b"INSTREAM":
                    sock.sendall(struct.pack(">I", 0))
                reply = b""
                while not reply.endswith(b"\0") and (part := sock.recv(4096)):
                    reply += part
        except OSError:
            raise ScannerUnavailable("clamd unreachable") from None
        return reply.rstrip(b"\0").decode("utf-8", "replace")

    def scan(self, data: bytes) -> tuple[str | None, str]:
        version = self._command(b"VERSION")
        reply = self._command(b"INSTREAM", data)
        if reply.endswith(" OK"):
            return None, version
        if reply.endswith(" FOUND"):
            return reply.removeprefix("stream: ").removesuffix(" FOUND"), version
        raise ScannerUnavailable("clamd error")  # the reply may echo input; it is not logged


@dataclass(frozen=True)
class UntrustedText:
    """Text extracted from an upload. It is data: it never grants permission or changes policy."""

    text: str
    source: str
    trust_label: str = field(default=EXTERNAL_UNTRUSTED, init=False)  # no caller can mark it trusted


def _key(file: FileObject, suffix: str = "") -> str:
    return f"{file.tenant_id}/{file.id}{suffix}"


def _transition(file: FileObject, to: FileState, actor: str, **fields: str) -> None:
    """Move `file` one step, only from the state it was read in (concurrent processing cannot skip a step)."""
    previous = file.state
    with tenant_context(file.tenant_id):
        moved = FileObject.objects.filter(pk=file.pk, state=previous).update(state=to, **fields)
        if not moved:
            raise RuntimeError("file changed state concurrently")
        detail = {"from": previous, "to": str(to), **fields}
        append_audit(
            AuditEvent(
                action="file.state",
                result="denied" if to == FileState.REJECTED else "success",
                actor=actor,
                tenant_id=file.tenant_id,
                target=f"file:{file.pk}",
                detail=detail,
            )
        )
    logger.info("file_state", extra={"fields": {"file_id": str(file.pk), **detail}})
    file.state = to
    for name, value in fields.items():
        setattr(file, name, value)


def submit(tenant_id: UUID, name: str, declared_type: str, data: bytes, store: ObjectStore, actor: str) -> UUID:
    """Store an upload in quarantine and return its ID. Nothing can read it until `process()` makes it AVAILABLE."""
    with tenant_context(tenant_id):
        file = FileObject.objects.create(
            tenant_id=tenant_id,
            declared_name=name[:255],
            declared_type=declared_type[:100],
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
        )
    if len(data) > MAX_UPLOAD_BYTES:
        _transition(file, FileState.REJECTED, actor, rejection_reason="too_large")  # the bytes are never stored
        return file.pk
    store.put(_key(file), data)
    _transition(file, FileState.QUARANTINED, actor)
    return file.pk


def detect_type(data: bytes) -> str | None:
    """Type from content, never from the name. None: not a supported type."""
    if data.startswith(_ZIP_MAGIC):
        return "application/zip"
    if b"\0" in data:
        return None
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return "text/plain"


def _check_archive(data: bytes) -> str | None:
    """Rejection reason for a zip that is unsafe to expand, or None. Counts real bytes, not the declared sizes."""
    limit = min(MAX_EXPANDED_BYTES, MAX_EXPANSION_RATIO * len(data))
    expanded = 0
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ARCHIVE_ENTRIES:
                return "archive_entries"
            for entry in entries:
                if entry.flag_bits & 0x1:
                    return "archive_encrypted"
                with archive.open(entry) as member:
                    first = True
                    while chunk := member.read(65536):
                        if first and chunk.startswith(_ZIP_MAGIC):
                            return "archive_nested"
                        first = False
                        expanded += len(chunk)
                        if expanded > limit:
                            return "archive_expansion"
    except zipfile.BadZipFile, NotImplementedError, EOFError, ValueError, zlib.error:
        return "archive_corrupt"
    return None


def _extract_text(detected: str, data: bytes) -> str:
    """shortcut: parses in-process with the standard library (text and zip only); risky formats get a sandboxed
    parser (ADR-0016) when they are added."""
    if detected == "text/plain":
        return data.decode("utf-8")
    parts = []
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for entry in archive.infolist():
            content = archive.read(entry)
            if (
                detect_type(content) == "text/plain"
                and Path(entry.filename).suffix.lower() in SUPPORTED["text/plain"][0]
            ):
                parts.append(content.decode("utf-8"))
    return "\n".join(parts)


def process(tenant_id: UUID, file_id: UUID, store: ObjectStore, scanner: Scanner, actor: str) -> FileState:
    """Run the remaining pipeline steps. Raises ScannerUnavailable (file stays before SCANNED) to retry later."""
    with tenant_context(tenant_id):
        file = FileObject.objects.get(pk=file_id)
    if file.state in (FileState.AVAILABLE, FileState.REJECTED, FileState.UPLOADED):
        return FileState(file.state)
    data = store.get(_key(file))
    if hashlib.sha256(data).hexdigest() != file.sha256:
        _transition(file, FileState.REJECTED, actor, rejection_reason="hash_mismatch")
        return FileState.REJECTED

    def reject(reason: str) -> FileState:
        _transition(file, FileState.REJECTED, actor, rejection_reason=reason)
        return FileState.REJECTED

    detected = detect_type(data)
    if file.state == FileState.QUARANTINED:
        if detected is None:
            return reject("unsupported_type")
        extensions, mime_types = SUPPORTED[detected]
        if Path(file.declared_name).suffix.lower() not in extensions or file.declared_type not in mime_types:
            return reject("type_mismatch")
        _transition(file, FileState.TYPE_VALIDATED, actor, detected_type=detected)
    if file.state == FileState.TYPE_VALIDATED:
        if detected == "application/zip" and (reason := _check_archive(data)):
            return reject(reason)
        _transition(file, FileState.LIMITS_CHECKED, actor)
    if file.state == FileState.LIMITS_CHECKED:
        signature, version = scanner.scan(data)
        if signature:
            _transition(file, FileState.REJECTED, actor, rejection_reason="malware", scan_version=version[:200])
            logger.warning("file_malware", extra={"fields": {"file_id": str(file.pk), "signature": signature[:200]}})
            return FileState.REJECTED
        _transition(file, FileState.SCANNED, actor, scan_version=version[:200])
    if file.state == FileState.SCANNED:
        try:
            text = _extract_text(file.detected_type, data)
        except UnicodeDecodeError, zipfile.BadZipFile:
            return reject("parse_failed")
        try:
            store.put(_key(file, ".text"), text.encode("utf-8"))
        except FileExistsError:
            pass  # an earlier run stored the text and stopped before recording PARSED
        _transition(file, FileState.PARSED, actor)
    _transition(file, FileState.AVAILABLE, actor)
    return FileState.AVAILABLE


def _available(tenant_id: UUID, file_id: UUID) -> FileObject:
    with tenant_context(tenant_id):
        file = FileObject.objects.filter(pk=file_id).first()  # RLS: another tenant's file is simply absent
    if file is None or file.state != FileState.AVAILABLE:
        raise FileNotAvailable(str(file_id))
    return file


def read_text(tenant_id: UUID, file_id: UUID, store: ObjectStore) -> UntrustedText:
    file = _available(tenant_id, file_id)
    return UntrustedText(store.get(_key(file, ".text")).decode("utf-8"), source=f"file:{file.pk}")


def read_original(tenant_id: UUID, file_id: UUID, store: ObjectStore) -> tuple[bytes, str]:
    """The original bytes and the detected type. Anything serving them sets Content-Disposition: attachment and
    X-Content-Type-Options: nosniff, so an upload is never rendered as a page or run as a script."""
    file = _available(tenant_id, file_id)
    return store.get(_key(file)), file.detected_type
