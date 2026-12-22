"""Secrets Broker tests (R0-008). The seeded secret must never appear in a log, trace, audit row, business table,
exception or captured prompt."""

import json
import logging
import pickle
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar

from django.db import DatabaseError, IntegrityError, connections
from django.test import SimpleTestCase, override_settings, tag
from django.utils import timezone

from presence_core import fetch_broker
from presence_core.fetch_broker import FetchRequest, fetch
from presence_core.models import SecretReference
from presence_core.observability import JsonFormatter, correlate, correlation
from presence_core.rls_testing import TENANT_A, TENANT_B, TenantIsolationTestCase
from presence_core.secret_broker import (
    OpenBaoKV,
    SecretNotFound,
    SecretUnavailable,
    SecretValue,
    create,
    resolve,
    revoke,
    secret_path,
)
from presence_core.tenancy import tenant_context

SEEDED = "sk-seeded-R0-008-do-not-leak-7d3f9a"


class MemoryStore:
    name = "openbao"

    def __init__(self) -> None:
        self.data: dict[tuple[str, int], str] = {}
        self.fail = False

    def write(self, path: str, value: str) -> int:
        if (path, 1) in self.data:
            raise SecretUnavailable("check-and-set failed")
        self.data[(path, 1)] = value
        return 1

    def read(self, path: str, version: int) -> str:
        if self.fail:
            raise SecretUnavailable("openbao unreachable")
        return self.data[(path, version)]


class SecretValueTests(SimpleTestCase):
    def test_value_never_prints_formats_or_serializes(self) -> None:
        value = SecretValue(SEEDED)
        prompt = f"Use this key: {value}. Also {value!r} and {value:>40} and %s" % value
        self.assertNotIn(SEEDED, prompt)
        self.assertNotIn(SEEDED, str([value, {"k": value}]))
        with self.assertRaises(TypeError):
            json.dumps({"key": value})
        with self.assertRaises(TypeError):
            pickle.dumps(value)
        with self.assertRaises(AttributeError):
            value._value = "x"
        self.assertEqual(value.reveal(), SEEDED)

    def test_namespace_includes_tenant_property_and_environment(self) -> None:
        paths = {
            secret_path(TENANT_A, "", "production", "smtp"),
            secret_path(TENANT_B, "", "production", "smtp"),
            secret_path(TENANT_A, "shop", "production", "smtp"),
            secret_path(TENANT_A, "", "staging", "smtp"),
        }
        self.assertEqual(len(paths), 4)


class FakeOpenBao(BaseHTTPRequestHandler):
    stored: ClassVar[dict[str, Any]] = {}
    fail: ClassVar[bool] = False

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.fail or self.headers["X-Vault-Token"] != "test-token":
            self.reply(500, {"errors": [f"cannot store {body}"]})  # echoes the value, as some errors do
            return
        if body.get("options") != {"cas": 0} or self.path in self.stored:
            self.reply(400, {"errors": ["check-and-set parameter did not match the current version"]})
            return
        self.stored[self.path] = body["data"]["value"]
        self.reply(200, {"data": {"version": 1}})

    def do_GET(self) -> None:
        path, _, query = self.path.partition("?")
        if path not in self.stored or query != "version=1":
            self.reply(404, {"errors": []})
            return
        self.reply(200, {"data": {"data": {"value": self.stored[path]}}})

    def reply(self, status: int, body: dict[str, Any]) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: Any) -> None:
        pass


class OpenBaoKVTests(SimpleTestCase):
    def test_round_trip_and_errors_hide_the_value(self) -> None:
        with ThreadingHTTPServer(("127.0.0.1", 0), FakeOpenBao) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            address = f"http://127.0.0.1:{server.server_address[1]}"
            store = OpenBaoKV(address, "test-token")
            path = secret_path(TENANT_A, "", "production", "smtp")
            self.assertEqual(store.write(path, SEEDED), 1)
            self.assertIn(f"/v1/presence/data/{path}", FakeOpenBao.stored)
            self.assertEqual(store.read(path, 1), SEEDED)
            with self.assertRaises(SecretUnavailable):
                store.write(path, "racing create")  # cas=0: the second write to a path is refused
            with self.assertRaises(SecretUnavailable) as caught:
                OpenBaoKV(address, "wrong-token").write(path, SEEDED)
            self.assertNotIn(SEEDED, str(caught.exception))
            self.assertIsNone(caught.exception.__cause__)
            server.shutdown()
        with self.assertRaises(SecretUnavailable):
            store.read(path, 1)


class CaptureAll(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []
        self.formatter_ = JsonFormatter()

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.formatter_.format(record))


@tag("integration")
class SecretBrokerTests(TenantIsolationTestCase):
    tenant_tables = ("presence_core_secretreference", "audit.tenant_event")

    def setUp(self) -> None:
        self.store = MemoryStore()
        self.capture = CaptureAll()
        root = logging.getLogger()
        self.level = root.level
        root.addHandler(self.capture)
        root.setLevel(logging.DEBUG)

    def tearDown(self) -> None:
        logging.getLogger().removeHandler(self.capture)
        logging.getLogger().setLevel(self.level)
        super().tearDown()

    def make(self, tenant: Any = TENANT_A, **fields: Any) -> SecretReference:
        defaults = {"name": "smtp", "value": SEEDED, "environment": "production", "actor": "operator:op-1"}
        return create(tenant, store=self.store, **(defaults | fields))

    def dump(self, sql: str, tenant: Any = TENANT_A) -> str:
        with tenant_context(tenant, using="migrator"), connections["migrator"].cursor() as cursor:
            cursor.execute(sql)
            return json.dumps(cursor.fetchall(), default=str)

    def test_resolve_returns_capability_and_never_leaks(self) -> None:
        with correlate(request_id="req-s", trace_id="t" * 32):
            reference = self.make()
            value = resolve(TENANT_A, reference.pk, caller="service:mailer", purpose="send digest", store=self.store)
            trace = json.dumps(correlation())
        self.assertEqual(value.reveal(), SEEDED)
        business = self.dump("SELECT * FROM presence_core_secretreference")
        audit = self.dump("SELECT * FROM audit.tenant_event")
        prompt = f"System: you are a mailer. Credentials: {value}. Reference: {reference}"
        for name, text in {
            "business table": business,
            "audit": audit,
            "logs": "\n".join(self.capture.lines),
            "trace": trace,
            "prompt": prompt,
        }.items():
            self.assertNotIn(SEEDED, text, name)
        self.assertIn('"secret.resolve"', audit)
        self.assertIn("send digest", audit)
        self.assertIn("service:mailer", audit)
        self.assertEqual(reference.path, secret_path(TENANT_A, "", "production", "smtp"))

    def test_cross_tenant_resolve_denied_and_audited(self) -> None:
        reference = self.make()
        with self.assertRaises(SecretNotFound):
            resolve(TENANT_B, reference.pk, caller="service:x", purpose="probe", store=self.store)
        self.assertIn('"denied"', self.dump("SELECT action, result FROM audit.tenant_event", TENANT_B))

    def test_same_name_in_two_tenants_and_properties_does_not_collide(self) -> None:
        a = self.make(value="value-a")
        b = self.make(TENANT_B, value="value-b")
        shop = self.make(value="value-shop", property_key="shop")
        self.assertEqual(len({a.path, b.path, shop.path}), 3)
        self.assertEqual(resolve(TENANT_B, b.pk, caller="c", purpose="p", store=self.store).reveal(), "value-b")
        self.assertEqual(resolve(TENANT_A, shop.pk, caller="c", purpose="p", store=self.store).reveal(), "value-shop")
        with self.assertRaises(ValueError):
            self.make(value="again")  # same namespace in the same tenant

    def test_revoked_and_unavailable_fail_closed(self) -> None:
        reference = self.make()
        self.store.fail = True
        with self.assertRaises(SecretUnavailable) as caught:
            resolve(TENANT_A, reference.pk, caller="c", purpose="p", store=self.store)
        self.assertNotIn(SEEDED, str(caught.exception))
        self.store.fail = False
        revoke(TENANT_A, reference.pk, actor="operator:op-1")
        with self.assertRaises(SecretNotFound):
            resolve(TENANT_A, reference.pk, caller="c", purpose="p", store=self.store)
        results = self.dump(
            "SELECT result FROM audit.tenant_event WHERE action = 'secret.resolve' ORDER BY occurred_at"
        )
        self.assertEqual(json.loads(results), [["failure"], ["denied"]])

    def test_racing_create_leaves_no_second_reference(self) -> None:
        self.store.write(secret_path(TENANT_A, "", "production", "smtp"), "the other create won")
        with self.assertRaises(SecretUnavailable):
            self.make()
        with tenant_context(TENANT_A):
            self.assertFalse(SecretReference.objects.exists())

    def test_tampered_reference_path_denied(self) -> None:
        other = self.make(TENANT_B, value="other tenant value")
        fields = {"environment": "production", "name": "smtp", "backend": self.store.name, "created_by": "t"}
        # Updates cannot change a path (M2), so the tampered row is inserted by the owner.
        reference = self.seed(TENANT_A, SecretReference, path=other.path, version=other.version, **fields)
        with self.assertRaises(SecretNotFound):
            resolve(TENANT_A, reference.pk, caller="c", purpose="p", store=self.store)

    def test_runtime_role_can_only_revoke_once(self) -> None:
        reference = self.make()
        objects = SecretReference.objects.filter(pk=reference.pk)
        forged = {"version": 2, "path": "p", "backend": "memory2", "name": "other", "created_by": "x"}
        for column, value in forged.items():
            with self.subTest(column), self.assertRaises(DatabaseError), tenant_context(TENANT_A):
                objects.update(**{column: value})
        revoke(TENANT_A, reference.pk, actor="operator:op-1")
        for value in (None, timezone.now()):
            with self.subTest(revoked_at=value), self.assertRaises(DatabaseError), tenant_context(TENANT_A):
                objects.update(revoked_at=value)
        with self.assertRaises(SecretNotFound):
            resolve(TENANT_A, reference.pk, caller="c", purpose="p", store=self.store)

    def test_revoked_secret_cannot_be_deleted_and_resurrected(self) -> None:
        reference = self.make()
        columns = ("tenant_id", "property_key", "environment", "name", "backend", "path", "version", "created_by")
        copy = {column: getattr(reference, column) for column in columns}
        revoke(TENANT_A, reference.pk, actor="operator:op-1")
        with self.assertRaisesMessage(DatabaseError, "permission denied"), tenant_context(TENANT_A):
            SecretReference.objects.filter(pk=reference.pk).delete()
        with self.assertRaises(ValueError):
            self.make()
        with self.assertRaisesMessage(IntegrityError, "secretreference_namespace"), tenant_context(TENANT_A):
            SecretReference.objects.create(**copy)  # a live row for the stored value, without going through create()
        # Aliasing property_key='' with property_key='_tenant' must be blocked by both DB constraints and resolve().
        with self.assertRaises(IntegrityError), tenant_context(TENANT_A):
            SecretReference.objects.create(**(copy | {"property_key": "_tenant"}))
        with self.assertRaisesMessage(IntegrityError, "secretreference_property_key_valid"), tenant_context(TENANT_A):
            SecretReference.objects.create(**(copy | {"property_key": "_tenant", "path": "tenants/other/path"}))
        with self.assertRaisesMessage(IntegrityError, "secretreference_tenant_path"), tenant_context(TENANT_A):
            SecretReference.objects.create(**(copy | {"name": "alias"}))
        with self.assertRaises(SecretNotFound):
            resolve(TENANT_A, reference.pk, caller="c", purpose="p", store=self.store)

    def test_resolve_rejects_invalid_namespace_defense_in_depth(self) -> None:
        """Even if a non-canonical row bypassed DB checks, resolve() still refuses to read it."""
        reference = self.make()
        revoke(TENANT_A, reference.pk, actor="operator:op-1")
        with tenant_context(TENANT_A, using="migrator"), connections["migrator"].cursor() as cursor:
            cursor.execute(
                "ALTER TABLE presence_core_secretreference DROP CONSTRAINT secretreference_property_key_valid"
            )
            cursor.execute("ALTER TABLE presence_core_secretreference DROP CONSTRAINT secretreference_tenant_path")
        try:
            aliased = self.seed(
                TENANT_A,
                SecretReference,
                property_key="_tenant",
                environment="production",
                name="smtp",
                backend=self.store.name,
                path=reference.path,
                version=reference.version,
                created_by="attacker",
            )
            with self.assertRaises(SecretNotFound):
                resolve(TENANT_A, aliased.pk, caller="c", purpose="p", store=self.store)
        finally:
            with tenant_context(TENANT_A, using="migrator"), connections["migrator"].cursor() as cursor:
                cursor.execute("DELETE FROM presence_core_secretreference WHERE property_key = '_tenant'")
                cursor.execute(
                    "ALTER TABLE presence_core_secretreference ADD CONSTRAINT secretreference_property_key_valid "
                    "CHECK (property_key = '' OR property_key ~ '^[a-z][a-z0-9_-]{0,62}$')"
                )
                cursor.execute(
                    "ALTER TABLE presence_core_secretreference ADD CONSTRAINT secretreference_tenant_path "
                    "UNIQUE (tenant_id, path)"
                )

    def test_invalid_names_rejected(self) -> None:
        for fields in ({"name": "../x"}, {"name": "A"}, {"environment": "prod"}, {"property_key": "a/b"}):
            with self.subTest(fields), self.assertRaises(ValueError):
                self.make(**fields)

    def test_secret_reference_table_isolation(self) -> None:
        self.assert_crud_isolated(
            SecretReference,
            lambda tenant: {
                "environment": "production",
                "name": "n",
                "backend": "openbao",
                "path": "p",
                "version": 1,
                "created_by": "t",
            },
            allow_delete=False,
        )


@tag("integration")
class FetchAuditTests(TenantIsolationTestCase):
    """The default recorder writes the decision to the tenant's audit ledger, or the platform ledger without one."""

    tenant_tables = ("audit.tenant_event", "audit.platform_event")

    @override_settings(PRESENCE_FETCH_DENY_NETWORKS="none")
    def test_denied_fetch_is_audited(self) -> None:
        for tenant in (TENANT_A, None):
            with self.assertRaises(fetch_broker.FetchDenied):
                fetch(
                    FetchRequest(url="http://169.254.169.254/", caller="skill:research", purpose="t", tenant_id=tenant)
                )
        with tenant_context(TENANT_A, using="migrator"), connections["migrator"].cursor() as cursor:
            cursor.execute("SELECT action, result, target, policy_decision FROM audit.tenant_event")
            self.assertEqual(cursor.fetchall(), [("fetch.decision", "denied", "169.254.169.254", "blocked_address")])
            cursor.execute("SELECT count(*) FROM audit.platform_event WHERE action = 'fetch.decision'")
            self.assertEqual(cursor.fetchone(), (1,))
