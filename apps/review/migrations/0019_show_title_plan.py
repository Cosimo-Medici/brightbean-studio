from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("review", "0018_essay_argument"),
    ]

    operations = [
        migrations.AddField(
            model_name="showcard",
            name="title_plan",
            field=models.JSONField(
                blank=True,
                default=dict,
                help_text="Topic evidence and drafted title options: {evidence, titles, thumbnail_texts}. The Mac writes it.",
            ),
        ),
        migrations.AddField(
            model_name="showcard",
            name="picked_title",
            field=models.CharField(
                blank=True,
                default="",
                help_text="The title the owner picked from the title options. Only the owner sets it.",
                max_length=300,
            ),
        ),
    ]
