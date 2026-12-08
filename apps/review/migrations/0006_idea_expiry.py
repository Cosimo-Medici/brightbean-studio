# EXE-282: how long an idea on the Ideas board stays current.
#
# Every column is nullable with no default, so the migration only adds columns.
# It can run before the code that writes them: the code already deployed
# inserts rows without these columns, and they stay empty.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("review", "0005_tweet_platform_post"),
    ]

    operations = [
        migrations.AddField(
            model_name="reviewidea",
            name="news_date",
            field=models.DateField(blank=True, help_text="The date of the event the idea depends on.", null=True),
        ),
        migrations.AddField(
            model_name="reviewidea",
            name="expires_on",
            field=models.DateField(
                blank=True,
                help_text="The last day the idea is current, in New York time. Empty if it never goes stale.",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="reviewidea",
            name="expires_reason",
            field=models.TextField(blank=True, help_text="Why the idea goes stale on that date.", null=True),
        ),
        migrations.AddField(
            model_name="reviewidea",
            name="expired_at",
            field=models.DateTimeField(
                blank=True,
                help_text="When the hub moved the idea from Ideas to Discarded because it expired.",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="reviewidea",
            name="restored_at",
            field=models.DateTimeField(
                blank=True,
                help_text="When the owner moved the expired idea out of Discarded. It doesn't expire again.",
                null=True,
            ),
        ),
    ]
