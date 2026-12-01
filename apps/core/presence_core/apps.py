import os
import sys
from collections.abc import Sequence
from typing import Any

from django.apps import AppConfig
from django.core.exceptions import ImproperlyConfigured
from django.core.signals import request_started

# Management commands that may hold the owner (migration) role; everything else is a runtime process.
MIGRATOR_COMMANDS = frozenset({"migrate", "makemigrations", "showmigrations", "sqlmigrate", "test"})


def check_no_runtime_migrator(databases: dict[str, Any], argv: Sequence[str]) -> None:
    """Refuse to start a runtime process (web, worker, shell) that has the owner role's credentials."""
    is_migrate_or_test = len(argv) > 1 and os.path.basename(argv[0]) == "manage.py" and argv[1] in MIGRATOR_COMMANDS
    if "migrator" in databases and not is_migrate_or_test:
        raise ImproperlyConfigured(
            "PRESENCE_DB_MIGRATOR_PASSWORD is set in a runtime process; only migrate and test jobs may have it"
        )


class PresenceCoreConfig(AppConfig):
    name = "presence_core"

    def ready(self) -> None:
        from django.conf import settings

        from presence_core.tenancy import reset_tenant_setting

        check_no_runtime_migrator(settings.DATABASES, sys.argv)
        request_started.connect(reset_tenant_setting, dispatch_uid="presence_reset_tenant_setting")
