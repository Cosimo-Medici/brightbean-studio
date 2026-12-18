"""Report, run, or reverse the daily clearing of the Ideas boards (EXE-330).

Once a New York day the background task clears every card in Discarded and every card that has been in Ideas for
more than five days, on every board (``apps.review.ideas.clear_due``). An idea whose type is a tweet shows on no board
and is cleared by the same rule. This command shows what the clearing would take now, runs today's clearing at once, or puts cleared cards back. It prints JSON and changes nothing unless you
pass ``--run`` or ``--restore-day`` or ``--restore``.

Usage:
    python manage.py clear_ideas                          # what a clearing would take now, by board and column
    python manage.py clear_ideas --run                    # run today's clearing, once per New York day
    python manage.py clear_ideas --restore-day 2026-12-16 # put back every card that day's clearing took
    python manage.py clear_ideas --restore <idea-uuid> ...
"""

import datetime as dt
import json
from collections import Counter

from django.core.management.base import BaseCommand, CommandError

from apps.review import ideas
from apps.workspaces.models import Workspace


def _summary(rows):
    counts = Counter((r["pipeline"], r["column"]) for r in rows)
    return {
        "total": len(rows),
        "by_board": {
            ideas.PIPELINE_BOARD_WORDS.get(p, f"No board ({p})"): {
                c: n for (pp, c), n in sorted(counts.items()) if pp == p
            }
            for p in sorted({p for p, _ in counts})
        },
        "typed_by_owner": [r["title"] for r in rows if r["origin"] == "owner"],
        "cards": rows,
    }


class Command(BaseCommand):
    help = "Report, run, or reverse the daily clearing of the Ideas boards. Reports only, unless told to act."

    def add_arguments(self, parser):
        parser.add_argument("--run", action="store_true", help="Run today's clearing now.")
        parser.add_argument("--restore-day", help="Put back every card the clearing of this New York day took.")
        parser.add_argument("--restore", nargs="+", help="Put back these idea ids.")
        parser.add_argument("--workspace", help="Only this workspace id.")

    def handle(self, *args, **options):
        workspaces = Workspace.objects.filter(ideas__isnull=False).distinct()
        if options["workspace"]:
            workspaces = workspaces.filter(id=options["workspace"])
        out = {}
        for workspace in workspaces:
            key = f"{workspace.name} ({workspace.id})"
            if options["restore_day"] or options["restore"]:
                day = None
                if options["restore_day"]:
                    try:
                        day = dt.date.fromisoformat(options["restore_day"])
                    except ValueError:
                        raise CommandError("Name the day as YYYY-MM-DD.") from None
                out[key] = {"restored": ideas.restore_cleared(workspace, options["restore"] or [], day=day)}
            elif options["run"]:
                clearing = ideas.clear_workspace(workspace)
                out[key] = (
                    {"already_ran_today": True}
                    if clearing is None
                    else {"day": clearing.day.isoformat(), **_summary(clearing.cleared)}
                )
            else:
                out[key] = {"day": ideas.today().isoformat(), **_summary(ideas.clearing_preview(workspace))}
        self.stdout.write(json.dumps(out, indent=2, default=str))
