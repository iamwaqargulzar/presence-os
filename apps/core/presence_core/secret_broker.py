"""Secrets Broker (R0-008, docs/security/secrets.md).

Business tables hold a SecretReference (where the secret lives), never the value. The value lives in OpenBao
(ADR-0033) under a path namespaced by tenant, property and environment (E-022). `resolve()` returns a
SecretValue capability that will not print, log, format or serialize its value; only `reveal()` gives it, at the
point of use. Every create and resolve is audited with caller and purpose, never the value. It fails closed.
"""

import http.client
import json
import logging
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Literal, NoReturn, Protocol
from uuid import UUID

from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from presence_core.audit import AuditEvent, append_audit
from presence_core.models import SecretReference
from presence_core.tenancy import tenant_context

_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")
ENVIRONMENTS = ("production", "staging", "development")
_HIDDEN = "SecretValue(<hidden>)"


class SecretError(Exception):
    """Base class. Messages never contain a secret value."""


class SecretNotFound(SecretError):
    pass


class SecretUnavailable(SecretError):
    pass


class SecretStore(Protocol):
    name: str

    def write(self, path: str, value: str) -> int:
        """Store version 1 of a new path and return 1; fail if the path already exists."""
        ...

    def read(self, path: str, version: int) -> str: ...

    def delete(self, path: str) -> None:
        """Destroy every version of `path` and its history, so that `write` accepts the path again."""
        ...


@sensitive_variables()
def _non_empty(value: object) -> str:
    if isinstance(value, str) and value:
        return value
    del value  # with DEBUG on, Django's error report shows every local that is still set
    raise ValueError("secret value must be a non-empty string")  # never says what it was given


class SecretValue:
    """A resolved secret. str(), repr(), format(), pickling and JSON all refuse to show the value."""

    __slots__ = ("_value",)

    @sensitive_variables()
    def __init__(self, value: str) -> None:
        try:
            object.__setattr__(self, "_value", _non_empty(value))
        finally:
            value = ""

    def reveal(self) -> str:
        return _non_empty(object.__getattribute__(self, "_value"))

    def __repr__(self) -> str:
        return _HIDDEN

    __str__ = __repr__

    def __format__(self, spec: str) -> str:
        return _HIDDEN

    def __setattr__(self, name: str, value: Any) -> NoReturn:
        raise AttributeError("SecretValue is read-only")

    def __reduce__(self) -> NoReturn:
        raise TypeError("SecretValue cannot be serialized")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """OpenBao is one configured address: a redirect could carry a secret or the token to another host."""

    def redirect_request(self, req: urllib.request.Request, fp: Any, *args: Any, **kwargs: Any) -> NoReturn:
        try:
            fp.close()
        except OSError:
            pass
        raise SecretUnavailable("openbao redirect refused")


MAX_RESPONSE_BYTES = 1024 * 1024  # an OpenBao reply holds one secret; anything larger is not ours

logger = logging.getLogger("presence.secrets")


class _Request(urllib.request.Request):
    """A request with a deadline for the whole exchange; urllib's own timeout restarts on every socket operation."""

    deadline: float
    sock: socket.socket | None = None

    def cut(self) -> None:
        if self.sock is not None:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class _Connection(http.client.HTTPConnection):
    request_: _Request

    def connect(self) -> None:
        super().connect()
        # A duplicate, because TLS and urllib both detach or close the original while the connection is still in use.
        self.request_.sock = self.sock.dup()
        if time.monotonic() >= self.request_.deadline:  # the watchdog fired before there was a socket to cut
            raise TimeoutError


class _TLSConnection(http.client.HTTPSConnection, _Connection):
    """HTTPSConnection.connect() calls _Connection.connect() before the handshake, so the handshake is cut too."""


class _DeadlineHandler(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
    def do_open(self, http_class: Any, req: Any, **http_conn_args: Any) -> http.client.HTTPResponse:
        def connection(host: str, **options: Any) -> _Connection:
            tls = issubclass(http_class, http.client.HTTPSConnection)
            conn = (_TLSConnection if tls else _Connection)(host, **options)
            conn.request_ = req
            return conn

        return super().do_open(connection, req, **http_conn_args)


class OpenBaoKV:
    """OpenBao KV version 2 over its HTTP API, on the internal network only (never through the Fetch Broker,
    which denies private addresses by design). The token is the runtime's own, scoped by an OpenBao policy to
    the `presence` mount.

    Bare `sensitive_variables()` hides every local, also in the urllib and json frames below these methods, but only
    with DEBUG off. The `finally` blocks clear the locals, so a report made with DEBUG on has nothing to show."""

    name = "openbao"

    @sensitive_variables()
    def __init__(self, address: str, token: str, mount: str = "presence", timeout: float = 5.0) -> None:
        parts: Any = None
        try:
            try:
                parts = urllib.parse.urlsplit(address)
                valid = parts.scheme in ("http", "https") and bool(parts.hostname) and parts.port != 0
            except ValueError:  # its message quotes the address
                valid = False
            if not valid or "@" in parts.netloc or "?" in address or "#" in address:
                raise ValueError("invalid openbao address")
            self._origin = f"{parts.scheme}://{parts.netloc}"
            self.address = self._origin + parts.path.rstrip("/")
            self._token = SecretValue(token)
        finally:
            address = token = ""
            parts = None
        self.mount = mount
        self.timeout = timeout
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),  # never via an HTTP proxy
            _NoRedirectHandler(),
            _DeadlineHandler(),
        )

    def __repr__(self) -> str:
        return f"OpenBaoKV(address={self._origin!r}, mount={self.mount!r})"

    @sensitive_variables()
    def _call(
        self, method: str, path: str, body: dict[str, Any] | None = None, *, kind: Literal["data", "metadata"] = "data"
    ) -> dict[str, Any]:
        # `from None` everywhere: the original error's message or frames can hold the token, the input or the reply.
        request: Any = None
        response: Any = None
        raw: Any = None
        parsed: Any = None
        timer: threading.Timer | None = None
        try:
            request = _Request(
                f"{self.address}/v1/{self.mount}/{kind}/{path}",
                data=json.dumps(body).encode() if body is not None else None,
                headers={"Content-Type": "application/json"},
                method=method,
            )
            request.add_unredirected_header("X-Vault-Token", self._token.reveal())
            # shortcut: a slow DNS answer or several dead addresses can outlast the deadline before there is a socket to
            # cut; resolve through fetch_broker's DNS pool if OpenBao ever gets a name that is not local.
            request.deadline = time.monotonic() + self.timeout
            timer = threading.Timer(self.timeout, request.cut)
            timer.start()
            with self._opener.open(request, timeout=self.timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
            if time.monotonic() >= request.deadline:  # http.client reads the watchdog's cut as the end of the reply
                raise TimeoutError
            if len(raw) > MAX_RESPONSE_BYTES:
                raise SecretUnavailable("openbao response too large")
            parsed = json.loads(raw) if raw else {}  # a delete answers 204 with no body
            if not isinstance(parsed, dict):
                raise SecretUnavailable("openbao invalid response")
            return parsed
        except urllib.error.HTTPError as error:
            try:
                error.close()
            except OSError:
                pass
            raise SecretUnavailable(f"openbao returned HTTP {error.code}") from None
        except SecretUnavailable as error:  # a refused redirect: urllib's frames hold the reply's reason and Location
            raise SecretUnavailable(str(error)) from None
        except http.client.HTTPException, OSError, ValueError, RuntimeError:  # RuntimeError: no thread for the timer
            raise SecretUnavailable("openbao unreachable") from None
        finally:
            if timer is not None:
                timer.cancel()
            if request is not None and request.sock is not None:
                request.sock.close()
            body = request = response = raw = parsed = None

    @sensitive_variables()
    def write(self, path: str, value: str) -> int:
        # cas=0: OpenBao refuses the write if the path exists, so two racing creates cannot both succeed (L3).
        body: Any = {"options": {"cas": 0}, "data": {"value": value}}
        data: Any = None
        version: Any = None
        try:
            data = self._call("POST", path, body).get("data")
            version = data.get("version") if isinstance(data, dict) else None
            if not isinstance(version, int) or isinstance(version, bool) or version < 1:
                raise SecretUnavailable("openbao invalid response")
            return version
        finally:
            value = ""
            body = data = version = None

    @sensitive_variables()
    def read(self, path: str, version: int) -> str:
        outer: Any = None
        inner: Any = None
        raw_value: Any = None
        try:
            outer = self._call("GET", f"{path}?version={version}").get("data")
            inner = outer.get("data") if isinstance(outer, dict) else None
            raw_value = inner.get("value") if isinstance(inner, dict) else None
            # Empty is refused here too: SecretValue would raise ValueError, which resolve() does not audit.
            if not isinstance(raw_value, str) or not raw_value:
                raise SecretUnavailable("openbao invalid response")
            return raw_value
        finally:
            outer = inner = raw_value = None

    def delete(self, path: str) -> None:
        # The metadata, not the data: after a data delete version 1 still counts, so cas=0 would refuse every retry.
        self._call("DELETE", path, kind="metadata")


def secret_path(tenant_id: UUID, property_key: str, environment: str, name: str) -> str:
    """One namespace per tenant, property and environment, so two never share a secret by accident (E-022)."""
    return f"tenants/{tenant_id}/{property_key or '_tenant'}/{environment}/{name}"


def _audit(
    tenant_id: UUID,
    action: str,
    result: Literal["success", "denied", "failure"],
    actor: str,
    reference_id: UUID,
    **detail: str,
) -> None:
    append_audit(
        AuditEvent(
            action=action,
            result=result,
            actor=actor,
            tenant_id=tenant_id,
            target=f"secret_ref:{reference_id}",
            detail=detail,
        )
    )


def _create(
    tenant_id: UUID,
    *,
    name: str,
    value: SecretValue,
    environment: str,
    actor: str,
    store: SecretStore,
    property_key: str = "",
) -> SecretReference:
    """Store `value` in the secrets store and return the reference that business code keeps instead."""
    if not _NAME.match(name) or (property_key and not _NAME.match(property_key)) or environment not in ENVIRONMENTS:
        raise ValueError("invalid secret name, property or environment")
    with tenant_context(tenant_id):
        namespace = {"property_key": property_key, "environment": environment, "name": name}
        if SecretReference.objects.filter(**namespace).exists():
            raise ValueError("a secret with this name already exists here")
    path = secret_path(tenant_id, property_key, environment, name)
    version = store.write(path, value.reveal())
    # From here the path is ours (cas=0). A failed write is never compensated: the path may be another create's.
    try:
        with tenant_context(tenant_id):
            reference = SecretReference.objects.create(
                tenant_id=tenant_id, backend=store.name, path=path, version=version, created_by=actor, **namespace
            )
            _audit(tenant_id, "secret.create", "success", actor, reference.pk, environment=environment)
    except BaseException:
        try:
            store.delete(path)
        except Exception as error:  # the database error matters more; the type only, as a message could hold anything
            fields = {"tenant_id": str(tenant_id), "path": path, "error": type(error).__name__}
            logger.error("secret_orphaned", extra={"fields": fields})
        raise
    return reference


@sensitive_variables("value")
def create(
    tenant_id: UUID,
    *,
    name: str,
    value: str | SecretValue,
    environment: str,
    actor: str,
    store: SecretStore,
    property_key: str = "",
) -> SecretReference:
    """`_create`, with the value sealed first, so that no error below can report it.

    Call it outside a transaction: if an outer one rolls back later, the stored value stays behind."""
    try:
        sealed = SecretValue(value.reveal() if isinstance(value, SecretValue) else value)
    finally:
        value = ""
    return _create(
        tenant_id,
        name=name,
        value=sealed,
        environment=environment,
        actor=actor,
        store=store,
        property_key=property_key,
    )


def resolve(tenant_id: UUID, reference_id: UUID, *, caller: str, purpose: str, store: SecretStore) -> SecretValue:
    """The secret for `reference_id`, if it belongs to `tenant_id` and is not revoked. Every attempt is audited."""
    with tenant_context(tenant_id):
        reference = SecretReference.objects.filter(pk=reference_id).first()  # RLS hides other tenants' rows
        if reference is None or reference.revoked_at is not None:
            _audit(tenant_id, "secret.resolve", "denied", caller, reference_id, purpose=purpose)
            outcome: SecretError = SecretNotFound(str(reference_id))
        elif reference.backend != store.name or reference.path != secret_path(
            tenant_id, reference.property_key, reference.environment, reference.name
        ):
            _audit(tenant_id, "secret.resolve", "denied", caller, reference_id, purpose=purpose)
            outcome = SecretNotFound(str(reference_id))  # a reference pointing outside its own namespace
        else:
            try:
                value = SecretValue(store.read(reference.path, reference.version))
            except SecretError as error:
                _audit(tenant_id, "secret.resolve", "failure", caller, reference_id, purpose=purpose)
                outcome = error
            else:
                _audit(tenant_id, "secret.resolve", "success", caller, reference_id, purpose=purpose)
                return value
    raise outcome


def revoke(tenant_id: UUID, reference_id: UUID, *, actor: str) -> None:
    """Stop the reference resolving. Revoking the credential at its provider is the rotation runbook's step."""
    with tenant_context(tenant_id):
        if not SecretReference.objects.filter(pk=reference_id, revoked_at=None).update(revoked_at=timezone.now()):
            raise SecretNotFound(str(reference_id))
        _audit(tenant_id, "secret.revoke", "success", actor, reference_id)
