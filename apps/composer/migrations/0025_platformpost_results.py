from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("composer", "0024_platformpost_planned_at"),
    ]

    operations = [
        migrations.AddField(
            model_name="platformpost",
            name="results",
            field=models.JSONField(
                blank=True,
                help_text="Views and watch numbers the review app reads for a posted YouTube item (EXE-289).",
                null=True,
            ),
        ),
    ]
