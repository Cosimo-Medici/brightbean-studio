"""Clear the automatic posting times on posts waiting for approval.

Approval picks the next open slot itself (7 December 2026), so a time the
writer or the weekly batch gave a post before approval holds a day for no
reason. Times Eliot set stay. See ``apps.review.backfills`` for the rules.

The command reports and changes nothing unless you pass ``--apply``.

Usage:
    python manage.py clear_automatic_posting_times
    python manage.py clear_automatic_posting_times --apply
    python manage.py clear_automatic_posting_times --named chat:<request-id>:1 --auto weekly:2026-11-30:2 --apply
    python manage.py clear_automatic_posting_times --workspace <workspace-uuid>
"""

from django.core.management.base import BaseCommand

from apps.review.backfills import clear_automatic_times


class Command(BaseCommand):
    help = "Clear the posting times the writer gave posts before approval, and keep the times Eliot set."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Clear the automatic times. Without it, only report.")
        parser.add_argument("--workspace", default=None, help="Limit the change to one workspace UUID.")
        parser.add_argument(
            "--named",
            action="append",
            default=[],
            metavar="SOURCE_ID",
            help="A source ID whose time Eliot named. Keeps it. Repeat for more.",
        )
        parser.add_argument(
            "--auto",
            action="append",
            default=[],
            metavar="SOURCE_ID",
            help="A source ID whose time was automatic. Clears it. Repeat for more.",
        )

    def handle(self, *args, **options):
        apply = options["apply"]
        rows, stale = clear_automatic_times(
            workspace_id=options["workspace"], apply=apply, named=options["named"], auto=options["auto"]
        )
        verbs = {"clear": "Cleared" if apply else "Would clear", "keep": "Kept", "unclassified": "Left unchanged"}
        for action in ("clear", "keep", "unclassified"):
            group = [r for r in rows if r.action == action]
            self.stdout.write(f"{verbs[action]}: {len(group)}")
            for r in group:
                pp = r.platform_post
                title = (pp.post.title or pp.post.caption_snippet or "Untitled")[:70]
                self.stdout.write(
                    f"  {pp.planned_at.isoformat()}  {pp.status:<17} {pp.social_account.platform:<18} "
                    f"{title}  (post {pp.post_id}, source {r.source_id or 'none'}): {r.reason}"
                )
                if r.chat_message:
                    self.stdout.write(f"      Chat message: {r.chat_message[:300]!r}")
        stale_verb = "Cleared" if apply else "Would clear"
        self.stdout.write(f"{stale_verb} the proposed time on {stale} review post(s) with no planned time behind it.")
        if not apply:
            self.stdout.write("Nothing changed. Run again with --apply to clear the automatic times.")
