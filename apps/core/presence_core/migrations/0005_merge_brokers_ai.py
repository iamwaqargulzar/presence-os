# Joins R0-008's 0003_brokers and R0-007's 0003_ai_registry/0004_run_approval, which were built in parallel.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("presence_core", "0003_brokers"),
        ("presence_core", "0004_run_approval"),
    ]

    operations = []
