"""Edge, cookie, database-TLS, tenant-context and static-scan hardening (R0-001, R0-003, R0-009)."""

import os
import runpy
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

from django.core.exceptions import ImproperlyConfigured
from django.db import OperationalError, connections, transaction
from django.test import Client, SimpleTestCase, override_settings, tag

from presence_core.models import RlsFixtureParent
from presence_core.rls_testing import TENANT_A, TENANT_B, TenantIsolationTestCase, forbidden_db_access
from presence_core.tenancy import current_tenant_id, reset_tenant_setting, tenant_context

SETTINGS = str(Path(__file__).with_name("settings.py"))


def load_settings(**env: str) -> dict[str, Any]:
    """Evaluate settings.py under exactly this environment, without touching the settings in use."""
    with patch.dict(os.environ, {"PRESENCE_SECRET_KEY": "insecure-test-only", **env}, clear=True):
        return runpy.run_path(SETTINGS)


class SettingsTests(SimpleTestCase):
    def test_debug_is_refused_for_any_public_host(self) -> None:
        for hosts in ("console.example.com", "127.0.0.1,console.example.com", "*", ".example.com"):
            with self.subTest(hosts), self.assertRaisesMessage(ImproperlyConfigured, "PRESENCE_DEBUG"):
                load_settings(PRESENCE_DEBUG="1", PRESENCE_ALLOWED_HOSTS=hosts)
            self.assertFalse(load_settings(PRESENCE_ALLOWED_HOSTS=hosts)["DEBUG"])
        self.assertTrue(load_settings(PRESENCE_DEBUG="1")["DEBUG"])
        self.assertTrue(load_settings(PRESENCE_DEBUG="1", PRESENCE_ALLOWED_HOSTS="localhost")["DEBUG"])

    def test_host_prefixed_cookies_meet_the_prefix_rules_outside_debug(self) -> None:
        production = load_settings()
        for kind, name in (("SESSION", "sessionid"), ("CSRF", "csrftoken")):
            with self.subTest(kind):
                self.assertEqual(production[f"{kind}_COOKIE_NAME"], f"__Host-{name}")
                self.assertTrue(production[f"{kind}_COOKIE_SECURE"])
                # Unset means Django's defaults, Path=/ and no Domain; a browser drops the cookie with any other value.
                self.assertEqual(production.get(f"{kind}_COOKIE_PATH", "/"), "/")
                self.assertIsNone(production.get(f"{kind}_COOKIE_DOMAIN"))
                self.assertEqual(load_settings(PRESENCE_DEBUG="1")[f"{kind}_COOKIE_NAME"], name)

    def test_forwarded_scheme_is_trusted_only_outside_debug(self) -> None:
        self.assertEqual(load_settings()["SECURE_PROXY_SSL_HEADER"], ("HTTP_X_FORWARDED_PROTO", "https"))
        self.assertIsNone(load_settings(PRESENCE_DEBUG="1")["SECURE_PROXY_SSL_HEADER"])

    def test_remote_database_needs_a_verified_certificate(self) -> None:
        cases: list[tuple[dict[str, str], str | None]] = [
            ({}, None),
            *(({"PRESENCE_DB_HOST": host}, None) for host in ("", "127.0.0.1", "localhost", "::1")),
            ({"PRESENCE_DB_HOST": "10.77.10.30"}, "verify-full"),
            ({"PRESENCE_DB_HOST": "10.77.10.30", "PRESENCE_DB_SSLMODE": ""}, "verify-full"),
            ({"PRESENCE_DB_HOST": "10.77.10.30", "PRESENCE_DB_SSLMODE": "verify-ca"}, "verify-ca"),
            ({"PRESENCE_DB_HOST": "10.77.10.30", "PRESENCE_DEBUG": "1"}, None),
            ({"PRESENCE_DB_SSLMODE": "require"}, "require"),
        ]
        for env, sslmode in cases:
            with self.subTest(env):
                databases = load_settings(PRESENCE_DB_MIGRATOR_PASSWORD="x", **env)["DATABASES"]  # noqa: S106
                for alias in ("default", "migrator"):
                    self.assertEqual(databases[alias].get("OPTIONS", {}).get("sslmode"), sslmode, alias)

    def test_every_response_refuses_framing(self) -> None:
        self.assertEqual(self.client.get("/healthz")["X-Frame-Options"], "DENY")
        self.assertEqual(self.client.get("/no-such-page")["X-Frame-Options"], "DENY")


class ResetDuringOutageTests(SimpleTestCase):
    def test_failed_reset_closes_that_connection_and_continues(self) -> None:
        dead, alive = MagicMock(), MagicMock()
        dead.cursor.side_effect = OperationalError("server closed the connection unexpectedly")
        with patch("presence_core.tenancy.connections.all", return_value=[dead, alive]):
            reset_tenant_setting()
        dead.close.assert_called_once_with()
        alive.cursor.assert_called_once_with()
        alive.close.assert_not_called()


class StaticScanTests(SimpleTestCase):
    def scan(self, files: dict[str, str]) -> list[str]:
        with tempfile.TemporaryDirectory() as tmp:
            for name, text in files.items():
                path = Path(tmp, name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
            return forbidden_db_access(Path(tmp))

    def test_all_apps_are_clean(self) -> None:
        self.assertEqual(forbidden_db_access(), [])

    def test_violations_are_caught_in_core_and_worker(self) -> None:
        violations = [
            'Tenant.objects.db_manager("migrator").all()',
            "Tenant.objects.db_manager('migrator')",
            "Tenant.objects.db_manager(using='migrator')",
            'connections.databases["migrator"] = owner',
            "connections.databases['migrator']",
            'cursor.execute("SET ROLE presence_migrator")',
            'cursor.execute("set local role presence_migrator")',
            'cursor.execute(f"SET {TENANT_SETTING} = %s", [x])',
            'cursor.execute(f"SET LOCAL {tenancy.TENANT_SETTING} = %s", [x])',
            'cursor.execute("SET " + TENANT_SETTING + " = %s", [x])',
            'cursor.execute(\n    sql.SQL("SET SESSION {} = {}").format(\n        sql.Identifier(TENANT_SETTING), x))',
        ]
        for text in violations:
            for name in ("core/presence_core/x.py", "worker/presence_worker/x.py"):
                with self.subTest(text, name=name):
                    self.assertEqual(self.scan({name: text}), [name])

    def test_harmless_code_is_not_flagged(self) -> None:
        harmless = [
            'cursor.execute("SELECT current_setting(%s, true)", [TENANT_SETTING])',
            "cursor.execute(\"UPDATE membership SET role = 'OWNER' WHERE id = %s\", [x])",
            'if "migrator" in connections.databases: ...',
        ]
        for text in harmless:
            with self.subTest(text):
                self.assertEqual(self.scan({"core/x.py": text}), [])
        self.assertEqual(self.scan({"web/node_modules/pkg/x.py": 'using("migrator")'}), [])

    def test_only_the_owner_command_may_name_the_migrator(self) -> None:
        owner = 'connections.databases["migrator"] = owner'
        command = "core/presence_core/management/commands/devctl.py"
        self.assertEqual(self.scan({command: owner}), [])
        other = "core/presence_core/management/commands/other.py"
        self.assertEqual(self.scan({other: owner, "worker/devctl.py": owner}), [other, "worker/devctl.py"])
        self.assertEqual(self.scan({command: 'cursor.execute("SET ROLE x")'}), [command])


@tag("integration")
class TenantContextGuardTests(TenantIsolationTestCase):
    tenant_tables = ("presence_core_rlsfixtureparent",)

    def set_session_tenant(self) -> None:
        with connections["default"].cursor() as cursor:
            cursor.execute(f"SET presence.tenant_id = '{TENANT_B}'")

    def test_session_level_tenant_inside_a_transaction_is_refused(self) -> None:
        for requested in (TENANT_A, TENANT_B):  # also when the stray value happens to be the requested tenant
            with self.subTest(requested), self.assertRaisesMessage(RuntimeError, "session level"):
                with transaction.atomic():
                    self.set_session_tenant()
                    with tenant_context(requested):
                        self.fail("ran on top of a session-level tenant")
        self.assertIsNone(current_tenant_id())  # the rollback also undid the SET

    def test_session_level_tenant_inside_an_outer_context_is_refused(self) -> None:
        with self.assertRaisesMessage(RuntimeError, "session level"), tenant_context(TENANT_A):
            self.set_session_tenant()
            with tenant_context(TENANT_A):
                self.fail("ran on top of a session-level tenant")
        self.assertIsNone(current_tenant_id())

    def test_nested_contexts_still_work(self) -> None:
        self.seed(TENANT_A, RlsFixtureParent, name="a")
        self.seed(TENANT_B, RlsFixtureParent, name="b")

        def visible() -> list[str]:
            return list(RlsFixtureParent.objects.values_list("name", flat=True))

        with transaction.atomic():  # a plain transaction around it is not a session-level tenant
            with tenant_context(TENANT_A):
                with tenant_context(TENANT_A):
                    self.assertEqual(visible(), ["a"])
                with tenant_context(TENANT_B):
                    self.assertEqual(visible(), ["b"])
                    with tenant_context(TENANT_A):
                        self.assertEqual(visible(), ["a"])
                    self.assertEqual(visible(), ["b"])
                with self.assertRaises(ValueError), tenant_context(TENANT_B):
                    raise ValueError
                self.assertEqual(visible(), ["a"])
            with tenant_context(TENANT_B):  # a sibling in the same transaction
                self.assertEqual(visible(), ["b"])
        self.assertIsNone(current_tenant_id())

    def test_health_answers_when_the_pooled_connection_is_dead(self) -> None:
        connection = connections["default"]
        connection.ensure_connection()
        assert connection.connection is not None  # noqa: S101 (narrowing for mypy)
        connection.connection.close()  # what a database restart leaves behind
        self.assertEqual(self.client.get("/healthz").status_code, 200)
        self.assertIsNone(connection.connection)
        self.assertIsNone(current_tenant_id())  # and the next query reconnects


@tag("integration")
class ForwardedHttpsTests(TenantIsolationTestCase):
    tenant_tables = ("django_session",)

    @override_settings(SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"))
    def test_google_callback_and_csrf_use_https_behind_the_tunnel(self) -> None:
        client = Client(enforce_csrf_checks=True, headers={"Host": "testserver", "X-Forwarded-Proto": "https"})
        page = client.get("/accounts/google/login/")  # the confirmation form
        token = page.context["csrf_token"]
        response = client.post(
            "/accounts/google/login/", {"csrfmiddlewaretoken": str(token)}, headers={"Origin": "https://testserver"}
        )
        self.assertEqual(response.status_code, 302)
        (redirect_uri,) = parse_qs(urlparse(response["Location"]).query)["redirect_uri"]
        self.assertEqual(redirect_uri, "https://testserver/accounts/google/login/callback/")
