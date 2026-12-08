# The shared research and argument for every format of one idea (EXE-282 phase 6).
#
# The migration only adds nullable columns. It can run before the code that uses them:
# the code already deployed never reads or writes them.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('review', '0011_show_board'),
    ]

    operations = [
        migrations.AddField(
            model_name='ideaoutput',
            name='failed_step',
            field=models.CharField(blank=True, max_length=16, null=True),
        ),
        migrations.AddField(
            model_name='ideaoutput',
            name='uses_argument',
            field=models.BooleanField(blank=True, help_text="Written from the idea's shared research and argument.", null=True),
        ),
        migrations.AddField(
            model_name='ideaoutput',
            name='written_from',
            field=models.CharField(blank=True, max_length=16, null=True),
        ),
        migrations.AddField(
            model_name='reviewidea',
            name='argument_at',
            field=models.DateTimeField(blank=True, help_text='When the Mac last reported the argument.', null=True),
        ),
        migrations.AddField(
            model_name='reviewidea',
            name='argument_reason',
            field=models.TextField(blank=True, help_text='Why the argument gate failed, in plain words.', null=True),
        ),
        migrations.AddField(
            model_name='reviewidea',
            name='argument_status',
            field=models.CharField(blank=True, help_text='The argument gate as the Mac last reported it: running, passed, failed, or missing.', max_length=16, null=True),
        ),
        migrations.AddField(
            model_name='reviewidea',
            name='topic_folder',
            field=models.CharField(blank=True, help_text="The idea's topic folder on the Mac, as the Mac reported it.", max_length=1024, null=True),
        ),
    ]
