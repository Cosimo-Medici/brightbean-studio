from django.apps import AppConfig


class ReviewConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.review"
    verbose_name = "Review and rework"

    def ready(self):
        from django.db.models.signals import post_migrate

        post_migrate.connect(self._register_tasks, sender=self)

    @staticmethod
    def _register_tasks(sender, **kwargs):
        from apps.common.background import register_recurring_task
        from apps.review.tasks import IDEA_EXPIRY_INTERVAL_SECONDS, run_idea_expiry_cycle

        # Moves each expired idea from Ideas to Discarded (EXE-282).
        register_recurring_task(
            run_idea_expiry_cycle,
            repeat=IDEA_EXPIRY_INTERVAL_SECONDS,
            verbose_name="run_idea_expiry_cycle",
        )
