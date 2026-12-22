"""Secrets Broker (R0-008, docs/security/secrets.md).

Business tables hold a SecretReference (where the secret lives), never the value. The value lives in OpenBao
(ADR-0033) under a path namespaced by tenant, property and environment (E-022). `resolve()` returns a
SecretValue capability that will not print, log, format or serialize its value; only `reveal()` gives it, at the
point of use. Every create and resolve is audited with caller and purpose, never the value. It fails closed.
"""

import json
import re
import urllib.error
import urllib.request
from typing import Any, Literal, NoReturn, Protocol
from uuid import UUID

from django.utils import timezone

from presence_core.audit import AuditEvent, append_audit
from presence_core.models import SecretReference
from presence_core.tenancy import tenant_context

_NAME = re.compile(r"\A[a-z][a-z0-9_-]{0,62}\Z")
ENVIRONMENTS = ("production", "staging", "development")
_HIDDEN = "SecretValue(<hidden>)"


def _valid_namespace(name: str, property_key: str, environment: str) -> bool:
    return bool(_NAME.match(name) and (not property_key or _NAME.match(property_key)) and environment in ENVIRONMENTS)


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


class SecretValue:
    """A resolved secret. str(), repr(), format(), pickling and JSON all refuse to show the value."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        object.__setattr__(self, "_value", value)

    def reveal(self) -> str:
        return str(object.__getattribute__(self, "_value"))

    def __repr__(self) -> str:
        return _HIDDEN

    __str__ = __repr__

    def __format__(self, spec: str) -> str:
        return _HIDDEN

    def __setattr__(self, name: str, value: Any) -> NoReturn:
        raise AttributeError("SecretValue is read-only")

    def __reduce__(self) -> NoReturn:
        raise TypeError("SecretValue cannot be serialized")


class OpenBaoKV:
    """OpenBao KV version 2 over its HTTP API, on the internal network only (never through the Fetch Broker,
    which denies private addresses by design). The token is the runtime's own, scoped by an OpenBao policy to
    the `presence` mount."""

    name = "openbao"

    def __init__(self, address: str, token: str, mount: str = "presence", timeout: float = 5.0) -> None:
        self.address = address.rstrip("/")
        self.token = token
        self.mount = mount
        self.timeout = timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never via an HTTP proxy

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        request = urllib.request.Request(  # noqa: S310 (the address is the configured OpenBao URL)
            f"{self.address}/v1/{self.mount}/data/{path}",
            data=json.dumps(body).encode() if body is not None else None,
            headers={"X-Vault-Token": self.token, "Content-Type": "application/json"},
            method=method,
        )
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                result: dict[str, Any] = json.load(response)
                return result
        except urllib.error.HTTPError as error:
            raise SecretUnavailable(f"openbao returned HTTP {error.code}") from None  # body may echo input
        except OSError, ValueError:
            raise SecretUnavailable("openbao unreachable") from None

    def write(self, path: str, value: str) -> int:
        # cas=0: OpenBao refuses the write if the path exists, so two racing creates cannot both succeed (L3).
        body = {"options": {"cas": 0}, "data": {"value": value}}
        return int(self._call("POST", path, body)["data"]["version"])

    def read(self, path: str, version: int) -> str:
        return str(self._call("GET", f"{path}?version={version}")["data"]["data"]["value"])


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


def create(
    tenant_id: UUID,
    *,
    name: str,
    value: str,
    environment: str,
    actor: str,
    store: SecretStore,
    property_key: str = "",
) -> SecretReference:
    """Store `value` in the secrets store and return the reference that business code keeps instead."""
    if not _valid_namespace(name, property_key, environment):
        raise ValueError("invalid secret name, property or environment")
    with tenant_context(tenant_id):
        namespace = {"property_key": property_key, "environment": environment, "name": name}
        if SecretReference.objects.filter(**namespace).exists():
            raise ValueError("a secret with this name already exists here")
    path = secret_path(tenant_id, property_key, environment, name)
    version = store.write(path, value)
    with tenant_context(tenant_id):
        reference = SecretReference.objects.create(
            tenant_id=tenant_id, backend=store.name, path=path, version=version, created_by=actor, **namespace
        )
        _audit(tenant_id, "secret.create", "success", actor, reference.pk, environment=environment)
    return reference


def resolve(tenant_id: UUID, reference_id: UUID, *, caller: str, purpose: str, store: SecretStore) -> SecretValue:
    """The secret for `reference_id`, if it belongs to `tenant_id` and is not revoked. Every attempt is audited."""
    with tenant_context(tenant_id):
        reference = SecretReference.objects.filter(pk=reference_id).first()  # RLS hides other tenants' rows
        if reference is None or reference.revoked_at is not None:
            _audit(tenant_id, "secret.resolve", "denied", caller, reference_id, purpose=purpose)
            outcome: SecretError = SecretNotFound(str(reference_id))
        elif (
            not _valid_namespace(reference.name, reference.property_key, reference.environment)
            or reference.backend != store.name
            or reference.path != secret_path(tenant_id, reference.property_key, reference.environment, reference.name)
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
