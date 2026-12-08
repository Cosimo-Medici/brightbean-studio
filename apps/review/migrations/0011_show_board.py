# The Show board: one card per guest interview or solo video, and the jobs the Mac runs for a card.
#
# The migration only adds two tables. It can run before the code that uses them:
# the code already deployed never reads or writes these tables.

import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("review", "0010_idea_outputs_backfill"),
        ("workspaces", "0003_alter_workspace_primary_color_and_more"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ShowCard",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                (
                    "key",
                    models.CharField(help_text="Stable name from the Mac, such as guest:helen-toner.", max_length=200),
                ),
                ("kind", models.CharField(choices=[("guest", "Guest"), ("solo", "Solo")], max_length=8)),
                ("title", models.CharField(max_length=300)),
                ("summary", models.TextField(blank=True, default="", help_text="One or two lines shown on the card.")),
                (
                    "details",
                    models.JSONField(blank=True, default=dict, help_text="A structured record, or plain text."),
                ),
                (
                    "stage",
                    models.CharField(
                        choices=[
                            ("ideas", "Ideas"),
                            ("reach_out", "Reach out"),
                            ("in_conversation", "In conversation"),
                            ("booked", "Booked"),
                            ("recorded", "Recorded"),
                            ("editing", "Editing"),
                            ("review", "Review"),
                            ("published", "Published"),
                            ("discarded", "Discarded"),
                        ],
                        default="ideas",
                        max_length=20,
                    ),
                ),
                (
                    "position",
                    models.IntegerField(default=0, help_text="Order in the column: the lowest number is at the top."),
                ),
                ("links", models.JSONField(blank=True, default=list, help_text="A list of {label, url}.")),
                (
                    "draft",
                    models.TextField(blank=True, default="", help_text="The outreach email draft, or the solo script."),
                ),
                ("note", models.TextField(blank=True, default="", help_text="A status line, or why a job failed.")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "workspace",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="show_cards",
                        to="workspaces.workspace",
                    ),
                ),
            ],
            options={
                "db_table": "review_show_card",
                "ordering": ["position", "created_at"],
            },
        ),
        migrations.CreateModel(
            name="ShowJob",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                (
                    "kind",
                    models.CharField(
                        choices=[("outreach", "Outreach draft"), ("script", "Script"), ("produce", "Production")],
                        max_length=10,
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("queued", "Queued"),
                            ("claimed", "Claimed"),
                            ("done", "Done"),
                            ("failed", "Failed"),
                            ("cancelled", "Cancelled"),
                        ],
                        default="queued",
                        max_length=10,
                    ),
                ),
                ("claim_token", models.UUIDField(blank=True, null=True)),
                ("claimed_at", models.DateTimeField(blank=True, null=True)),
                ("claim_expires_at", models.DateTimeField(blank=True, null=True)),
                ("claim_count", models.PositiveIntegerField(default=0)),
                (
                    "note",
                    models.TextField(blank=True, default="", help_text="What the Mac reported when the job ended."),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("completed_at", models.DateTimeField(blank=True, null=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "card",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="jobs", to="review.showcard"
                    ),
                ),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "workspace",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="show_jobs", to="workspaces.workspace"
                    ),
                ),
            ],
            options={
                "db_table": "review_show_job",
                "ordering": ["created_at"],
            },
        ),
        migrations.AddIndex(
            model_name="showcard",
            index=models.Index(fields=["workspace", "stage", "position"], name="idx_show_card_ws_stage"),
        ),
        migrations.AddConstraint(
            model_name="showcard",
            constraint=models.UniqueConstraint(fields=("workspace", "key"), name="uniq_show_card_key"),
        ),
        migrations.AddIndex(
            model_name="showjob",
            index=models.Index(fields=["workspace", "status", "created_at"], name="idx_show_job_ws_status"),
        ),
        migrations.AddConstraint(
            model_name="showjob",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status__in", ["queued", "claimed"])),
                fields=("card", "kind"),
                name="uniq_show_job_open_kind",
            ),
        ),
    ]
