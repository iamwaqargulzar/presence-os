from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("presence_core", "0006_merge_devctl_brokers"),
    ]

    operations = [
        # Review L-b: DELETE then INSERT would bring a revoked secret back; the row is what keeps it revoked.
        migrations.RunSQL(
            "REVOKE DELETE ON presence_core_secretreference FROM presence_app",
            reverse_sql="GRANT DELETE ON presence_core_secretreference TO presence_app",
        ),
        # Enforce canonical namespace and per-tenant path uniqueness so property_key='_tenant' cannot alias ''
        # and resurrect a revoked tenant-wide secret (Codex review BLOCKER).
        migrations.AddConstraint(
            model_name="secretreference",
            constraint=models.UniqueConstraint(fields=("tenant_id", "path"), name="secretreference_tenant_path"),
        ),
        migrations.AddConstraint(
            model_name="secretreference",
            constraint=models.CheckConstraint(
                condition=models.Q(property_key="") | models.Q(property_key__regex=r"^[a-z][a-z0-9_-]{0,62}$"),
                name="secretreference_property_key_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="secretreference",
            constraint=models.CheckConstraint(
                condition=models.Q(name__regex=r"^[a-z][a-z0-9_-]{0,62}$"),
                name="secretreference_name_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="secretreference",
            constraint=models.CheckConstraint(
                condition=models.Q(environment__in=("production", "staging", "development")),
                name="secretreference_environment_valid",
            ),
        ),
    ]
