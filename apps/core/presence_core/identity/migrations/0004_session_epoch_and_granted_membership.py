import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("presence_identity", "0003_invitation_expires_at"),
    ]

    # No new grants: the runtime role's table-level grants (0001) cover new columns.
    operations = [
        migrations.AddField(
            model_name="person",
            name="session_epoch",
            field=models.PositiveIntegerField(default=1),
        ),
        migrations.AddConstraint(
            model_name="membership",
            constraint=models.UniqueConstraint(fields=("tenant", "id"), name="membership_tenant_id"),
        ),
        migrations.AddField(
            model_name="invitation",
            name="granted_membership",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="granting_invitations",
                to="presence_identity.membership",
            ),
        ),
        # Foreign-key checks bypass RLS (ADR-0036 §4), so granted_membership is constrained to the same tenant.
        migrations.RunSQL(
            "ALTER TABLE presence_identity_invitation "
            "ADD CONSTRAINT invitation_granted_membership_same_tenant "
            "FOREIGN KEY (tenant_id, granted_membership_id) "
            "REFERENCES presence_identity_membership (tenant_id, id) "
            "ON DELETE SET NULL (granted_membership_id)",
            reverse_sql=(
                "ALTER TABLE presence_identity_invitation DROP CONSTRAINT invitation_granted_membership_same_tenant"
            ),
        ),
    ]
