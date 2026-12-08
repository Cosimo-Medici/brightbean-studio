# EXE-282: the checks the Mac runs on a text the owner edited in place.
#
# The migration only adds a table. It can run before the code that uses it:
# the code already deployed never reads or writes this table.

import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("composer", "0024_platformpost_planned_at"),
        ("review", "0006_idea_expiry"),
        ("workspaces", "0003_alter_workspace_primary_color_and_more"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="EditCheck",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                (
                    "target",
                    models.CharField(choices=[("linkedin", "LinkedIn post"), ("tweet", "Tweet")], max_length=16),
                ),
                ("text", models.TextField(help_text="The exact text the checks ran on.")),
                (
                    "max_chars",
                    models.PositiveIntegerField(blank=True, help_text="A tweet's character limit.", null=True),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("queued", "Queued"),
                            ("claimed", "Claimed"),
                            ("done", "Done"),
                            ("failed", "Failed"),
                            ("skipped", "Replaced by a later edit"),
                        ],
                        default="queued",
                        max_length=10,
                    ),
                ),
                ("claim_token", models.UUIDField(blank=True, null=True)),
                ("claimed_at", models.DateTimeField(blank=True, null=True)),
                ("claim_expires_at", models.DateTimeField(blank=True, null=True)),
                ("claim_count", models.PositiveIntegerField(default=0)),
                ("warnings", models.JSONField(blank=True, default=list, help_text="Each warning in plain words.")),
                (
                    "sources_available",
                    models.BooleanField(
                        blank=True,
                        help_text="False when the post's run folder isn't on the Mac, so only the length ran.",
                        null=True,
                    ),
                ),
                ("failure_reason", models.TextField(blank=True, default="")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("completed_at", models.DateTimeField(blank=True, null=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="edit_checks",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "post",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="edit_checks",
                        to="composer.post",
                    ),
                ),
                (
                    "tweet",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="edit_checks",
                        to="review.tweet",
                    ),
                ),
                (
                    "version",
                    models.ForeignKey(
                        blank=True,
                        help_text="The version the owner's edit saved.",
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="edit_checks",
                        to="composer.postversion",
                    ),
                ),
                (
                    "workspace",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="edit_checks",
                        to="workspaces.workspace",
                    ),
                ),
            ],
            options={
                "db_table": "review_edit_check",
                "ordering": ["created_at"],
                "indexes": [
                    models.Index(fields=["workspace", "status", "created_at"], name="idx_edit_check_ws_status")
                ],
            },
        ),
    ]
