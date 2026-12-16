import uuid

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("review", "0021_founder_thoughts"),
        ("workspaces", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="ControlSnapshot",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("payload", models.JSONField()),
                ("as_of", models.DateTimeField(help_text="When the Mac built the snapshot.")),
                ("received_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("state_token", models.CharField(max_length=64)),
                (
                    "workspace",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="control_snapshots",
                        to="workspaces.workspace",
                    ),
                ),
            ],
            options={
                "db_table": "review_control_snapshot",
                "ordering": ["-received_at"],
                "indexes": [models.Index(fields=["workspace", "-received_at"], name="idx_control_snap_ws_recv")],
            },
        ),
    ]
