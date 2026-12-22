"""Reusable tenant-isolation test case (R0-003). Every new tenant table gets a test built on it.

Queries run as the runtime role (`default`, presence_app). Seeding and cleanup use the migration role, which
owns the tables; FORCE RLS means seeding still needs a tenant context.
"""

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID

from django.db import DatabaseError, connections, models, transaction
from django.test import SimpleTestCase

from presence_core.tenancy import tenant_context

TENANT_A = UUID("00000000-0000-4000-8000-00000000000a")
TENANT_B = UUID("00000000-0000-4000-8000-00000000000b")

# Owner-role use belongs only in migrations and test helpers; setting the tenant only in tenancy.py (review F1, F2).
_MIGRATOR_USE = re.compile(r"""using\s*[(=]\s*["']migrator["']|connections\s*\[\s*["']migrator["']\s*\]""")
_TENANT_SET = re.compile(r"\bSET\s+(?:SESSION\s+|LOCAL\s+)?presence\.|set_config\s*\(", re.IGNORECASE)
_TEST_FILES = {"tests.py", "rls_testing.py"}


def forbidden_db_access(root: Path) -> list[str]:
    """Python files under `root` that use the migrator alias or set the tenant setting outside the allowed places."""
    hits = []
    for path in sorted(root.rglob("*.py")):
        if path.name in _TEST_FILES or path.name.startswith("test_") or "migrations" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        if _MIGRATOR_USE.search(text) or (path.name != "tenancy.py" and _TENANT_SET.search(text)):
            hits.append(str(path.relative_to(root)))
    return hits


class TenantIsolationTestCase(SimpleTestCase):
    # Not TestCase: rows must be committed so each tenant_context() is a real transaction, as in production.
    databases = {"default", "migrator"}
    tenant_tables: tuple[str, ...] = ()  # truncated after each test

    def tearDown(self) -> None:
        if self.tenant_tables:
            audit = [table for table in self.tenant_tables if table.startswith("audit.")]
            with transaction.atomic(using="migrator"), connections["migrator"].cursor() as cursor:
                # The append-only triggers block TRUNCATE even for the owner; only a test cleanup lifts them.
                for table in audit:
                    cursor.execute(f"ALTER TABLE {table} DISABLE TRIGGER USER")
                cursor.execute(f"TRUNCATE {', '.join(self.tenant_tables)} CASCADE")
                for table in audit:
                    cursor.execute(f"ALTER TABLE {table} ENABLE TRIGGER USER")
        super().tearDown()

    @classmethod
    def tearDownClass(cls) -> None:
        # The test runner closes only the migration alias before dropping the test database.
        connections["default"].close()
        super().tearDownClass()

    def seed[M: models.Model](self, tenant: UUID, model: type[M], **fields: Any) -> M:
        with tenant_context(tenant, using="migrator"):
            return model._default_manager.using("migrator").create(tenant_id=tenant, **fields)

    def assert_crud_isolated(
        self,
        model: type[models.Model],
        make_fields: Callable[[UUID], dict[str, Any]],
        *,
        allow_delete: bool = True,
    ) -> None:
        """Tenant A can read and write only its own rows of `model`; no tenant context sees and writes nothing.

        `allow_delete=False`: the runtime role has no DELETE on the table, so every delete must raise.
        """
        own = self.seed(TENANT_A, model, **make_fields(TENANT_A))
        other = self.seed(TENANT_B, model, **make_fields(TENANT_B))
        objects = model._default_manager.using("default")

        with tenant_context(TENANT_A):
            with self.subTest("select"):
                self.assertEqual(list(objects.values_list("pk", flat=True)), [own.pk])
                self.assertFalse(objects.filter(pk=other.pk).exists())
            with self.subTest("update"):
                self.assertEqual(objects.filter(pk=other.pk).update(tenant_id=TENANT_A), 0)
            if allow_delete:
                with self.subTest("delete"):
                    self.assertEqual(objects.filter(pk=other.pk).delete()[0], 0)
        with self.subTest("no truncate privilege"), connections["default"].cursor() as cursor:
            cursor.execute("SELECT has_table_privilege('presence_app', %s, 'TRUNCATE')", [model._meta.db_table])
            self.assertEqual(cursor.fetchone(), (False,))
        if not allow_delete:
            with self.subTest("no delete privilege"), connections["default"].cursor() as cursor:
                cursor.execute("SELECT has_table_privilege('presence_app', %s, 'DELETE')", [model._meta.db_table])
                self.assertEqual(cursor.fetchone(), (False,))
            for case, pk in {"other": other.pk, "own": own.pk}.items():
                with self.subTest(f"delete {case} row"), self.assertRaises(DatabaseError), tenant_context(TENANT_A):
                    objects.filter(pk=pk).delete()
        with self.subTest("insert into other tenant"):
            with self.assertRaises(DatabaseError), tenant_context(TENANT_A):
                objects.create(tenant_id=TENANT_B, **make_fields(TENANT_B))
        with self.subTest("move own row to other tenant"):
            with self.assertRaises(DatabaseError), tenant_context(TENANT_A):
                objects.filter(pk=own.pk).update(tenant_id=TENANT_B)
        with self.subTest("no context fails closed"):
            self.assertEqual(objects.count(), 0)
            if allow_delete:
                self.assertEqual(objects.all().delete()[0], 0)
            else:
                with self.assertRaises(DatabaseError):
                    objects.all().delete()
            with self.assertRaises(DatabaseError):
                objects.create(tenant_id=TENANT_A, **make_fields(TENANT_A))

        with tenant_context(TENANT_B):
            self.assertTrue(objects.filter(pk=other.pk, tenant_id=TENANT_B).exists(), "other tenant's row changed")
