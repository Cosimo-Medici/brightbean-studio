"""Report or delete the rows the removed Tweets Ideas board left behind (18 December 2026).

Two classes of row, each named by its own option:

``--ideas``
    Ideas whose own type is a tweet, which the daily clearing took off the board more than
    ``ideas.CLEARED_RESEARCH_DAYS`` days ago, and from which nothing was written. Until that many days pass the
    research listing still gives them to the Mac, so research doesn't return those stories. After that, no page and
    no job reads them. An idea with an output, an essay, a script, a post, or an answer behind it is never taken.

``--tweets``
    Tweets in the discarded state that reached the hub more than ``--older-than`` days ago (14 by default). The
    Tweets page lists every discarded tweet, and the Mac's writer receives the tweets of the last 14 days as
    feedback, so an older discarded tweet is read by the page alone. A tweet written from an idea, or one that
    introduces an essay, is never taken. A tweet's picture is stored in its row and goes with it.

The command prints JSON and changes nothing unless you pass ``--apply``. A deletion can't be undone from the hub: the
daily database backup is the only copy. ``clear_ideas --restore-day`` can't put back an idea this command deleted.

Usage:
    python manage.py delete_tweet_leftovers                      # report both classes, delete nothing
    python manage.py delete_tweet_leftovers --ideas              # report the ideas only
    python manage.py delete_tweet_leftovers --tweets --older-than 30
    python manage.py delete_tweet_leftovers --ideas --apply      # delete the ideas the report lists
"""

import datetime as dt
import json

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.composer.models import Idea
from apps.review import ideas
from apps.review.models import Tweet
from apps.workspaces.models import Workspace


def leftover_ideas(workspace, now=None):
    """Tweet ideas the clearing took more than ``CLEARED_RESEARCH_DAYS`` days ago, with nothing written from them."""
    before = (now or timezone.now()) - dt.timedelta(days=ideas.CLEARED_RESEARCH_DAYS)
    return (
        Idea.objects.filter(
            workspace=workspace,
            review_idea__pipeline=ideas.TWEET,
            review_idea__cleared_at__lt=before,
            post__isnull=True,
            outputs__isnull=True,
            essays__isnull=True,
            scripts__isnull=True,
            founder_answers__isnull=True,
            write_requests__isnull=True,
        )
        .select_related("review_idea")
        .order_by("created_at")
    )


def leftover_tweets(workspace, days: int, now=None):
    """Discarded tweets older than *days* days that no idea and no essay links."""
    before = (now or timezone.now()) - dt.timedelta(days=days)
    return Tweet.objects.filter(
        workspace=workspace,
        status=Tweet.Status.DISCARDED,
        created_at__lt=before,
        idea_output__isnull=True,
        introduced_essays__isnull=True,
    ).order_by("created_at")


def _span(rows):
    return {
        "total": len(rows),
        "oldest": rows[0].created_at.date().isoformat() if rows else None,
        "newest": rows[-1].created_at.date().isoformat() if rows else None,
    }


class Command(BaseCommand):
    help = "Report or delete old cleared tweet ideas and old discarded tweets. Reports only, unless you pass --apply."

    def add_arguments(self, parser):
        parser.add_argument("--ideas", action="store_true", help="The cleared tweet ideas with nothing written.")
        parser.add_argument("--tweets", action="store_true", help="The discarded tweets.")
        parser.add_argument("--older-than", type=int, default=14, help="Days since a discarded tweet arrived.")
        parser.add_argument("--apply", action="store_true", help="Delete the rows. Without it, only report.")
        parser.add_argument("--workspace", help="Only this workspace id.")

    def handle(self, *args, **options):
        if options["apply"] and not (options["ideas"] or options["tweets"]):
            raise CommandError("Name what to delete: --ideas, --tweets, or both.")
        if options["older_than"] < 14:
            raise CommandError("The Mac's writer reads the discarded tweets of the last 14 days. Use 14 or more.")
        both = not (options["ideas"] or options["tweets"])
        workspaces = Workspace.objects.all()
        if options["workspace"]:
            workspaces = workspaces.filter(id=options["workspace"])
        out = {}
        for workspace in workspaces:
            report = {}
            with transaction.atomic():
                if both or options["ideas"]:
                    rows = list(leftover_ideas(workspace))
                    report["ideas"] = {
                        **_span(rows),
                        "cleared_more_than_days_ago": ideas.CLEARED_RESEARCH_DAYS,
                        "titles": [r.title for r in rows],
                    }
                    if options["apply"] and rows:
                        Idea.objects.filter(id__in=[r.id for r in rows]).delete()
                    report["ideas"]["deleted"] = len(rows) if options["apply"] else 0
                if both or options["tweets"]:
                    rows = list(leftover_tweets(workspace, options["older_than"]))
                    report["tweets"] = {
                        **_span(rows),
                        "older_than_days": options["older_than"],
                        "with_a_picture": sum(1 for r in rows if r.image),
                        "picture_bytes": sum(len(bytes(r.image)) for r in rows if r.image),
                        "texts": [r.text[:80] for r in rows],
                    }
                    if options["apply"] and rows:
                        Tweet.objects.filter(id__in=[r.id for r in rows]).delete()
                    report["tweets"]["deleted"] = len(rows) if options["apply"] else 0
            if any(v["total"] for v in report.values()) or options["workspace"]:
                out[f"{workspace.name} ({workspace.id})"] = report
        self.stdout.write(json.dumps({"applied": bool(options["apply"]), "workspaces": out}, indent=2, default=str))
