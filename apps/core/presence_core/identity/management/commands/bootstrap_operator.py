"""Create the operator's own tenant and an operator invitation (ADR-0030, ADR-0039).

The operator then signs in with Google using that email. There is no password and no other way to become operator;
recovery is the same command on the server (docs/operations/identity-recovery.md).
"""

from typing import Any

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.core.validators import validate_email

from presence_core.identity.models import ProfileKind
from presence_core.identity.services import create_tenant


class Command(BaseCommand):
    help = "Invite the operator's Google account and create the operator's tenant."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--email", required=True)
        parser.add_argument("--tenant-name", required=True)

    def handle(self, *args: Any, email: str, tenant_name: str, **options: Any) -> None:
        try:
            validate_email(email)
        except ValidationError as error:
            raise CommandError("invalid email") from error
        tenant, _, invitation = create_tenant(
            name=tenant_name,
            kind=ProfileKind.COMPANY,
            owner_email=email,
            actor="service:bootstrap_operator",
            grants_operator=True,
        )
        self.stdout.write(f"tenant {tenant.tenant_id} created; invitation {invitation.id} waits for Google sign-in")
