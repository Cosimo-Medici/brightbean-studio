"""Give every idea its home pipeline: essay, LinkedIn post, or tweet (EXE-328).

The rule is ``apps.review.ideas.default_pipeline``: Eliot's selection decides when it has Essay or exactly one
format. Otherwise the research's only suggested format decides, and otherwise the origin's default (the Sunday
research is LinkedIn, the daily research is a tweet). A card Eliot typed has no research row and is a LinkedIn
post. The command never changes an output, an essay, a column, or a card Eliot typed.

The command prints how many ideas land on each board, in each column, and changes nothing unless you pass
``--apply``.

Usage:
    python manage.py backfill_idea_pipelines
    python manage.py backfill_idea_pipelines --apply
    python manage.py backfill_idea_pipelines --workspace <workspace-uuid>
"""

from collections import Counter

from django.core.management.base import BaseCommand

from apps.composer.models import Idea
from apps.review import ideas
from apps.review.models import ReviewIdea


class Command(BaseCommand):
    help = "Give each idea its home pipeline (essay, linkedin, or tweet). Reports only, unless you pass --apply."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Save the pipelines. Without it, only report.")
        parser.add_argument("--workspace", default=None, help="Limit the change to one workspace UUID.")

    def handle(self, *args, **options):
        apply = options["apply"]
        queryset = Idea.objects.select_related("group", "review_idea").prefetch_related("outputs", "essays__piece_jobs")
        if options["workspace"]:
            queryset = queryset.filter(workspace_id=options["workspace"])
        counts: Counter = Counter()
        changed = unchanged = typed = 0
        for idea in queryset:
            row = getattr(idea, "review_idea", None)
            if row is None:
                # An idea Eliot typed has no research row. It is a LinkedIn post and needs nothing saved.
                typed += 1
                pipeline = ideas.LINKEDIN
            elif row.pipeline in ideas.FORMATS:
                unchanged += 1
                pipeline = row.pipeline
            else:
                pipeline = ideas.default_pipeline(row)
                changed += 1
                if apply:
                    ReviewIdea.objects.filter(pk=row.pk, pipeline__isnull=True).update(pipeline=pipeline)
                    row.pipeline = pipeline
            counts[(pipeline, ideas.board_column(idea, pipeline) or ideas.column_of(idea))] += 1
        self.stdout.write(f"{'Set' if apply else 'Would set'} the pipeline on {changed} ideas.")
        self.stdout.write(f"Already set: {unchanged}. Typed by Eliot, LinkedIn: {typed}.")
        for pipeline in ideas.PIPELINES:
            total = sum(n for (p, _), n in counts.items() if p == pipeline)
            self.stdout.write(f"{ideas.PIPELINE_LABELS[pipeline]}: {total}")
            for column in ideas.COLUMNS:
                if counts[(pipeline, column)]:
                    self.stdout.write(f"  {column}: {counts[(pipeline, column)]}")
        if not apply:
            self.stdout.write("Nothing was changed. Run again with --apply to save the pipelines.")
