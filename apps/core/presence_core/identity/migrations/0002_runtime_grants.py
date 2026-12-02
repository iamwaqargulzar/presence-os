"""Grant the runtime role the session and sign-in tables it uses (R0-003 review F5: per table, never by default)."""

from django.db import migrations

# Least privilege: Google apps come from settings (read-only), tokens are never stored, email rows never created.
GRANTS = {
    "django_session": "SELECT, INSERT, UPDATE, DELETE",
    "usersessions_usersession": "SELECT, INSERT, UPDATE, DELETE",
    "socialaccount_socialaccount": "SELECT, INSERT, UPDATE",
    "socialaccount_socialapp": "SELECT",
    "account_emailaddress": "SELECT",
}


class Migration(migrations.Migration):
    dependencies = [
        ("presence_identity", "0001_initial"),
        ("sessions", "0001_initial"),
        ("usersessions", "0001_initial"),
        ("socialaccount", "0006_alter_socialaccount_extra_data"),
        ("account", "0009_emailaddress_unique_primary_email"),
    ]

    operations = [
        migrations.RunSQL(
            [f"GRANT {privileges} ON {table} TO presence_app" for table, privileges in GRANTS.items()],
            reverse_sql=[f"REVOKE ALL ON {table} FROM presence_app" for table in GRANTS],
        )
    ]
