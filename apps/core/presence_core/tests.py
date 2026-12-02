import io
import json
import logging
import os
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.db import DatabaseError, connections, transaction
from django.test import SimpleTestCase, tag

from presence_core.apps import check_no_runtime_migrator
from presence_core.audit import AuditEvent, append_audit
from presence_core.models import RlsFixtureChild, RlsFixtureParent
from presence_core.observability import REDACTED, JsonFormatter, correlate, redact
from presence_core.rls_testing import TENANT_A, TENANT_B, TenantIsolationTestCase, forbidden_db_access
from presence_core.tenancy import current_tenant_id, protect_tenant_table, tenant_context, unprotected_tenant_tables


class HealthTests(SimpleTestCase):
    def test_health_responds_ok_with_nothing_else(self) -> None:
        response = self.client.get("/healthz")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    def test_health_rejects_writes(self) -> None:
        self.assertEqual(self.client.post("/healthz").status_code, 405)


class RequestIdTests(SimpleTestCase):
    def test_generates_request_id_and_logs_json(self) -> None:
        with self.assertLogs("presence.request", level="INFO") as logs:
            response = self.client.get("/healthz")
        request_id = response["X-Request-ID"]
        self.assertRegex(request_id, r"^[0-9a-f]{32}$")
        record = logs.records[0]
        self.assertEqual(record.fields["status"], 200)  # type: ignore[attr-defined]
        line = json.loads(JsonFormatter().format(record))
        self.assertEqual(line["path"], "/healthz")

    def test_keeps_safe_incoming_id(self) -> None:
        response = self.client.get("/healthz", headers={"X-Request-ID": "abc-123"})
        self.assertEqual(response["X-Request-ID"], "abc-123")

    def test_replaces_unsafe_incoming_id(self) -> None:
        response = self.client.get("/healthz", headers={"X-Request-ID": 'x"\n{"forged":1}'})
        self.assertRegex(response["X-Request-ID"], r"^[0-9a-f]{32}$")

    def test_formatter_output_is_one_json_line(self) -> None:
        record = logging.LogRecord("t", logging.INFO, __file__, 1, "a\nb", None, None)
        out = JsonFormatter().format(record)
        self.assertNotIn("\n", out)
        self.assertEqual(json.loads(out)["msg"], "a\nb")


# Credential-shaped test values, generated for these tests only; none is a real secret.
SEEDED_SECRETS = {
    "bearer": "Bearer abcDEF123456ghiJKL7890",
    "password": "hunter2-not-real",
    "cookie": "sessionid=s3ss10nv4lu3notreal",
    "api_key": "sk-test" + "0123456789abcdefXYZ",
    "email": "jane.doe@example.com",
}
SEEDED_TEXT = (
    f"Authorization: {SEEDED_SECRETS['bearer']} password={SEEDED_SECRETS['password']} "
    f"Cookie: {SEEDED_SECRETS['cookie']}\nkey {SEEDED_SECRETS['api_key']} from {SEEDED_SECRETS['email']}"
)


def assert_clean(test: SimpleTestCase, text: str) -> None:
    for name, secret in SEEDED_SECRETS.items():
        test.assertNotIn(secret.split()[-1].split("=")[-1], text, name)


@contextmanager
def json_logs(name: str) -> Iterator[io.StringIO]:
    """Capture `name`'s log lines as the JsonFormatter writes them, at emit time (correlation is live then)."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logging.getLogger(name).addHandler(handler)
    try:
        yield stream
    finally:
        logging.getLogger(name).removeHandler(handler)


class RedactionTests(SimpleTestCase):
    def test_log_line_redacts_message_fields_and_exceptions(self) -> None:
        try:
            raise ValueError(SEEDED_TEXT)
        except ValueError:
            record = logging.LogRecord("t", logging.ERROR, __file__, 1, SEEDED_TEXT, None, sys.exc_info())
        record.fields = {"password": SEEDED_SECRETS["password"], "headers": {"Cookie": SEEDED_SECRETS["cookie"]}}
        line = JsonFormatter().format(record)
        assert_clean(self, line)
        entry = json.loads(line)
        self.assertEqual(entry["password"], REDACTED)
        self.assertEqual(entry["headers"], {"Cookie": REDACTED})
        self.assertGreaterEqual(entry["redactions"], 7)

    def test_common_secret_shapes_are_redacted(self) -> None:
        # (text, the secret part that must disappear); built from fragments so no scanner mistakes them for real.
        cases = [
            ('{"password": "hunter2xyz"}', "hunter2xyz"),
            ('{"access_token":"' + "abcdefgh" + '12345"}', "abcdefgh12345"),
            ("Authorization: Token " + "abcdef0123456789", "abcdef0123456789"),
            ("authorization=" + "abcdef0123456789", "abcdef0123456789"),
            ("GET /callback?state=x&code=" + "4/0AeanS0bTestOnly", "4/0AeanS0bTestOnly"),
            ("code=" + "4/0AeanS0bTestOnly", "4/0AeanS0bTestOnly"),
            ("saw 4/0A" + "eanS0bTestOnlyValue in body", "eanS0bTestOnlyValue"),
            ("refresh " + "1//0gAbCdEfGhIjKlMnOpQrStUv", "0gAbCdEfGhIjKlMnOpQrStUv"),
            ("access ya29." + "a0TestOnlyValue", "a0TestOnlyValue"),
            ('{"refresh": "' + "r3fr3shTestOnly" + '"}', "r3fr3shTestOnly"),
            ("postgres://presence:" + "s3cretpw" + "@localhost:5432/db", "s3cretpw"),
            ("https://bucket/obj?X-Amz-Signature=" + "deadbeef0123", "deadbeef0123"),
        ]
        for text, secret in cases:
            with self.subTest(text=text):
                out, hits = redact(text)
                self.assertNotIn(secret, out)
                self.assertGreater(hits, 0)
        self.assertEqual(redact({"refresh_ttl": 60, "x_amz_signature": "abc"})[0]["x_amz_signature"], REDACTED)

    def test_non_text_values_are_redacted_through_their_text_form(self) -> None:
        secret = SEEDED_SECRETS["password"]
        out, hits = redact({"raw": ("password=" + secret).encode(), "set": {"password=" + secret}})
        self.assertNotIn(secret, json.dumps(out))
        self.assertEqual(hits, 2)
        line = JsonFormatter().format(self.record({"raw": ("password=" + secret).encode()}))
        self.assertNotIn(secret, line)

    def test_fields_cannot_overwrite_reserved_keys(self) -> None:
        record = self.record({"msg": "forged", "level": "CRITICAL", "request_id": "forged", "redactions": 0})
        with correlate(request_id="req-1"):
            entry = json.loads(JsonFormatter().format(record))
        self.assertEqual((entry["msg"], entry["level"], entry["request_id"]), ("real", "INFO", "req-1"))
        self.assertNotIn("redactions", entry)

    def record(self, fields: dict[str, Any]) -> logging.LogRecord:
        record = logging.LogRecord("t", logging.INFO, __file__, 1, "real", None, None)
        record.fields = fields
        return record

    def test_ordinary_values_are_kept(self) -> None:
        value = {"path": "/healthz", "status": 200, "password": None, "note": "user 42 signed in"}
        self.assertEqual(redact(value), (value, 0))


class CorrelationTests(SimpleTestCase):
    TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"

    def test_continues_valid_incoming_trace(self) -> None:
        with json_logs("presence.request") as logs:
            response = self.client.get("/healthz", headers={"traceparent": f"00-{self.TRACE}-00f067aa0ba902b7-01"})
        self.assertRegex(response["traceparent"], rf"^00-{self.TRACE}-[0-9a-f]{{16}}-01$")
        line = json.loads(logs.getvalue())
        self.assertEqual(line["trace_id"], self.TRACE)
        self.assertEqual(line["request_id"], response["X-Request-ID"])

    def test_replaces_missing_or_invalid_trace(self) -> None:
        for header in (
            "",
            "00-" + "0" * 32 + "-00f067aa0ba902b7-01",
            "zz-bad\n",
            f"00-{self.TRACE}-00f067aa0ba902b7-01\n",
        ):
            response = self.client.get("/healthz", headers={"traceparent": header} if header else {})
            self.assertRegex(response["traceparent"], r"^00-[0-9a-f]{32}-[0-9a-f]{16}-01$")
            self.assertNotIn("0" * 32, response["traceparent"])
            self.assertNotIn(self.TRACE, response["traceparent"])

    def test_context_ids_reach_log_lines_and_end_with_the_block(self) -> None:
        record = logging.LogRecord("t", logging.INFO, __file__, 1, "m", None, None)
        with correlate(tenant_id=TENANT_A, task_id="task-1", workflow_id=None):
            line = json.loads(JsonFormatter().format(record))
        self.assertEqual((line["tenant_id"], line["task_id"]), (str(TENANT_A), "task-1"))
        self.assertNotIn("workflow_id", line)
        self.assertNotIn("tenant_id", json.loads(JsonFormatter().format(record)))
        with self.assertRaises(ValueError):
            correlate(tenant=1).__enter__()


class MigratorSeparationTests(SimpleTestCase):
    """The owner role is for migrate and test jobs only (R0-003 review F1)."""

    def test_runtime_process_with_migrator_alias_refuses_to_start(self) -> None:
        dbs: dict[str, object] = {"default": {}, "migrator": {}}
        runtime: tuple[list[str], ...] = (
            ["gunicorn", "presence_core.wsgi"],
            ["manage.py", "runserver"],
            ["manage.py", "shell"],
            [],
        )
        for argv in (
            *runtime,
            ["manage.py", "devctl", "tick"],
            ["manage.py", "devctl"],
            ["gunicorn", "devctl", "approve"],
        ):
            with self.subTest(argv=argv), self.assertRaises(ImproperlyConfigured):
                check_no_runtime_migrator(dbs, argv)

    def test_migrate_and_test_jobs_may_hold_the_migrator_alias(self) -> None:
        for argv in (
            ["manage.py", "migrate"],
            ["/repo/apps/core/manage.py", "test"],
            ["manage.py", "makemigrations"],
            ["manage.py", "devctl", "approve", "run-id"],
        ):
            check_no_runtime_migrator({"default": {}, "migrator": {}}, argv)
        check_no_runtime_migrator({"default": {}}, ["gunicorn"])

    def test_alias_exists_only_when_the_migrator_password_is_set(self) -> None:
        # `make test` never receives the password, so there the alias is absent.
        self.assertEqual("migrator" in settings.DATABASES, bool(os.environ.get("PRESENCE_DB_MIGRATOR_PASSWORD")))

    def test_no_runtime_code_uses_the_migrator_or_sets_the_tenant(self) -> None:
        self.assertEqual(forbidden_db_access(Path(__file__).resolve().parents[1]), [])

    def test_scan_detects_seeded_violations(self) -> None:
        bad = {
            "a.py": 'Model.objects.using("migrator").all()',
            "b.py": "f(using='migrator')",
            "c.py": 'connections["migrator"].cursor()',
            "d.py": 'cursor.execute("SET presence.tenant_id = %s", [x])',
            "e.py": "cursor.execute(\"SELECT set_config('presence.tenant_id', %s, false)\", [x])",
        }
        allowed = {"migrations/0002_x.py": 'connections["migrator"]', "tests.py": 'using("migrator")'}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, text in {**bad, **allowed, "tenancy.py": "set_config(x)"}.items():
                (root / name).parent.mkdir(exist_ok=True)
                (root / name).write_text(text)
            self.assertEqual(forbidden_db_access(root), sorted(bad))


class ProtectTenantTableTests(SimpleTestCase):
    def test_protect_tenant_table_is_frozen(self) -> None:
        # Applied migrations call this helper; a change here would make fresh and existing databases differ (F6).
        expr = "NULLIF(current_setting('presence.tenant_id', true), '')::uuid"
        self.assertEqual(
            protect_tenant_table("t").sql,
            [
                "ALTER TABLE t ENABLE ROW LEVEL SECURITY",
                "ALTER TABLE t FORCE ROW LEVEL SECURITY",
                f"CREATE POLICY tenant_isolation ON t USING (tenant_id = {expr}) WITH CHECK (tenant_id = {expr})",
            ],
        )


@tag("integration")
class DatabaseTests(SimpleTestCase):
    databases = {"migrator"}

    def test_migrations_ran_from_empty_on_the_test_database(self) -> None:
        migrator = connections["migrator"]
        self.assertTrue(migrator.settings_dict["NAME"].startswith("test_"))
        with migrator.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM django_migrations WHERE app = 'contenttypes'")
            (applied,) = cursor.fetchone()
        self.assertGreater(applied, 0)

    def test_presence_core_migrations_reverse_and_reapply(self) -> None:
        call_command("migrate", "presence_core", "zero", database="migrator", verbosity=0)
        self.assertEqual(unprotected_tenant_tables("migrator"), [])
        # Reapply every app: unapplying presence_core also unapplies the apps that depend on it (identity, allauth).
        call_command("migrate", database="migrator", verbosity=0)
        self.assertEqual(unprotected_tenant_tables("migrator"), [])


@tag("integration")
class RuntimeRoleTests(TenantIsolationTestCase):
    def query(self, sql: str) -> object:
        with connections["default"].cursor() as cursor:
            cursor.execute(sql)
            return cursor.fetchone()[0]

    def test_runtime_role_is_least_privileged(self) -> None:
        self.assertEqual(self.query("SELECT current_user"), "presence_app")
        self.assertEqual(
            self.query(
                "SELECT (rolsuper, rolbypassrls, rolcreaterole, rolcreatedb) FROM pg_roles WHERE rolname = current_user"
            ),
            ("f", "f", "f", "f"),
        )
        self.assertEqual(self.query("SELECT count(*) FROM pg_class WHERE relowner = 'presence_app'::regrole"), 0)
        self.assertFalse(self.query("SELECT pg_has_role('presence_app', 'presence_migrator', 'MEMBER')"))
        self.assertFalse(self.query("SELECT has_table_privilege('presence_core_rlsfixtureparent', 'TRUNCATE')"))
        self.assertFalse(self.query("SELECT has_database_privilege(current_database(), 'TEMPORARY')"))
        self.assertFalse(self.query("SELECT has_database_privilege('postgres', 'CONNECT')"))

    def test_every_tenant_table_is_protected(self) -> None:
        self.assertEqual(unprotected_tenant_tables(), [])


@tag("integration")
class UnprotectedTableDetectionTests(SimpleTestCase):
    databases = {"migrator"}

    def run_sql(self, *statements: str) -> None:
        with connections["migrator"].cursor() as cursor:
            for sql in statements:
                cursor.execute(sql)

    def test_seeded_unprotected_table_is_detected(self) -> None:
        self.run_sql("CREATE TABLE rls_unprotected_probe (id int, tenant_id uuid)")
        try:
            self.assertEqual(unprotected_tenant_tables("migrator"), ["rls_unprotected_probe"])
            # Enabled and forced, but the policy is not the tenant policy.
            self.run_sql(
                "ALTER TABLE rls_unprotected_probe ENABLE ROW LEVEL SECURITY",
                "ALTER TABLE rls_unprotected_probe FORCE ROW LEVEL SECURITY",
                "CREATE POLICY tenant_isolation ON rls_unprotected_probe USING (true)",
            )
            self.assertEqual(unprotected_tenant_tables("migrator"), ["rls_unprotected_probe"])
            self.run_sql("DROP POLICY tenant_isolation ON rls_unprotected_probe")
            self.run_sql(str(protect_tenant_table("rls_unprotected_probe").sql[2]))
            self.assertEqual(unprotected_tenant_tables("migrator"), [])
            # An extra permissive policy is ORed with the tenant policy and widens access.
            self.run_sql("CREATE POLICY extra ON rls_unprotected_probe FOR SELECT USING (true)")
            self.assertEqual(unprotected_tenant_tables("migrator"), ["rls_unprotected_probe"])
        finally:
            self.run_sql("DROP TABLE rls_unprotected_probe")

    def test_views_and_security_definer_functions_are_detected(self) -> None:
        self.run_sql(
            "CREATE VIEW rls_probe_view AS SELECT tenant_id FROM presence_core_rlsfixtureparent",
            "CREATE MATERIALIZED VIEW rls_probe_matview AS SELECT tenant_id FROM presence_core_rlsfixtureparent",
            "CREATE FUNCTION rls_probe_definer() RETURNS int LANGUAGE sql SECURITY DEFINER AS 'SELECT 1'",
        )
        try:
            self.assertEqual(
                unprotected_tenant_tables("migrator"), ["rls_probe_definer()", "rls_probe_matview", "rls_probe_view"]
            )
        finally:
            self.run_sql(
                "DROP VIEW rls_probe_view",
                "DROP MATERIALIZED VIEW rls_probe_matview",
                "DROP FUNCTION rls_probe_definer()",
            )


@tag("integration")
class TenantIsolationTests(TenantIsolationTestCase):
    tenant_tables = ("presence_core_rlsfixturechild", "presence_core_rlsfixtureparent")

    def test_parent_crud_is_isolated(self) -> None:
        self.assert_crud_isolated(RlsFixtureParent, lambda tenant: {"name": f"p-{tenant}"})

    def test_child_crud_is_isolated(self) -> None:
        parents = {t: self.seed(t, RlsFixtureParent, name="p") for t in (TENANT_A, TENANT_B)}
        self.assert_crud_isolated(RlsFixtureChild, lambda tenant: {"parent_id": parents[tenant].pk, "note": "c"})

    def test_joins_show_only_own_rows(self) -> None:
        own = self.seed(TENANT_A, RlsFixtureParent, name="own")
        other = self.seed(TENANT_B, RlsFixtureParent, name="other")
        self.seed(TENANT_A, RlsFixtureChild, parent_id=own.pk, note="own")
        self.seed(TENANT_B, RlsFixtureChild, parent_id=other.pk, note="other")
        with tenant_context(TENANT_A):
            rows = list(RlsFixtureChild.objects.select_related("parent").values_list("note", "parent__name"))
            self.assertEqual(rows, [("own", "own")])
            self.assertEqual(list(RlsFixtureParent.objects.filter(rlsfixturechild__note="other")), [])
            self.assertEqual(RlsFixtureChild.objects.filter(parent_id=other.pk).count(), 0)

    def test_child_cannot_reference_other_tenants_parent(self) -> None:
        other = self.seed(TENANT_B, RlsFixtureParent, name="other")
        with self.assertRaises(DatabaseError), tenant_context(TENANT_A):
            RlsFixtureChild.objects.create(tenant_id=TENANT_A, parent_id=other.pk, note="probe")

    def test_reused_connection_does_not_leak_tenant(self) -> None:
        self.seed(TENANT_A, RlsFixtureParent, name="a")
        self.seed(TENANT_B, RlsFixtureParent, name="b")
        conn = connections["default"]
        with tenant_context(TENANT_A):
            pid = self.backend_pid()
            self.assertEqual(list(RlsFixtureParent.objects.values_list("name", flat=True)), ["a"])
        self.assertIsNone(current_tenant_id())
        self.assertEqual(RlsFixtureParent.objects.count(), 0)
        with tenant_context(TENANT_B):
            self.assertEqual(self.backend_pid(), pid, "expected the same server connection")
            self.assertEqual(list(RlsFixtureParent.objects.values_list("name", flat=True)), ["b"])
            with tenant_context(TENANT_A):  # nested context restores the outer tenant
                self.assertEqual(current_tenant_id(), TENANT_A)
            self.assertEqual(current_tenant_id(), TENANT_B)
        self.assertIsNone(current_tenant_id())
        self.assertTrue(conn.is_usable())

    def test_context_cleared_after_error(self) -> None:
        with self.assertRaises(RuntimeError), tenant_context(TENANT_A):
            raise RuntimeError("boom")
        self.assertIsNone(current_tenant_id())
        with transaction.atomic():  # a plain transaction on the same connection has no tenant either
            self.assertIsNone(current_tenant_id())
            self.assertEqual(RlsFixtureParent.objects.count(), 0)

    def test_session_level_tenant_is_reset_at_request_start(self) -> None:
        # The reviewer's leak: a session-level SET outlives its request on a reused connection (F2).
        self.seed(TENANT_B, RlsFixtureParent, name="b")
        conn = connections["default"]
        with conn.cursor() as cursor:
            cursor.execute(f"SET presence.tenant_id = '{TENANT_B}'")
        try:
            self.assertEqual(RlsFixtureParent.objects.count(), 1)  # the leak is real without the reset
            with self.assertRaises(RuntimeError), tenant_context(TENANT_A):
                pass  # tenant_context refuses to run on top of a session-level tenant
            self.assertEqual(self.client.get("/healthz").status_code, 200)
            self.assertIsNone(current_tenant_id())
            self.assertEqual(RlsFixtureParent.objects.count(), 0)
        finally:
            with conn.cursor() as cursor:
                cursor.execute("RESET presence.tenant_id")

    def test_rls_denial_is_logged_without_row_data(self) -> None:
        with self.assertLogs("presence.rls", level="WARNING") as logs, self.assertRaises(DatabaseError):
            with tenant_context(TENANT_A):
                RlsFixtureParent.objects.create(tenant_id=TENANT_B, name="secret-row-content")
        record = logs.records[0]
        self.assertEqual(record.fields, {"tenant_id": str(TENANT_A), "sqlstate": "42501"})  # type: ignore[attr-defined]
        self.assertNotIn("secret-row-content", JsonFormatter().format(record))

    def backend_pid(self) -> int:
        with connections["default"].cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            return int(cursor.fetchone()[0])


def sqlstate(error: BaseException) -> str | None:
    return getattr(error.__cause__, "sqlstate", None)


AUDIT_TABLES = ("audit.tenant_event", "audit.platform_event")


@tag("integration")
class AuditTests(TenantIsolationTestCase):
    tenant_tables = ("presence_core_rlsfixtureparent",)

    def tearDown(self) -> None:
        # The append-only triggers block TRUNCATE even for the owner; a test cleanup lifts them deliberately.
        with transaction.atomic(using="migrator"), connections["migrator"].cursor() as cursor:
            for table in AUDIT_TABLES:
                cursor.execute(f"ALTER TABLE {table} DISABLE TRIGGER USER")
                cursor.execute(f"TRUNCATE {table}")
                cursor.execute(f"ALTER TABLE {table} ENABLE TRIGGER USER")
        super().tearDown()

    def event(self, tenant: UUID | None = TENANT_A, **fields: Any) -> AuditEvent:
        return AuditEvent(
            **{"action": "test.event", "result": "success", "actor": "service:tests", **fields}, tenant_id=tenant
        )

    def stored(self, table: str, tenant: UUID | None = None) -> list[dict[str, Any]]:
        """Rows as the owner role sees them (FORCE RLS: tenant rows need the tenant's context)."""
        context = tenant_context(tenant, using="migrator") if tenant else transaction.atomic(using="migrator")
        with context, connections["migrator"].cursor() as cursor:
            cursor.execute(f"SELECT * FROM {table} ORDER BY occurred_at")
            names = [c.name for c in cursor.description]
            return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]

    def assert_refused(self, sql: str, using: str = "default", tenant: UUID | None = TENANT_A) -> None:
        """`sql` fails with insufficient_privilege (42501), not for some other reason such as a typo."""
        context = tenant_context(tenant, using=using) if tenant else transaction.atomic(using=using)
        with self.assertRaises(DatabaseError) as caught, context, connections[using].cursor() as cursor:
            cursor.execute(sql)
        self.assertEqual(sqlstate(caught.exception), "42501", caught.exception)

    def test_tenant_event_is_stored_redacted_and_correlated(self) -> None:
        with self.assertLogs("presence.audit", level="WARNING") as logs:
            with correlate(request_id="req-1", trace_id="t" * 32), tenant_context(TENANT_A):
                event_id = append_audit(
                    self.event(target=SEEDED_TEXT, detail={"password": SEEDED_SECRETS["password"], "note": SEEDED_TEXT})
                )
        (row,) = self.stored("audit.tenant_event", TENANT_A)
        self.assertEqual((row["id"], row["tenant_id"], row["request_id"]), (event_id, TENANT_A, "req-1"))
        self.assertEqual(json.loads(row["detail"])["password"], REDACTED)  # Django reads jsonb as text
        assert_clean(self, json.dumps(row, default=str))
        (record,) = logs.records
        self.assertEqual(record.getMessage(), "audit_redacted")
        self.assertGreater(record.fields["count"], 0)  # type: ignore[attr-defined]
        assert_clean(self, JsonFormatter().format(record))

    def test_platform_event_has_no_tenant(self) -> None:
        with transaction.atomic():
            append_audit(self.event(tenant=None, actor="operator:op-1", break_glass_reason="incident 7"))
        (row,) = self.stored("audit.platform_event")
        self.assertEqual((row["actor"], row["break_glass_reason"]), ("operator:op-1", "incident 7"))
        self.assertNotIn("tenant_id", row)

    def test_database_sets_id_and_time(self) -> None:
        with transaction.atomic(), connections["default"].cursor() as cursor:
            cursor.execute("SELECT statement_timestamp()")
            (before,) = cursor.fetchone()
            event_id = append_audit(self.event(tenant=None))
        (row,) = self.stored("audit.platform_event")
        self.assertEqual(row["id"], event_id)
        self.assertGreaterEqual(row["occurred_at"], before)
        forged = "'00000000-0000-4000-8000-000000000001'"
        for table, tenant in (("audit.tenant_event", TENANT_A), ("audit.platform_event", None)):
            tenant_cols = ("tenant_id, ", f"'{TENANT_A}', ") if tenant else ("", "")
            # Platform event IDs come from the app (no RETURNING without SELECT); their time never does.
            columns = (
                (("id", forged), ("occurred_at", "'1999-01-01'")) if tenant else (("occurred_at", "'1999-01-01'"),)
            )
            for column, value in columns:
                with self.subTest(table=table, column=column):
                    self.assert_refused(
                        f"INSERT INTO {table} ({tenant_cols[0]}action, result, actor, {column}) "
                        f"VALUES ({tenant_cols[1]}'x', 'success', 'user:victim', {value})",
                        tenant=tenant,
                    )

    def test_runtime_role_cannot_change_or_delete_audit_rows(self) -> None:
        with tenant_context(TENANT_A):
            append_audit(self.event())
        with transaction.atomic():
            append_audit(self.event(tenant=None))
        for table in AUDIT_TABLES:
            for sql in (f"UPDATE {table} SET result = 'failure'", f"DELETE FROM {table}", f"TRUNCATE {table}"):
                with self.subTest(sql):
                    self.assert_refused(sql)
        with self.subTest("read platform"):
            self.assert_refused("SELECT count(*) FROM audit.platform_event")
        self.assertEqual([r["result"] for r in self.stored("audit.tenant_event", TENANT_A)], ["success"])
        self.assertEqual([r["result"] for r in self.stored("audit.platform_event")], ["success"])

    def test_owner_role_cannot_change_or_delete_audit_rows_either(self) -> None:
        with tenant_context(TENANT_A):
            append_audit(self.event())
        with transaction.atomic():
            append_audit(self.event(tenant=None))
        for table in AUDIT_TABLES:
            for sql in (f"UPDATE {table} SET result = 'failure'", f"DELETE FROM {table}", f"TRUNCATE {table}"):
                with self.subTest(sql):
                    self.assert_refused(sql, using="migrator", tenant=TENANT_A if "tenant" in table else None)
        self.assertEqual(len(self.stored("audit.tenant_event", TENANT_A)), 1)
        self.assertEqual(len(self.stored("audit.platform_event")), 1)

    def test_privilege_matrix(self) -> None:
        """Only the grants the design names exist; catches a default privilege or a stray GRANT widening them."""
        expected = {
            ("presence_app", "audit.tenant_event"): {"SELECT"},
            ("presence_app", "audit.platform_event"): set(),
            ("presence_audit_reader", "audit.tenant_event"): set(),
            ("presence_audit_reader", "audit.platform_event"): {"SELECT"},
        }
        privileges = ("SELECT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN")
        with connections["default"].cursor() as cursor:
            for (role, table), allowed in expected.items():
                for privilege in privileges:
                    with self.subTest(role=role, table=table, privilege=privilege):
                        cursor.execute("SELECT has_table_privilege(%s, %s, %s)", [role, table, privilege])
                        self.assertEqual(cursor.fetchone()[0], privilege in allowed)
                # Insert only through the caller columns: never occurred_at, and id only for platform events.
                app = role == "presence_app"
                platform_id = app and table == "audit.platform_event"
                for column, insertable in (("action", app), ("id", platform_id), ("occurred_at", False)):
                    with self.subTest(role=role, table=table, insert=column):
                        cursor.execute("SELECT has_column_privilege(%s, %s, %s, 'INSERT')", [role, table, column])
                        self.assertEqual(cursor.fetchone()[0], insertable)

    def test_tenant_reads_and_writes_only_its_own_audit_rows(self) -> None:
        with tenant_context(TENANT_A):
            append_audit(self.event(TENANT_A))
        with tenant_context(TENANT_B):
            append_audit(self.event(TENANT_B))
        with tenant_context(TENANT_A), connections["default"].cursor() as cursor:
            cursor.execute("SELECT tenant_id FROM audit.tenant_event")
            self.assertEqual(cursor.fetchall(), [(TENANT_A,)])
        with self.assertRaises(DatabaseError), tenant_context(TENANT_A):
            append_audit(self.event(TENANT_B))
        with connections["default"].cursor() as cursor:  # no tenant context sees nothing
            cursor.execute("SELECT count(*) FROM audit.tenant_event")
            self.assertEqual(cursor.fetchone(), (0,))

    def test_failed_audit_write_raises_and_rolls_back_the_operation(self) -> None:
        with self.assertLogs("presence.audit", level="ERROR") as logs, self.assertRaises(DatabaseError):
            with tenant_context(TENANT_A):
                RlsFixtureParent.objects.create(tenant_id=TENANT_A, name="must-not-commit")
                # append_audit itself must raise: a swallowed error would let the operation look audited.
                with self.assertRaises(DatabaseError) as caught:
                    append_audit(self.event(TENANT_B))  # rejected by RLS
                self.assertEqual(sqlstate(caught.exception), "42501")
                raise caught.exception
        self.assertEqual(logs.records[0].getMessage(), "audit_write_failed")
        with tenant_context(TENANT_A):
            self.assertFalse(RlsFixtureParent.objects.exists())

    def test_append_outside_a_transaction_is_refused(self) -> None:
        with self.assertRaises(RuntimeError):
            append_audit(self.event(tenant=None))
