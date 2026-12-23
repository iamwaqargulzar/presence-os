import os
import sys
from collections.abc import Sequence
from typing import Any

from django.apps import AppConfig
from django.core.exceptions import ImproperlyConfigured
from django.core.signals import request_started
from django.db.models.signals import post_migrate

# Management commands that may hold the owner (migration) role; everything else is a runtime process.
MIGRATOR_COMMANDS = frozenset({"migrate", "makemigrations", "showmigrations", "sqlmigrate", "test"})


def check_no_runtime_migrator(databases: dict[str, Any], argv: Sequence[str]) -> None:
    """Refuse to start a runtime process (web, worker, shell) that has the owner role's credentials."""
    manage = len(argv) > 1 and os.path.basename(argv[0]) == "manage.py"
    # `devctl approve` is the owner at a terminal recording an approval (R0-011, ADR-0040); it checks that itself.
    allowed = manage and (argv[1] in MIGRATOR_COMMANDS or list(argv[1:3]) == ["devctl", "approve"])
    if "migrator" in databases and not allowed:
        raise ImproperlyConfigured(
            "PRESENCE_DB_MIGRATOR_PASSWORD set in a runtime process; only migrate, test and devctl approve may hold it"
        )


class PresenceCoreConfig(AppConfig):
    name = "presence_core"

    def ready(self) -> None:
        from allauth.socialaccount.signals import pre_social_login
        from django.conf import settings
        from django.contrib.auth.signals import user_logged_in

        from presence_core.devctl.step_up import preserve_pending_intent, record_auth_time
        from presence_core.tenancy import reset_tenant_setting

        check_no_runtime_migrator(settings.DATABASES, sys.argv)
        pre_social_login.connect(preserve_pending_intent, dispatch_uid="presence_preserve_step_up_intent")
        user_logged_in.connect(record_auth_time, dispatch_uid="presence_record_auth_time")
        request_started.connect(reset_tenant_setting, dispatch_uid="presence_reset_tenant_setting")
        from presence_core.ai.registry import sync_registry

        post_migrate.connect(sync_registry, sender=self, dispatch_uid="presence_sync_ai_registry")
