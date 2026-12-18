"""Ideas: one pipeline for each type of content, and the owner's pick (EXE-328).

Founder Thoughts, essays, and LinkedIn posts each have an Ideas board of ``composer.Idea``
cards in ``composer.IdeaGroup`` columns (``BOARD_PIPELINES``). Every idea has one home pipeline
(``ReviewIdea.pipeline``). Its home board shows the idea in the column the owner
put it in, until it has work.

Tweets have no Ideas board (18 December 2026). The daily tweet writer sends finished tweets straight to the Tweets
page, so the board held nothing to pick, and its old address opens the Tweets page. Tweet is still a format: an idea
on another board is written as a tweet from the chat or with "Also produce", an essay gets its introduction tweet,
and each written tweet arrives on the Tweets page with a link to its idea's home board. Research
puts no tweet idea on the hub (``submit_batch`` refuses one), and the editor's Type select offers no Tweet. One
live path makes an idea whose home is ``tweet``: an answer on the Questions page that suits a tweet
(``founder_cards.placed``). It shows on no board. The Questions page shows its tweet's progress, and the tweet
arrives on the Tweets page. The daily tweet ideas from before 17 December 2026 also keep ``tweet`` as their home.
They stay in the research listing while it lists them, so research doesn't return those stories.

This module gives five columns a job:

* **Ideas** holds every idea that is neither written nor discarded. The daily
  research adds its ideas at the top (EXE-330).
* **Write these** is the pick. Moving a card here on a board queues one writing
  job for that board's type. The chat can name more types ("write 3 as a tweet
  and a post"), and the idea then shows on the board of each type that has one.
  The tweet shows on the Tweets page.
* **Writing** holds an idea while the type is being written.
* **Discarded** holds the ideas the owner rejected. A card here can move to
  **Write these** later. Its queued job for that type is cancelled, so a
  discarded idea is never written.
* **Written** holds an idea once its type is written, with a link to it.

A Founder Thought (EXE-329) is a fourth pipeline. Picking one queues three outputs at once, a LinkedIn post, a
tweet, and a video script, all from one shared research and argument. Its card on its own board takes the column
of its least finished piece. Its post and tweet show in the LinkedIn posts and Tweets Review tabs, and never on
the LinkedIn posts Ideas board.

One idea can be on more than one board, because an essay can be written while
its tweet is being written. On a board, the column comes from that board's own
work: queued or failed is **Write these**, writing is **Writing**, written is
**Written**. A move or a discard on a board changes only that type's work.

Each researched idea carries its ``origin`` (``daily`` for the daily 10:00 a.m.
research, or ``weekly`` for an idea from the Sunday research before EXE-330) and
the formats the research suggests with a one-line reason. ``IdeaOutput`` records each type
written from an idea, and an essay's introduction pieces (a post and a tweet)
are tracked on the essay. A LinkedIn output is written through a chat request
that names the idea, and its post also fills ``Idea.post``. A tweet output is a
job the Mac claims with the kind ``write``. A failed output shows its reason on
the card with a "Try again" control.

The owner moves cards by dragging them, by picking a column in the card's
editor, or by saying so in the workspace chat.

Every type of one idea is written from one shared research and argument file
(phase 6). The Mac keeps one topic folder per idea, with ``topic.json``, the
sources, and ``argument.json``, and reports its path and the argument gate's
result (``argument_reported``). A pick of more than one type marks each output
``uses_argument``. A written item offers "Also produce" for the types not yet
produced (``produce``).

Each card in **Ideas** shows its age, counted in New York days from the day it
reached the board. The research marks an idea as time-sensitive with
``expires_on``, the last day the idea is current. The day after that date the
background task ``run_idea_expiry_cycle`` moves the card from **Ideas** to
**Discarded**, where it reads "Expired on 12 December". Only cards in **Ideas**
expire. When the owner moves an expired card out of **Discarded**, it doesn't
expire again (EXE-282).

Once a New York day, the same task clears the boards (``clear_due``, EXE-330): every card in **Discarded**, and
every card that has been in **Ideas** for more than ``CLEAR_AFTER_DAYS`` New York days, on every board. A card
the owner moves back into **Ideas** starts its days again. Clearing sets ``cleared_at``: the card leaves the board
and the chat's listings, and nothing else changes, so ``restore_cleared`` can put it back. Research still receives
the ideas cleared in the last ``CLEARED_RESEARCH_DAYS`` days, marked as cleared, so it doesn't return them.
"""

from __future__ import annotations

import datetime as dt
import re
import uuid

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import Idea, IdeaGroup, Post

from . import chat
from .models import (
    Essay,
    EssayArgument,
    EssayPieceJob,
    IdeaClearing,
    IdeaOutput,
    ReviewIdea,
    WorkspaceChatRequest,
)
from .posting_days import POSTING_ZONE
from .services import ReviewError

IDEAS = "Ideas"
WRITE = "Write these"
DISCARDED = "Discarded"
WRITING = "Writing"
WRITTEN = "Written"
COLUMNS = (IDEAS, WRITE, WRITING, DISCARDED, WRITTEN)
# Columns from the first design. Their cards move to "Ideas", and the columns are removed.
RETIRED = ("This week", "Maybe", "Back burner")
# Columns the owner or the chat can move an idea to. The outputs' progress sets "Writing" and "Written".
MOVE_TO = (IDEAS, WRITE, DISCARDED)
# The columns a card sits in while its formats are picked, written, or done.
WRITE_FLOW = (WRITE, WRITING, WRITTEN)

MAX_BATCH = 20

# ---------------------------------------------------------------------------
# Formats
# ---------------------------------------------------------------------------

OUT = IdeaOutput.Status
LINKEDIN, TWEET, ESSAY = "linkedin", "tweet", "essay"
FORMATS = (ESSAY, LINKEDIN, TWEET)
# EXE-329. The video script exists only for a Founder Thought, so it is not a format the research or the chat names.
SCRIPT, THOUGHT = "script", "thought"
ALL_FORMATS = (ESSAY, LINKEDIN, TWEET, SCRIPT)
# The three pieces a pick of a Founder Thought queues, in the order its page shows them.
THOUGHT_FORMATS = (LINKEDIN, TWEET, SCRIPT)
# The formats the Mac writes. Essays arrived in phase 7 (8 December 2026).
ENABLED_FORMATS = (ESSAY, LINKEDIN, TWEET)
FORMAT_LABELS = {ESSAY: "Essay", LINKEDIN: "LinkedIn post", TWEET: "Tweet", SCRIPT: "Video script"}
FORMAT_WORDS = {ESSAY: "an essay", LINKEDIN: "a post", TWEET: "a tweet"}
ORIGINS = ("weekly", "daily")
ORIGIN_LABELS = {"weekly": "Sunday research", "daily": "Daily research"}
# The daily clearing (EXE-330): a card leaves Ideas after this many New York days there.
CLEAR_AFTER_DAYS = 5
# How long research keeps receiving a cleared idea, counted from the clearing.
CLEARED_RESEARCH_DAYS = 30
# The column name a cleared idea has in the research listing.
CLEARED = "Cleared"
# The format of an idea whose research names none: a LinkedIn post.
DEFAULT_SUGGESTION = [LINKEDIN]
MAX_FORMATS_REASON = 500
WRITE_CLAIM_SECONDS = 60 * 60
MAX_WRITE_CLAIM_SECONDS = 4 * 60 * 60
# Phase 6: what a format was written from, the states of the shared argument the Mac reports, and the step
# that failed when the argument gate failed for every format of an idea.
ARGUMENT, RESEARCH = "argument", "research"
WRITTEN_FROM = (ARGUMENT, RESEARCH)
ARGUMENT_STATES = ("running", "passed", "failed", "missing")


def format_info() -> list[dict]:
    """Every format as the Mac reads it. The hub lists these only when it has one ideas queue for every format."""
    return [{"key": f, "label": FORMAT_LABELS[f], "enabled": f in ENABLED_FORMATS} for f in FORMATS]


def pipeline_info() -> list[dict]:
    """Every pipeline as the Mac reads it, with the formats a pick of it writes."""
    return [
        {
            "key": p,
            "label": PIPELINE_LABELS[p],
            "writes": list(THOUGHT_FORMATS) if p == THOUGHT else [p],
        }
        for p in PIPELINES
    ]


def clean_formats(value, where: str = "The formats", *, allow_script: bool = False) -> list[str]:
    """A list of format keys in the board's order, without repeats. Anything else is refused.

    ``script`` is accepted only from the code that queues a Founder Thought's pieces (*allow_script*)."""
    known = ALL_FORMATS if allow_script else FORMATS
    if value is None:
        return []
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise ReviewError(f'{where} must be a list such as ["linkedin", "tweet"].')
    unknown = sorted({str(v) for v in value} - set(known))
    if unknown:
        raise ReviewError(f"{where} name an unknown format: {', '.join(unknown)}. The formats are {', '.join(known)}.")
    return [f for f in known if f in value]


def fits_words(formats) -> str:
    """The formats in words: "fits a post and a tweet", "fits an essay, a post, and a tweet"."""
    words = [FORMAT_WORDS[f] for f in FORMATS if f in (formats or [])]
    if not words:
        return ""
    if len(words) == 1:
        return f"fits {words[0]}"
    if len(words) == 2:
        return f"fits {words[0]} and {words[1]}"
    return f"fits {', '.join(words[:-1])}, and {words[-1]}"


def _row(idea) -> ReviewIdea | None:
    return getattr(idea, "review_idea", None)


def origin_of(row: ReviewIdea | None) -> str:
    """``weekly``, ``daily``, or ``owner`` for a card the owner typed. A row from before the formats is weekly."""
    if row is None:
        return "owner"
    return row.origin or "weekly"


def suggested_of(row: ReviewIdea | None) -> list[str]:
    """The research's suggestion. A row from before the formats suggests a LinkedIn post."""
    if row is None:
        return []
    if row.suggested_formats is None:
        return list(DEFAULT_SUGGESTION)
    return [f for f in FORMATS if f in row.suggested_formats]


PIPELINES = (THOUGHT, *FORMATS)
# The pipelines with an Ideas board. Tweets have none (18 December 2026): a tweet is reviewed on the Tweets page.
BOARD_PIPELINES = (THOUGHT, ESSAY, LINKEDIN)
# Each board in words: "It's on the LinkedIn posts Ideas board".
PIPELINE_BOARD_WORDS = {THOUGHT: "Founder Thoughts", ESSAY: "Essays", LINKEDIN: "LinkedIn posts"}
PIPELINE_LABELS = {THOUGHT: "Founder Thought", ESSAY: "Essay", LINKEDIN: "LinkedIn post", TWEET: "Tweet"}
# The board that holds each pipeline's ideas, in words ("the LinkedIn posts board").
SOURCE_WORDS = {
    THOUGHT: "the Founder Thought",
    ESSAY: "the essay",
    LINKEDIN: "the LinkedIn post",
    TWEET: "the tweet",
}
# An essay's two introduction pieces, by the format they are on the boards.
PIECE_OF = {LINKEDIN: "post", TWEET: "tweet"}
FORMAT_OF_PIECE = {"post": LINKEDIN, "tweet": TWEET}


def default_pipeline(row: ReviewIdea | None) -> str:
    """The home pipeline of an idea that has none saved: a card the owner typed, or a row from before EXE-328.

    * An idea the owner typed (no row) is a LinkedIn post.
    * The owner's selection decides when it has Essay, or exactly one format.
    * Otherwise the research's only suggested format, or a LinkedIn post.
    """
    if row is None:
        return LINKEDIN
    chosen = [f for f in FORMATS if f in (row.formats or [])]
    if ESSAY in chosen:
        return ESSAY
    if len(chosen) == 1:
        return chosen[0]
    suggested = suggested_of(row)
    if len(suggested) == 1:
        return suggested[0]
    return DEFAULT_SUGGESTION[0]


def pipeline_of(idea) -> str:
    """The idea's home pipeline. A row from before the pipelines uses ``default_pipeline``."""
    row = _row(idea)
    if row is not None and row.pipeline in PIPELINES:
        return row.pipeline
    return default_pipeline(row)


def clean_pipeline(value, where: str = "The pipeline") -> str:
    """A type with an Ideas board: what research can name for an idea, and what the editor's Type select offers."""
    value = str(value or "").strip()
    if value not in BOARD_PIPELINES:
        raise ReviewError(f"{where} must be one of: {', '.join(BOARD_PIPELINES)}.")
    return value


def ensure_row(idea, pipeline: str | None = None) -> ReviewIdea:
    """The idea's research row. A card the owner typed gets one the first time it needs one."""
    row = ReviewIdea.objects.filter(idea_id=idea.id).first()
    if row is None:
        home = pipeline or LINKEDIN
        row = ReviewIdea.objects.create(
            workspace_id=idea.workspace_id,
            idea=idea,
            source_id=f"card:{idea.id}",
            batch="",
            number=0,
            research={},
            origin="owner",
            suggested_formats=[],
            formats=[home],
            pipeline=home,
        )
    elif pipeline and row.pipeline != pipeline:
        row.pipeline = pipeline
        row.formats = [pipeline]
        row.save(update_fields=["pipeline", "formats", "updated_at"])
    return row


def set_pipeline(idea, pipeline) -> ReviewIdea:
    """Move an idea that has no work yet to another type that has an Ideas board: the editor's Type select."""
    pipeline = clean_pipeline(pipeline, "The type")
    idea = Idea.objects.prefetch_related("outputs", "essays__piece_jobs").select_related("review_idea").get(id=idea.id)
    if pipeline_of(idea) == pipeline:
        return ensure_row(idea, pipeline)
    if has_work(idea):
        raise ReviewError("An idea that is being written or written keeps its type.", status=409)
    return ensure_row(idea, pipeline)


def _adopt_home(idea, formats) -> None:
    """A pick that names types without the idea's own: the idea's home becomes the first one named that has an Ideas
    board, when the home has no work yet. The idea then shows on the board of what it is being written as.

    A pick that names only a tweet keeps the idea's home, because tweets have no Ideas board: the card stays on its
    own board, and the tweet arrives on the Tweets page with a link back to that board."""
    if not formats or pipeline_of(idea) in formats or pipeline_of(idea) == THOUGHT:
        return
    target = next((f for f in formats if f in BOARD_PIPELINES), None)
    if target is not None and unit_status(idea, pipeline_of(idea)) is None:
        ensure_row(idea, target)


# ---------------------------------------------------------------------------
# Columns
# ---------------------------------------------------------------------------


def ensure_columns(workspace) -> dict[str, IdeaGroup]:
    """The five columns by name, created at the left of the board when missing."""
    _retire_columns(workspace)
    found = {}
    for group in IdeaGroup.objects.filter(workspace=workspace, name__in=COLUMNS).order_by("position", "created_at"):
        found.setdefault(group.name, group)
    missing = [name for name in COLUMNS if name not in found]
    if missing:
        with transaction.atomic():
            IdeaGroup.objects.filter(workspace=workspace).exclude(name__in=COLUMNS).update(
                position=F("position") + len(COLUMNS)
            )
            for name in missing:
                found[name] = IdeaGroup.objects.create(workspace=workspace, name=name, position=COLUMNS.index(name))
            for name in COLUMNS:
                if found[name].position != COLUMNS.index(name):
                    found[name].position = COLUMNS.index(name)
                    found[name].save(update_fields=["position", "updated_at"])
    return found


def _retire_columns(workspace) -> None:
    """Fold the retired columns into **Ideas**: "This week" is renamed, and the others give it their cards."""
    retired = list(IdeaGroup.objects.filter(workspace=workspace, name__in=RETIRED).order_by("position", "created_at"))
    if not retired:
        return
    with transaction.atomic():
        target = IdeaGroup.objects.filter(workspace=workspace, name=IDEAS).order_by("position", "created_at").first()
        for group in retired:
            if target is None:
                group.name = IDEAS
                group.save(update_fields=["name", "updated_at"])
                target = group
                continue
            Idea.objects.filter(group=group).update(group=target)
            group.delete()


def column_of(idea) -> str:
    """The board column the idea shows in. A card outside the five columns shows in Ideas."""
    name = idea.group.name if idea.group_id else ""
    return name if name in COLUMNS else IDEAS


# ---------------------------------------------------------------------------
# Work per type: an output, or an essay's introduction piece (EXE-328)
# ---------------------------------------------------------------------------

STATUS_COLUMN = {OUT.QUEUED: WRITE, OUT.FAILED: WRITE, OUT.WRITING: WRITING, OUT.WRITTEN: WRITTEN}


def _output_of(idea, fmt: str) -> IdeaOutput | None:
    """The idea's output of one type. A post linked before outputs existed counts as a written LinkedIn output."""
    for out in idea.outputs.all():
        if out.format == fmt:
            return out
    if fmt == LINKEDIN and idea.post_id:
        return IdeaOutput(
            idea=idea, workspace_id=idea.workspace_id, format=LINKEDIN, post_id=idea.post_id, status=OUT.WRITTEN
        )
    return None


def _live_essay(idea) -> Essay | None:
    for essay in idea.essays.all():
        if essay.status != Essay.Status.DISCARDED:
            return essay
    return None


def piece_status(essay: Essay, piece: str) -> str | None:
    """One introduction piece of an essay: ``written``, ``writing``, ``queued``, ``failed``, or ``None`` when the
    piece was never requested. A piece never requested is not missing."""
    if essay.intro_post_id if piece == "post" else essay.intro_tweet_id:
        return OUT.WRITTEN
    jobs = [j for j in essay.piece_jobs.all() if j.piece == piece and j.status in EssayPieceJob.OPEN_STATUSES]
    if jobs:
        return OUT.WRITING if any(j.status == EssayPieceJob.Status.CLAIMED for j in jobs) else OUT.QUEUED
    if (essay.missing_pieces or {}).get(piece):
        return OUT.FAILED
    return None


def _piece_of(idea, fmt: str):
    """The essay and the piece that stand for *fmt* when the idea has an essay and no output of that type."""
    piece = PIECE_OF.get(fmt)
    essay = _live_essay(idea) if piece else None
    if essay is None:
        return None, None
    return essay, piece


_FINISH_RANK = {OUT.FAILED: 0, OUT.QUEUED: 0, OUT.WRITING: 1, OUT.WRITTEN: 2}


def thought_status(idea) -> str | None:
    """The status of a Founder Thought's work: its least finished piece (EXE-329), or ``None`` before it is picked.

    A failed piece counts first, so the card waits in Write these with that piece's Try again. Then a piece being
    written: the pieces still queued are waiting for the research and argument that piece runs, so the card is in
    Writing. Then a queued piece. The card is written when every piece is.
    """
    found = {o.status for o in idea.outputs.all() if o.format in THOUGHT_FORMATS}
    if idea.post_id and LINKEDIN not in {o.format for o in idea.outputs.all()}:
        found.add(OUT.WRITTEN)
    for status in (OUT.FAILED, OUT.WRITING, OUT.QUEUED):
        if status in found:
            return status
    return OUT.WRITTEN if found else None


def unit_statuses(idea, fmt: str) -> list[str]:
    """The status of each piece of work the idea has in one type: its own output, and the introduction piece of
    its essay. A type can have both, for example a tweet that became an essay, which has a tweet that introduces it.

    The Founder Thought type is the work of its three pieces taken together (``thought_status``), and only a
    Founder Thought has it."""
    if fmt == THOUGHT:
        status = thought_status(idea) if pipeline_of(idea) == THOUGHT else None
        return [status] if status else []
    found = []
    out = _output_of(idea, fmt)
    if out is not None:
        found.append(out.status)
    essay, piece = _piece_of(idea, fmt)
    status = piece_status(essay, piece) if essay is not None else None
    if status is not None:
        found.append(status)
    return found


def unit_status(idea, fmt: str) -> str | None:
    """The status of the idea's work in one type, or ``None`` when it has none. With two pieces of work, the least
    finished one decides: failed or queued, then writing, then written."""
    found = unit_statuses(idea, fmt)
    if fmt == THOUGHT:
        return found[0] if found else None
    return min(found, key=_FINISH_RANK.__getitem__) if found else None


def has_work(idea) -> bool:
    return any(unit_status(idea, f) is not None for f in PIPELINES)


def board_column(idea, fmt: str) -> str | None:
    """The column the idea shows in on *fmt*'s board, or ``None`` when it isn't on that board.

    Its home board shows the column the owner put it in, until the type has work
    and the owner hasn't set it aside. Any other board shows it only for work in
    that type, and takes the column from that work: queued or failed is Write
    these, writing is Writing, written is Written. A queued essay waits in
    Writing while its argument is drafted and approved.
    """
    home = pipeline_of(idea)
    if home == THOUGHT and fmt in (LINKEDIN, TWEET):
        # A Founder Thought's post and tweet are reviewed in their own Review tabs, never on those Ideas boards.
        return None
    status = unit_status(idea, fmt)
    placed = column_of(idea)
    if fmt == home and (status is None or placed in (IDEAS, DISCARDED)):
        # The daily clearing took the card off its home board (EXE-330). Work in another type still shows there.
        if placed in (IDEAS, DISCARDED) and is_cleared(_row(idea)):
            return None
        return placed
    if status is None:
        return None
    if status == OUT.QUEUED and fmt == ESSAY:
        return WRITING
    return STATUS_COLUMN[status]


def board_group_id(idea, fmt: str, columns: dict | None = None) -> str:
    """The id of the column group the idea's card sits in on *fmt*'s board, or an empty string."""
    name = board_column(idea, fmt)
    if name is None:
        return ""
    columns = columns or ensure_columns(idea.workspace)
    return str(columns[name].id)


def _status_of_home(idea) -> str | None:
    return unit_status(idea, pipeline_of(idea))


def _line(label: str, text) -> str:
    text = " ".join(str(text or "").split())
    return f"{label}: {text}" if text else ""


KIND_LABELS = {"followed": "A story readers follow", "overlooked": "A story almost nobody covers"}


def card_text(topic: dict) -> str:
    """The card's text: the take first, because the card shows the first two lines."""
    if topic.get("content_lane") == "founder":
        source = str(topic.get("surprise_url") or "")
        lines = [
            _line("Founder idea", str(topic.get("founder_format") or "").replace("-", " ")),
            _line("The point", topic.get("angle")),
            _line("What happened", topic.get("surprise")),
            _line("Why readers care", topic.get("why_it_matters")),
            _line("Your notes", topic.get("owner_notes")),
            _line(
                "Source",
                source
                if source.startswith(("http://", "https://"))
                else "Eliot’s supplied account"
                if source == "eliot:notes"
                else "Recent work discussion"
                if source == "founder:evidence"
                else "",
            ),
        ]
        return "\n\n".join(line for line in lines if line)
    if topic.get("pipeline") == THOUGHT:
        # The story of a Founder Thought is a record: its setup, detail, payoff, and so on. Research that sends
        # anything else, such as one line of text, gets the card of an idea with no story record.
        story = topic.get("story") if isinstance(topic.get("story"), dict) else {}
        lines = [
            _line("The story", story.get("setup") or topic.get("surprise")),
            _line("The detail", story.get("detail")),
            _line("Why it lands", story.get("payoff") or topic.get("angle")),
            _line("AI connection", story.get("ai_connection")),
            _line("Telling it", story.get("attribution")),
            _line("Your notes", topic.get("owner_notes")),
            _line(
                "Source",
                topic.get("surprise_url")
                if str(topic.get("surprise_url", "")).startswith(("http://", "https://"))
                else "",
            ),
        ]
        return "\n\n".join(line for line in lines if line)
    lines = [
        _line("Your take", topic.get("angle")),
        _line("What everyone says", topic.get("common_take")),
        _line("The fact most readers don't know", topic.get("surprise")),
        _line("Source", topic.get("surprise_url")),
        _line("Why it matters", topic.get("why_it_matters")),
        _line("Kind", KIND_LABELS.get(topic.get("kind"), "")),
    ]
    return "\n\n".join(line for line in lines if line)


def _names(topic: dict) -> list[str]:
    names = topic.get("headliner") or []
    if isinstance(names, str):
        names = [names]
    return [str(n).strip()[:40] for n in names if str(n).strip()]


def _tags(topic: dict) -> list[str]:
    if topic.get("content_lane") == "founder":
        return ["Founder"] + _names(topic)[:5]
    kind = {"followed": "Followed", "overlooked": "Overlooked"}.get(topic.get("kind"))
    return ([kind] if kind else []) + _names(topic)[: 6 - (1 if kind else 0)]


# ---------------------------------------------------------------------------
# Age and expiry
# ---------------------------------------------------------------------------

TIMING_FIELDS = ("news_date", "expires_on", "expires_reason")
MAX_REASON = 500


def today(now: dt.datetime | None = None) -> dt.date:
    """The date in New York. The board counts ages and expiry in New York days."""
    return (now or timezone.now()).astimezone(POSTING_ZONE).date()


def day_label(day: dt.date) -> str:
    """A date as "12 December"."""
    return f"{day.day} {day:%B}"


ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _iso_date(value, key: str, n: int) -> dt.date | None:
    """An ISO date such as 2026-12-18. Empty means no date; anything else is refused."""
    if value is None or not str(value).strip():
        return None
    text = str(value).strip()
    try:
        if not ISO_DATE.fullmatch(text):
            raise ValueError(text)
        return dt.date.fromisoformat(text)
    except ValueError:
        raise ReviewError(f"Idea {n} has a {key} that isn't a date in the form 2026-12-18.") from None


def timing(topic: dict, n: int) -> dict:
    """The idea's ``news_date``, ``expires_on``, and ``expires_reason``. Each is optional."""
    out = {key: _iso_date(topic.get(key), key, n) for key in ("news_date", "expires_on")}
    reason = " ".join(str(topic.get("expires_reason") or "").split())
    out["expires_reason"] = reason[:MAX_REASON] or None
    return out


def age_label(created_at: dt.datetime, now: dt.datetime | None = None) -> str:
    """How long ago the card reached the board: "Today", "1 day old", "6 days old", "3 weeks old"."""
    days = max((today(now) - created_at.astimezone(POSTING_ZONE).date()).days, 0)
    if days == 0:
        return "Today"
    if days < 7:
        return "1 day old" if days == 1 else f"{days} days old"
    weeks = days // 7
    return "1 week old" if weeks == 1 else f"{weeks} weeks old"


def expiry_label(expires_on: dt.date, now: dt.datetime | None = None) -> str:
    """When a time-sensitive card expires: "Expires in 4 days", "Expires tomorrow", "Expires today"."""
    days = (expires_on - today(now)).days
    if days < 0:
        return f"Expired on {day_label(expires_on)}"
    if days == 0:
        return "Expires today"
    if days == 1:
        return "Expires tomorrow"
    return f"Expires in {days} days"


def is_cleared(row: ReviewIdea | None) -> bool:
    """True for an idea the daily clearing took off its board, until the owner moves it or it is restored."""
    return bool(row and row.cleared_at)


# The source ID of an idea made from an answer on the Questions page starts with this (EXE-331).
ANSWER_SOURCE = "answer:"


def is_answer(row: ReviewIdea | None) -> bool:
    """True for an idea made from what the owner typed on the Questions page."""
    return bool(row and row.source_id.startswith(ANSWER_SOURCE))


def ideas_since(idea) -> dt.datetime:
    """When the card entered **Ideas**: when the owner last moved it there, or else when it reached the board."""
    row = _row(idea)
    return (row.ideas_since if row and row.ideas_since else None) or idea.created_at


def days_in_ideas(idea, now: dt.datetime | None = None) -> int:
    """How many New York days the card has been in **Ideas**, counted as the age label counts them."""
    return max((today(now) - ideas_since(idea).astimezone(POSTING_ZONE).date()).days, 0)


def is_expired(row: ReviewIdea | None) -> bool:
    """True for an idea the hub moved to Discarded because it expired, until the owner moves it out."""
    return bool(row and row.expired_at and not row.restored_at)


def card_labels(idea, now: dt.datetime | None = None, fmt: str | None = None) -> dict:
    """The age and expiry lines a card shows. Empty strings for a card that shows none.

    * A card in **Ideas** shows its age, and when it expires if it is time-sensitive.
    * A card that expired shows "Expired on 12 December" in **Discarded**.
    * A card in any other column shows neither.

    *fmt* is the board the card is on. A card on another type's board shows neither.
    """
    row = _row(idea)
    column = column_of(idea)
    labels = {"age": "", "expiry": "", "expired": ""}
    if fmt is not None and fmt != pipeline_of(idea):
        return labels
    if column == IDEAS:
        # The age counts from when the card entered Ideas, the same days the daily clearing counts (EXE-330).
        labels["age"] = age_label(ideas_since(idea), now)
        if row and row.expires_on and not row.restored_at:
            labels["expiry"] = expiry_label(row.expires_on, now)
    elif column == DISCARDED and is_expired(row) and row.expires_on:
        labels["expired"] = f"Expired on {day_label(row.expires_on)}"
    return labels


def expire_due(now: dt.datetime | None = None) -> int:
    """Move every card in **Ideas** whose ``expires_on`` has passed to **Discarded**. Returns how many moved.

    ``expires_on`` is the last day an idea is current, so a card expires on the
    next New York day. A card in any other column never expires, and a card the
    owner moved out of **Discarded** after it expired doesn't expire again.
    Running it twice moves nothing the second time. An expired idea is never written.
    """
    now = now or timezone.now()
    due = ReviewIdea.objects.filter(
        expires_on__lt=today(now),
        expired_at__isnull=True,
        restored_at__isnull=True,
        cleared_at__isnull=True,
        idea__group__name=IDEAS,
    ).values_list("id", flat=True)
    moved_count = 0
    for row_id in list(due):
        with transaction.atomic():
            row = ReviewIdea.objects.select_for_update(of=("self",)).select_related("workspace").get(id=row_id)
            # The owner can move the card while the task runs. Check again under the lock.
            idea = Idea.objects.select_for_update(of=("self",)).select_related("group").get(id=row.idea_id)
            if column_of(idea) != IDEAS or row.expired_at or row.restored_at:
                continue
            idea.group = ensure_columns(row.workspace)[DISCARDED]
            idea.position = 0
            idea.save(update_fields=["group", "position", "updated_at"])
            row.expired_at = now
            row.save(update_fields=["expired_at", "updated_at"])
            cancel_queued(idea)
            moved_count += 1
    return moved_count


def _note_restore(idea) -> None:
    """Record that the owner moved an expired card out of **Discarded**, so it doesn't expire again."""
    row = ReviewIdea.objects.filter(idea_id=idea.id).first()
    if row is None or not is_expired(row) or column_of(idea) == DISCARDED:
        return
    row.restored_at = timezone.now()
    row.save(update_fields=["restored_at", "updated_at"])


def _note_move(idea, previous_column: str | None) -> None:
    """Record an owner's move for the daily clearing (EXE-330).

    A card that enters **Ideas** from another column starts its days there again. A cleared card that the owner
    moves is back on the board.
    """
    column = column_of(idea)
    row = ReviewIdea.objects.filter(idea_id=idea.id).first()
    entered = column == IDEAS and previous_column not in (None, IDEAS)
    if row is None:
        if not entered:
            return
        row = ensure_row(idea)
    fields = []
    if entered:
        row.ideas_since = timezone.now()
        fields.append("ideas_since")
    if row.cleared_at:
        row.cleared_at = None
        row.cleared_from = None
        fields += ["cleared_at", "cleared_from"]
    if fields:
        row.save(update_fields=[*fields, "updated_at"])


def _column_named(workspace_id, group_id) -> str | None:
    """The board column a group id names, or ``None`` for no group. A group outside the five columns is Ideas."""
    if not group_id:
        return None
    name = IdeaGroup.objects.filter(id=group_id, workspace_id=workspace_id).values_list("name", flat=True).first()
    return name if name in COLUMNS else IDEAS


# ---------------------------------------------------------------------------
# The daily clearing (EXE-330)
# ---------------------------------------------------------------------------


def _in_flight(idea) -> bool:
    """True while any type of the idea is queued or being written. The clearing leaves such a card alone."""
    return any(unit_status(idea, f) in (OUT.QUEUED, OUT.WRITING) for f in PIPELINES)


def clearable(idea, now: dt.datetime | None = None) -> str | None:
    """The column the daily clearing takes *idea* from, or ``None`` when it stays.

    * Every card in **Discarded**.
    * Every card that has been in **Ideas** for more than ``CLEAR_AFTER_DAYS`` New York days.

    A card in **Write these**, **Writing**, or **Written**, a card already cleared, and a card with work queued or
    being written stay. Outputs, posts, tweets, essays, and scripts are never touched. An idea made from the owner's
    own answer on the Questions page (EXE-331) always stays.
    """
    row = _row(idea)
    if is_cleared(row) or is_answer(row):
        return None
    column = column_of(idea)
    if column == DISCARDED:
        pass
    elif column == IDEAS:
        if days_in_ideas(idea, now) <= CLEAR_AFTER_DAYS:
            return None
    else:
        return None
    if _in_flight(idea):
        return None
    return column


def _board_ideas(workspace):
    return (
        Idea.objects.filter(workspace=workspace)
        .select_related("group", "review_idea", "workspace")
        .prefetch_related("outputs", "essays__piece_jobs")
        .order_by("created_at")
    )


def clearing_preview(workspace, now: dt.datetime | None = None) -> list[dict]:
    """What a clearing would take off the boards now, changing nothing: one row per card."""
    out = []
    for idea in _board_ideas(workspace):
        column = clearable(idea, now)
        if column is None:
            continue
        row = _row(idea)
        out.append(
            {
                "idea": str(idea.id),
                "title": idea.title,
                "pipeline": pipeline_of(idea),
                "column": column,
                "origin": origin_of(row),
                "days_in_ideas": days_in_ideas(idea, now) if column == IDEAS else None,
            }
        )
    return out


def clear_workspace(workspace, now: dt.datetime | None = None) -> IdeaClearing | None:
    """Clear one workspace's boards for the New York day of *now*. Returns the day's clearing, or ``None`` when that
    day's clearing already ran. Running it twice in one day clears nothing the second time."""
    now = now or timezone.now()
    day = today(now)
    with transaction.atomic():
        clearing, created = IdeaClearing.objects.get_or_create(workspace=workspace, day=day)
        if not created:
            return None
        cleared = []
        for idea in _board_ideas(workspace):
            column = clearable(idea, now)
            if column is None:
                continue
            row = ensure_row(idea)
            # The owner can move the card while the task runs. Check again under the lock.
            locked = Idea.objects.select_for_update(of=("self",)).select_related("group").get(id=idea.id)
            if column_of(locked) != column:
                continue
            ReviewIdea.objects.filter(id=row.id).update(cleared_at=now, cleared_from=column, updated_at=now)
            cleared.append(
                {
                    "idea": str(idea.id),
                    "title": idea.title,
                    "pipeline": pipeline_of(idea),
                    "column": column,
                    "origin": origin_of(row),
                }
            )
        clearing.cleared = cleared
        clearing.save(update_fields=["cleared"])
    return clearing


def clear_due(now: dt.datetime | None = None) -> int:
    """Run the day's clearing in every workspace with ideas, once per New York day. Returns how many cards it cleared."""
    from apps.workspaces.models import Workspace

    now = now or timezone.now()
    total = 0
    ids = Idea.objects.values_list("workspace_id", flat=True).distinct()
    for workspace in Workspace.objects.filter(id__in=list(ids)):
        clearing = clear_workspace(workspace, now)
        total += len(clearing.cleared) if clearing else 0
    return total


def restore_cleared(workspace, idea_ids=None, *, day: dt.date | None = None) -> int:
    """Put cleared cards back on their boards, in the column they were cleared from. Returns how many came back.

    *idea_ids* names the cards; *day* restores every card of that day's clearing. A card restored to **Ideas** starts
    its days there again, so the next clearing doesn't take it straight back off.
    """
    ids = {str(i) for i in (idea_ids or [])}
    if day is not None:
        clearing = IdeaClearing.objects.filter(workspace=workspace, day=day).first()
        ids |= {c["idea"] for c in (clearing.cleared if clearing else [])}
    now = timezone.now()
    restored = 0
    for row in ReviewIdea.objects.filter(workspace=workspace, idea_id__in=list(ids), cleared_at__isnull=False):
        fields = {"cleared_at": None, "cleared_from": None, "updated_at": now}
        if row.cleared_from == IDEAS:
            fields["ideas_since"] = now
        restored += ReviewIdea.objects.filter(id=row.id).update(**fields)
    return restored


# ---------------------------------------------------------------------------
# A research batch
# ---------------------------------------------------------------------------


def _batch_label(batch: str) -> str:
    """A daily batch in words. Since EXE-330 a batch is the day, with ``-thoughts`` for the Founder Thoughts
    research: "the research on 17 December"."""
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:-thoughts)?", batch or "")
    if not match:
        return "the daily research"
    try:
        day = dt.date.fromisoformat(match.group(1))
    except ValueError:
        return "the daily research"
    return f"the research on {day_label(day)}"


def digest(batch: str, rows: list[Idea], origin: str = "weekly") -> str:
    """The chat message that lists a new batch, numbered, so the owner can pick by number.

    Each idea names its type and is on that type's Ideas board. The Sunday
    message gives each idea's take and the last day it is current. A daily
    message is one line per idea.
    """

    def type_of(idea) -> str:
        return PIPELINE_LABELS[pipeline_of(idea)]

    thoughts = any(pipeline_of(i) == THOUGHT for i in rows)
    thought_line = (
        ' A Founder Thought writes a LinkedIn post, a tweet, and a video script together, so "write 2" queues all three.'
        if thoughts
        else ""
    )
    if origin == "daily":
        lines = [
            f"{len(rows)} {'idea' if len(rows) == 1 else 'ideas'} from {_batch_label(batch)}, at the top of "
            f"{'its' if len(rows) == 1 else 'their'} Ideas {'board' if len(rows) == 1 else 'boards'}:"
        ]
        for n, idea in enumerate(rows, start=1):
            lines.append(f"{n}. {idea.title} ({type_of(idea)})")
        lines.append(
            'Tell me which to write, for example "write 2", or drag the card to Write these on its board. '
            'Name other types to write them too, for example "write 2 as a tweet and a post".' + thought_line
        )
        return "\n".join(lines)
    founder = re.fullmatch(r"(\d{4}-\d{2}-\d{2})-thoughts", batch or "")
    if founder and rows and all(pipeline_of(i) == THOUGHT for i in rows):
        head = (
            f"{len(rows)} Founder Thoughts {'idea' if len(rows) == 1 else 'ideas'} for the week of {founder.group(1)} "
            f"{'is' if len(rows) == 1 else 'are'} at the top of the Founder Thoughts board."
        )
    else:
        head = f"{len(rows)} ideas for the week of {batch} are at the top of their Ideas boards."
    lines = [head]
    for n, idea in enumerate(rows, start=1):
        row = idea.review_idea
        take = (row.research or {}).get("angle") or ""
        lines.append(
            f"{n}. {idea.title} ({type_of(idea)})"
            + (f"\nYour take: {' '.join(take.split())}" if take else "")
            + (f"\nExpires on {row.expires_on:%A}, {day_label(row.expires_on)}." if row.expires_on else "")
        )
    lines.append(
        'Tell me which to write, for example "write 1, 4, and 7", or drag those cards to Write these on their '
        "boards. Each pick writes the idea's own type. Name other types to write them too, for example \"write 3 as "
        'a tweet and a post". The others stay in Ideas until you write or discard them.' + thought_line
    )
    return "\n\n".join(lines)


def _suggestion(topic: dict, origin: str, n: int) -> tuple[list[str], str | None]:
    """The research's suggested formats and its reason. Research that sends none suggests a LinkedIn post."""
    if topic.get("suggested_formats") is None:
        return list(DEFAULT_SUGGESTION), None
    suggested = clean_formats(topic.get("suggested_formats"), f"Idea {n}'s suggested formats")
    reason = " ".join(str(topic.get("formats_reason") or "").split())[:MAX_FORMATS_REASON]
    return suggested, reason or None


def submit_batch(workspace, batch: str, topics: list[dict], *, origin: str = "weekly", announce=True) -> dict:
    """Put a research batch on the board. Returns ``{"ideas": [...], "created": n}``.

    *origin* is ``daily`` for the daily 10:00 a.m. research (EXE-330), whose batch is the day, and ``weekly`` for the
    retired Sunday research. A repeat submit of the same batch updates the cards that
    are still in **Ideas** and leaves alone any card the owner already moved. The
    idea's pipeline is the one the research names in ``pipeline``, which must be
    a type with an Ideas board. Without it, the pipeline is the only suggested
    format when that format has a board, or a LinkedIn post. Research puts no
    tweet idea on the hub: a tweet has no Ideas board, so nothing could show the
    card. A repeat submit keeps a pipeline the owner changed, unless the
    research names one.
    """
    batch = (batch or "").strip()
    origin = (origin or "weekly").strip()
    if origin not in ORIGINS:
        raise ReviewError(f"The origin must be one of: {', '.join(ORIGINS)}.")
    if not batch:
        raise ReviewError("Name the batch, for example the Monday date 2026-12-07.")
    if not topics:
        raise ReviewError("Send at least one idea.")
    if len(topics) > MAX_BATCH:
        raise ReviewError(f"A batch holds at most {MAX_BATCH} ideas.")
    timings, suggestions, pipelines = [], [], []
    for n, topic in enumerate(topics, start=1):
        if not str(topic.get("headline") or "").strip():
            raise ReviewError(f"Idea {n} has no headline.")
        timings.append(timing(topic, n))
        suggestions.append(_suggestion(topic, origin, n))
        named = topic.get("pipeline")
        pipelines.append(clean_pipeline(named, f"Idea {n}'s pipeline") if named not in (None, "") else None)

    with transaction.atomic():
        columns = ensure_columns(workspace)
        ideas_column = columns[IDEAS]
        # A new batch goes at the top of the column, above the ideas already there.
        if not ReviewIdea.objects.filter(workspace=workspace, batch=batch).exists():
            Idea.objects.filter(workspace=workspace, group=ideas_column).update(position=F("position") + len(topics))
        created = 0
        rows = []
        for n, topic in enumerate(topics, start=1):
            source_id = f"ideas:{batch}:{n}"
            title = " ".join(str(topic["headline"]).split())[:255]
            suggested, reason = suggestions[n - 1]
            named_pipeline = pipelines[n - 1]
            only = suggested[0] if len(suggested) == 1 and suggested[0] in BOARD_PIPELINES else DEFAULT_SUGGESTION[0]
            home = named_pipeline or only
            topic = {**topic, "origin": origin, "suggested_formats": suggested, "formats_reason": reason or ""}
            row = ReviewIdea.objects.select_related("idea").filter(workspace=workspace, source_id=source_id).first()
            if row is None:
                idea = Idea.objects.create(
                    workspace=workspace,
                    group=ideas_column,
                    title=title,
                    description=card_text(topic),
                    tags=_tags(topic),
                    position=n,
                )
                ReviewIdea.objects.create(
                    workspace=workspace,
                    idea=idea,
                    source_id=source_id,
                    batch=batch,
                    number=n,
                    research=topic,
                    origin=origin,
                    suggested_formats=suggested,
                    formats_reason=reason,
                    formats=[home],
                    pipeline=home,
                    **timings[n - 1],
                )
                created += 1
            else:
                idea = row.idea
                if idea.group_id == ideas_column.id:
                    idea.title, idea.description, idea.tags, idea.position = title, card_text(topic), _tags(topic), n
                    idea.save(update_fields=["title", "description", "tags", "position", "updated_at"])
                    row.research = topic
                    row.origin, row.suggested_formats, row.formats_reason = origin, suggested, reason
                    if named_pipeline or row.pipeline is None:
                        row.pipeline = named_pipeline or home
                        row.formats = [row.pipeline]
                    for key, value in timings[n - 1].items():
                        setattr(row, key, value)
                    row.save(
                        update_fields=[
                            "research",
                            "origin",
                            "suggested_formats",
                            "formats_reason",
                            "pipeline",
                            "formats",
                            *TIMING_FIELDS,
                            "updated_at",
                        ]
                    )
            rows.append(Idea.objects.select_related("group", "review_idea").get(id=idea.id))
        if announce and created:
            chat.agent_message(workspace, digest(batch, rows, origin), changed=True)
    return {"ideas": rows, "created": created}


# ---------------------------------------------------------------------------
# The pick: one writing job per selected format
# ---------------------------------------------------------------------------


def open_write_request(idea):
    return WorkspaceChatRequest.objects.filter(idea=idea, status__in=WorkspaceChatRequest.OPEN_STATUSES).first()


def _write_request(idea, user, page_path: str, *, announce: bool) -> WorkspaceChatRequest:
    """The chat request that writes the idea's LinkedIn post. A board move shows it in the chat; a chat pick doesn't."""
    body = f'Write a post from the idea "{idea.title}".'
    if announce:
        request = chat.send(idea.workspace, user, body, page_path)
        request.idea = idea
        request.save(update_fields=["idea", "updated_at"])
        return request
    return WorkspaceChatRequest.objects.create(
        workspace_id=idea.workspace_id, body=body, page_path=(page_path or "")[:1024], created_by=user, idea=idea
    )


def _expand(formats) -> list[str]:
    """A Founder Thought stands for its three pieces. Any other format stands for itself."""
    out = []
    for f in formats:
        for g in THOUGHT_FORMATS if f == THOUGHT else (f,):
            if g not in out:
                out.append(g)
    return out


def start_writing(
    idea, user, page_path: str = "", *, announce: bool = True, shared: bool = False, only=None, formats=None
) -> list[IdeaOutput]:
    """Queue one writing job for each type in *formats* of *idea*. Returns the outputs queued by this call.

    *formats* defaults to the idea's own pipeline: a pick on a board writes that
    board's type and nothing else (EXE-328). A type already queued, being
    written, or written isn't queued again. A failed one is queued again. The
    LinkedIn job is a chat request that names the idea, which the Mac writes
    with the post writer. The tweet job waits for the Mac's claim with the kind
    ``write``.

    A pick of more than one type, or *shared*, marks each output it queues
    ``uses_argument``: every type is written from the idea's one research and
    argument file (phase 6). *only* limits the call to those types.

    An essay writes only the essay. Its LinkedIn post and tweet are produced
    from the essay when the owner asks (``essays.retry_piece``). Since 8
    December 2026 the essay is written in two stages: the pick queues its
    argument at once, on any day, and the essay waits until the owner approves
    the argument (``essay_arguments``).
    """
    from . import essay_arguments

    queued = []
    with transaction.atomic():
        idea = Idea.objects.select_for_update(of=("self",)).select_related("group", "workspace").get(id=idea.id)
        raw = list(formats) if formats else [pipeline_of(idea)]
        chosen = _expand([THOUGHT] if THOUGHT in raw else clean_formats(raw, allow_script=True))
        uses = shared or len(chosen) > 1
        targets = [f for f in chosen if only is None or f in only]
        for fmt in targets:
            out = IdeaOutput.objects.select_for_update().filter(idea=idea, format=fmt).first()
            if out is not None and out.status != OUT.FAILED:
                continue
            if fmt == LINKEDIN and idea.post_id is not None and out is None:
                # A post written before outputs existed.
                IdeaOutput.objects.create(
                    workspace_id=idea.workspace_id, idea=idea, format=fmt, post_id=idea.post_id, status=OUT.WRITTEN
                )
                continue
            if out is None:
                out = IdeaOutput(workspace_id=idea.workspace_id, idea=idea, format=fmt, created_by=user)
            if fmt == LINKEDIN:
                if out.status == OUT.FAILED and idea.post_id:
                    # The failed writer left a placeholder. The next writer makes its own.
                    idea.post = None
                    idea.save(update_fields=["post", "updated_at"])
                    out.post = None
                out.request = open_write_request(idea) or _write_request(idea, user, page_path, announce=announce)
            out.status, out.failure_reason = OUT.QUEUED, ""
            out.claim_token = out.claimed_at = out.claim_expires_at = None
            out.completed_at = out.failed_step = out.written_from = None
            if uses or fmt == ESSAY:
                out.uses_argument = True
            out.not_before = None
            out.save()
            if fmt == ESSAY:
                essay_arguments.ensure(out)
            queued.append(out)
    settle(idea)
    return queued


def cancel_queued(idea, formats=None) -> int:
    """Cancel the idea's work in the given types that hasn't started: a queued or failed output is removed and never
    written. *formats* defaults to the idea's own pipeline, so a discard on one board never touches another type.

    An essay's introduction piece that is queued or failed is set aside the same way. Work the Mac is already
    doing can't be stopped. A queued chat request for it closes without a message. Returns how many were cancelled.
    """
    cancelled = 0
    formats = list(formats) if formats is not None else [pipeline_of(idea)]
    # A Founder Thought's pieces are its own work. They are not an essay's introduction pieces.
    piece_formats = [f for f in formats if f in PIECE_OF] if pipeline_of(idea) != THOUGHT else []
    formats = _expand(formats)
    with transaction.atomic():
        for out in IdeaOutput.objects.select_for_update().filter(
            idea_id=idea.id, format__in=formats, status__in=(OUT.QUEUED, OUT.FAILED)
        ):
            if out.request_id:
                WorkspaceChatRequest.objects.filter(
                    id=out.request_id, status=WorkspaceChatRequest.Status.QUEUED
                ).update(
                    status=WorkspaceChatRequest.Status.FAILED,
                    failure_reason="The idea moved out of Write these before writing started.",
                    completed_at=timezone.now(),
                )
            out.delete()
            cancelled += 1
        fresh = Idea.objects.prefetch_related("outputs", "essays__piece_jobs").get(id=idea.id)
        for fmt in piece_formats:
            cancelled += _cancel_piece(fresh, fmt)
    return cancelled


def _cancel_piece(idea, fmt: str) -> int:
    """Set aside an essay's introduction piece that is queued or failed: its queued job closes, and a recorded failure
    clears. The essay's page then offers to produce the piece again."""
    essay, piece = _piece_of(idea, fmt)
    if essay is None or piece_status(essay, piece) not in (OUT.QUEUED, OUT.FAILED):
        return 0
    now = timezone.now()
    EssayPieceJob.objects.filter(essay=essay, piece=piece, status=EssayPieceJob.Status.QUEUED).update(
        status=EssayPieceJob.Status.FAILED,
        reason="The idea moved out of Write these before writing started.",
        completed_at=now,
        updated_at=now,
    )
    essay = Essay.objects.select_for_update().get(id=essay.id)
    if essay.missing_pieces and piece in essay.missing_pieces:
        missing = dict(essay.missing_pieces)
        missing.pop(piece)
        essay.missing_pieces = missing or None
        essay.save(update_fields=["missing_pieces", "updated_at"])
    return 1


def settle(idea, *, force: bool = False) -> Idea:
    """Put the card in the column its own pipeline's work calls for.

    Only the work in the idea's home type counts. Written: **Written**. Being
    written: **Writing**. Queued or failed: **Write these** (a queued essay
    waits in **Writing**). A card outside the write columns stays where the
    owner put it, unless *force*: a post linked to it from the chat brings it in.
    Work in another type never moves the card: that type's board reads its own work.
    """
    idea = (
        Idea.objects.select_related("group", "workspace", "review_idea")
        .prefetch_related("outputs", "essays__piece_jobs")
        .get(id=idea.id)
    )
    column = column_of(idea)
    if column not in WRITE_FLOW and not force:
        return idea
    home = pipeline_of(idea)
    status = unit_status(idea, home)
    if status is None:
        return idea
    target = WRITING if (status == OUT.QUEUED and home == ESSAY) else STATUS_COLUMN[status]
    if target != column:
        idea.group = ensure_columns(idea.workspace)[target]
        idea.save(update_fields=["group", "updated_at"])
    return idea


def _put_back(idea, previous_group_id) -> None:
    group = IdeaGroup.objects.filter(id=previous_group_id, workspace_id=idea.workspace_id).first()
    if group is None or group.name == WRITE:
        group = ensure_columns(idea.workspace)[IDEAS]
    idea.group = group
    idea.save(update_fields=["group", "updated_at"])


def moved(idea, user, previous_group_id, *, can_write: bool, page_path: str = "", fmt: str | None = None) -> str | None:
    """Call after the owner moves *idea* to a column on its home board. Returns why the move was refused, or ``None``.

    A move into **Write these** queues one writing job for the board's type
    (*fmt*, the idea's own pipeline by default). A move to **Ideas** or
    **Discarded** cancels that type's job if it hasn't started, and leaves every
    other type alone. A move out of **Discarded** keeps an expired card from
    expiring again.
    """
    if not idea.group_id or str(idea.group_id) == str(previous_group_id or ""):
        return None
    fmt = fmt or pipeline_of(idea)
    _note_restore(idea)
    _note_move(idea, _column_named(idea.workspace_id, previous_group_id))
    column = column_of(idea)
    if column in (IDEAS, DISCARDED):
        cancel_queued(idea, [fmt])
    if not can_write or column != WRITE:
        return None
    start_writing(idea, user, page_path, formats=[fmt])
    return None


def moved_on_board(idea, fmt: str, column: str, user, *, can_write: bool, page_path: str = "") -> None:
    """The owner moved a card on a board that isn't the idea's home: only that type's work changes.

    **Ideas** or **Discarded** sets aside work that hasn't started, and the card leaves this board. **Write these**
    queues a failed piece or output again. Work being written or already written stays where it is.
    """
    if column in (IDEAS, DISCARDED):
        cancel_queued(idea, [fmt])
        return
    if column != WRITE or not can_write:
        return
    fresh = Idea.objects.prefetch_related("outputs", "essays__piece_jobs").select_related("review_idea").get(id=idea.id)
    if unit_status(fresh, fmt) == OUT.FAILED:
        retry(fresh, fmt, user, page_path)


def move(idea, column: str, *, post: Post | None = None, user=None, formats=None) -> Idea:
    """Move *idea* to the named column from the chat.

    A move to **Write these** queues one writing job for the idea's own type,
    as a board move does. With *formats*, it queues one for each type named
    ("write 3 as a tweet and a post"), and an idea whose own type isn't named
    takes the first one named that has an Ideas board as its home. "Write 3 as
    a tweet" alone queues the tweet and leaves the card where it is on its own
    board, because tweets have no Ideas board. With *post*, link the LinkedIn post
    written from it: the idea goes to **Writing** while the post is in
    production, and on once it is written.
    """
    columns = ensure_columns(idea.workspace)
    named = clean_formats(formats) if formats is not None else []
    if pipeline_of(idea) == THOUGHT:
        # A Founder Thought is always written as its three pieces.
        named = []
    if post is not None:
        return link_post(idea, post)
    if column not in MOVE_TO:
        raise ReviewError(f"Move an idea to one of: {', '.join(MOVE_TO)}.")
    if column == WRITE and named:
        _adopt_home(idea, named)
    idea = (
        Idea.objects.select_related("group", "workspace", "review_idea")
        .prefetch_related("outputs", "essays__piece_jobs")
        .get(id=idea.id)
    )
    home = pipeline_of(idea)
    if column == WRITE and named and home not in named and unit_status(idea, home) is None:
        # Only a tweet is named, and the idea's own type has no work: the card stays in its column on its own
        # board, where "Write these" would promise that type. The tweet is queued and shows on the Tweets page.
        start_writing(idea, user, announce=False, formats=named)
        return Idea.objects.select_related("group", "workspace", "review_idea").get(id=idea.id)
    previous = column_of(idea)
    idea.group = columns[column]
    idea.save(update_fields=["group", "updated_at"])
    _note_restore(idea)
    _note_move(idea, previous)
    if column in (IDEAS, DISCARDED):
        cancel_queued(idea)
    else:
        start_writing(idea, user, announce=False, formats=named or None)
    return Idea.objects.select_related("group", "workspace", "review_idea").get(id=idea.id)


def link_post(idea, post: Post) -> Idea:
    """Link the LinkedIn post the Mac started from *idea*, and record it as the idea's LinkedIn output."""
    if Idea.objects.filter(post=post).exclude(id=idea.id).exists():
        raise ReviewError("That post was written from another idea.", status=409)
    _adopt_home(idea, [LINKEDIN])
    with transaction.atomic():
        idea.post = post
        idea.save(update_fields=["post", "updated_at"])
        out = IdeaOutput.objects.select_for_update().filter(idea=idea, format=LINKEDIN).first()
        if out is None:
            out = IdeaOutput(workspace_id=idea.workspace_id, idea=idea, format=LINKEDIN)
        out.post = post
        out.status = OUT.WRITING if in_production(post) else OUT.WRITTEN
        out.failure_reason = ""
        out.completed_at = timezone.now() if out.status == OUT.WRITTEN else None
        out.save()
    _note_restore(idea)
    return settle(idea, force=True)


def in_production(post) -> bool:
    """True until the producer submits the finished post for review."""
    statuses = set(post.platform_posts.values_list("status", flat=True))
    return not statuses or statuses == {"draft"}


def _written_from(value) -> str | None:
    """``argument`` or ``research`` as the Mac reported it. Anything else, as an older Mac sends, is not recorded."""
    return value if value in WRITTEN_FROM else None


def post_submitted(post, written_from: str | None = None) -> Idea | None:
    """Call after a producer submits *post*. Its LinkedIn output is written once the post is ready.

    *written_from* is what the Mac wrote it from (phase 6): ``argument`` for the idea's shared argument file.
    """
    outs = list(IdeaOutput.objects.filter(post=post, format=LINKEDIN).exclude(status=OUT.WRITTEN))
    legacy = Idea.objects.filter(post=post, group__name=WRITING).first()
    if (not outs and legacy is None) or in_production(post):
        return None
    for out in outs:
        out.status, out.completed_at, out.failure_reason = OUT.WRITTEN, timezone.now(), ""
        out.written_from = _written_from(written_from) or out.written_from
        out.save(update_fields=["status", "completed_at", "failure_reason", "written_from", "updated_at"])
    idea = Idea.objects.filter(post=post).first()
    if idea is None:
        return None
    if not IdeaOutput.objects.filter(idea=idea).exists():
        # A card linked before outputs existed.
        IdeaOutput.objects.create(
            workspace_id=idea.workspace_id, idea=idea, format=LINKEDIN, post=post, status=OUT.WRITTEN
        )
    return settle(idea)


def request_claimed(request) -> None:
    """The Mac claimed a chat request that writes an idea's LinkedIn post: that output is being written."""
    outs = list(IdeaOutput.objects.filter(request=request, status=OUT.QUEUED))
    for out in outs:
        out.status = OUT.WRITING
        out.save(update_fields=["status", "updated_at"])
        settle(out.idea)


def fail_stopped_posts(now: dt.datetime | None = None) -> int:
    """Mark each LinkedIn post whose writer stopped without reporting as not written. Returns how many.

    A LinkedIn post has no claim that runs out, so a writer that ends with the Mac, for example at a restart, left
    its card in **Writing** for good. Its card now goes back to **Write these** with the reason and "Try again".
    """
    from . import services

    now = now or timezone.now()
    due = IdeaOutput.objects.filter(
        format=LINKEDIN, status=OUT.WRITING, updated_at__lt=now - services.WRITER_STOPPED_AFTER
    ).values_list("id", flat=True)
    failed = 0
    for output_id in list(due):
        with transaction.atomic():
            # The writer can report while the task runs. Check again under the lock.
            out = IdeaOutput.objects.select_for_update(of=("self",)).select_related("idea__workspace").get(id=output_id)
            if out.status != OUT.WRITING or (out.post_id and not in_production(out.post)):
                continue
            out.status, out.failure_reason = OUT.FAILED, "The writer on your Mac stopped before it finished this post."
            out.save(update_fields=["status", "failure_reason", "updated_at"])
        settle(out.idea)
        chat.agent_message(
            out.idea.workspace,
            f'The LinkedIn post from the idea "{out.idea.title}" wasn\'t written: the writer on your Mac stopped '
            "before it finished. Press Try again on its card.",
        )
        failed += 1
    return failed


def request_failed(request, reason: str) -> None:
    """The Mac couldn't handle a chat request that writes an idea's LinkedIn post: that output failed."""
    outs = list(IdeaOutput.objects.filter(request=request, status__in=(OUT.QUEUED, OUT.WRITING), post__isnull=True))
    for out in outs:
        out.status, out.failure_reason = OUT.FAILED, (reason or "").strip()
        out.save(update_fields=["status", "failure_reason", "updated_at"])
        settle(out.idea)


# ---------------------------------------------------------------------------
# The tweet job: claimed by the Mac with the kind "write"
# ---------------------------------------------------------------------------


def _argument_passed(idea) -> bool:
    row = _row(idea)
    return bool(row and row.argument_status == "passed")


def _post_in_progress():
    """The idea's LinkedIn post is queued or being written: its writer runs the argument step first."""
    return IdeaOutput.objects.filter(idea=OuterRef("idea"), format=LINKEDIN, status__in=(OUT.QUEUED, OUT.WRITING))


def held(workspace):
    """The formats that wait for the shared argument: written from it, while the idea's post writer runs the step.

    Each waits until the Mac reports that the gate passed, or until the post's
    writer stops, after which the format's own job runs the step.
    """
    return (
        IdeaOutput.objects.filter(workspace=workspace, uses_argument=True)
        .exclude(format=LINKEDIN)
        .annotate(post_in_progress=Exists(_post_in_progress()))
        .filter(post_in_progress=True)
        .exclude(idea__review_idea__argument_status="passed")
    )


def _set_aside(idea, fmt: str) -> bool:
    """True when the owner set the idea aside as *fmt*: it is its home type, and the card is in Ideas or Discarded."""
    home = pipeline_of(idea)
    return (home == fmt or (home == THOUGHT and fmt in THOUGHT_FORMATS)) and column_of(idea) in (IDEAS, DISCARDED)


def claim_write(
    workspace, claim_seconds=None, *, shared_argument: bool = False, essays: bool = False, scripts: bool = False
) -> IdeaOutput | None:
    """Claim the oldest queued format the Mac writes as a job of its own (a tweet), or one whose claim ran out.

    An idea set aside on the board of the type is never written as that type: a
    discarded or expired idea never is. Another type of the same idea goes on. A Mac that sends *shared_argument* writes every
    format of an idea from one argument file (phase 6), so a format the idea's
    post writer is building that file for waits (``held``). A format that builds
    the file itself gets the longest claim: the argument step takes up to hours.
    An older Mac sends no *shared_argument* and gets every queued format, as before.

    Only a Mac that sends *essays* gets an essay (phase 7), and only after the
    owner approved its argument (``essay_arguments``): the write job carries
    the approved text as the essay's only brief. An essay gets the longest
    claim: the writing, the cartoon, and the pieces take hours.

    Only a Mac that sends *scripts* gets a Founder Thought's video script (EXE-329), so a Mac without that update
    never receives one. The script waits for the shared argument like a tweet does.
    """
    seconds = max(5 * 60, min(int(claim_seconds or WRITE_CLAIM_SECONDS), MAX_WRITE_CLAIM_SECONDS))
    now = timezone.now()
    formats = [f for f in ENABLED_FORMATS if f != LINKEDIN and (essays or f != ESSAY)]
    if scripts:
        formats.append(SCRIPT)
    with transaction.atomic():
        candidates = (
            IdeaOutput.objects.select_for_update(skip_locked=True, of=("self",))
            .filter(workspace=workspace, format__in=formats)
            .filter(Q(status=OUT.QUEUED) | Q(status=OUT.WRITING, claim_expires_at__lt=now))
            .filter(Q(not_before__isnull=True) | Q(not_before__lte=now))
            .filter(~Q(format=ESSAY) | Q(essay_argument__status=EssayArgument.Status.APPROVED))
            .select_related("idea__group", "idea__review_idea")
        )
        if shared_argument:
            candidates = candidates.exclude(id__in=held(workspace).values("id"))
        # An idea set aside or still in Ideas is never written as its own type. Another type's work goes on.
        out = next(
            (c for c in candidates.order_by("created_at", "id")[:50] if not _set_aside(c.idea, c.format)),
            None,
        )
        if out is None:
            return None
        if (shared_argument and out.uses_argument and not _argument_passed(out.idea)) or out.format == ESSAY:
            seconds = MAX_WRITE_CLAIM_SECONDS
        out.status = OUT.WRITING
        out.claim_token = uuid.uuid4()
        out.claimed_at = now
        out.claim_expires_at = now + dt.timedelta(seconds=seconds)
        out.claim_count += 1
        out.save(update_fields=["status", "claim_token", "claimed_at", "claim_expires_at", "claim_count", "updated_at"])
    settle(out.idea)
    return IdeaOutput.objects.select_related("idea__group", "idea__review_idea").get(id=out.id)


def _claimed_output(workspace, output_id, claim_token=None, request_id=None) -> IdeaOutput:
    out = (
        IdeaOutput.objects.select_for_update(of=("self",))
        .select_related("idea__group", "idea__workspace")
        .filter(id=output_id, workspace=workspace)
        .first()
    )
    if out is None:
        raise ReviewError("That output isn't on the hub.", status=404)
    by_token = claim_token is not None and out.claim_token is not None and str(out.claim_token) == str(claim_token)
    by_request = request_id is not None and out.request_id is not None and str(out.request_id) == str(request_id)
    if not (by_token or by_request):
        raise ReviewError("This claim is no longer held.", status=409)
    return out


def tweet_written(workspace, output_id, claim_token, row: dict, written_from: str | None = None) -> IdeaOutput:
    """Put the tweet the Mac wrote from an idea on the Tweets page, linked to its idea, and mark the output written.

    A repeat of the same call returns the same output. An idea discarded while
    its tweet was written gets no tweet.
    """
    from . import tweets

    with transaction.atomic():
        out = _claimed_output(workspace, output_id, claim_token)
        if out.status == OUT.WRITTEN:
            return out
        idea = out.idea
        if column_of(idea) == DISCARDED and pipeline_of(idea) in (TWEET, THOUGHT):
            out.delete()
            raise ReviewError(
                "The idea was discarded while its tweet was written, so the tweet wasn't added.", status=409
            )
        if not isinstance(row, dict):
            raise ReviewError("Send the tweet as an object with its text and context.")
        review_row = _row(idea)
        tweet = tweets.submit(
            workspace,
            [
                {
                    **row,
                    "source_id": f"idea:{idea.id}:tweet",
                    "batch": review_row.batch if review_row else "",
                    "number": review_row.number if review_row else 0,
                }
            ],
        )["tweets"][0]
        out.tweet, out.status, out.failure_reason = tweet, OUT.WRITTEN, ""
        out.completed_at = timezone.now()
        out.written_from = _written_from(written_from)
        out.save(update_fields=["tweet", "status", "failure_reason", "completed_at", "written_from", "updated_at"])
    settle(idea)
    chat.agent_message(
        workspace, f'The tweet from the idea "{idea.title}" is ready to review on the Tweets page.', changed=True
    )
    return out


def output_failed(workspace, output_id, reason: str, *, claim_token=None, request_id=None) -> IdeaOutput:
    """Mark an output not written, with the Mac's plain-words reason. The card shows it with "Try again".

    The Mac names the output's claim (a tweet) or the chat request that wrote it
    (a LinkedIn post). A tweet's failure also goes in the chat; the LinkedIn
    writer sends its own message.
    """
    reason = (reason or "").strip()
    if not reason:
        raise ReviewError("Say in plain words why it wasn't written.")
    with transaction.atomic():
        out = _claimed_output(workspace, output_id, claim_token, request_id)
        if out.status == OUT.WRITTEN:
            raise ReviewError("That format is already written.", status=409)
        if out.status == OUT.FAILED:
            return out
        out.status, out.failure_reason, out.claim_token = OUT.FAILED, reason, None
        out.save(update_fields=["status", "failure_reason", "claim_token", "updated_at"])
    settle(out.idea)
    if claim_token is not None:
        label = FORMAT_LABELS.get(out.format, out.format).lower()
        chat.agent_message(workspace, f'The {label} from the idea "{out.idea.title}" wasn\'t written: {reason}')
    return out


def retry(idea, fmt: str, user, page_path: str = "") -> list[IdeaOutput]:
    """Queue a failed type again. The card moves back to **Write these** or stays in **Writing**.

    A failed introduction piece of an essay is written again as a piece job.
    When the argument gate failed, every output it failed is queued again with
    this one, and the idea's argument state is cleared, so the Mac runs the
    argument step once for all of them (phase 6).
    """
    failed = IdeaOutput.objects.filter(idea=idea, format=fmt, status=OUT.FAILED).first()
    if failed is None:
        fresh = Idea.objects.prefetch_related("outputs", "essays__piece_jobs").get(id=idea.id)
        essay, piece = _piece_of(fresh, fmt)
        if essay is not None and piece_status(essay, piece) == OUT.FAILED:
            from . import essays

            essays.retry_piece(essay, piece, user)
            return []
        raise ReviewError("Only a format that wasn't written can be tried again.", status=409)
    formats = [fmt]
    if failed.failed_step == ARGUMENT:
        formats = list(
            IdeaOutput.objects.filter(idea=idea, status=OUT.FAILED, failed_step=ARGUMENT).values_list(
                "format", flat=True
            )
        )
        ReviewIdea.objects.filter(idea_id=idea.id, argument_status="failed").update(
            argument_status=None, argument_reason=None, updated_at=timezone.now()
        )
    if fmt == pipeline_of(idea) and column_of(idea) not in WRITE_FLOW:
        previous = column_of(idea)
        idea.group = ensure_columns(idea.workspace)[WRITE]
        idea.save(update_fields=["group", "updated_at"])
        _note_move(idea, previous)
    return start_writing(idea, user, page_path, only=formats, formats=formats)


# ---------------------------------------------------------------------------
# The shared research and argument, and "Also produce" (phase 6, EXE-328)
# ---------------------------------------------------------------------------


_FORMAT_NOUNS = {ESSAY: "essay", LINKEDIN: "LinkedIn post", TWEET: "tweet", SCRIPT: "video script"}


def _format_list(formats) -> str:
    """The formats in words: "the LinkedIn post and the tweet"."""
    words = [f"the {_FORMAT_NOUNS[f]}" for f in ALL_FORMATS if f in formats]
    return " and ".join(words) if len(words) < 3 else f"{', '.join(words[:-1])}, and {words[-1]}"


def argument_reported(workspace, idea, status: str, *, folder: str = "", reason: str = "") -> ReviewIdea:
    """Record the Mac's report on the idea's shared research and argument.

    *status* is ``running`` while the Mac checks the sources and the argument,
    ``passed`` or ``failed`` with the gate's result, or ``missing`` when the
    folder the hub recorded is no longer on the Mac. *folder* is the idea's
    topic folder. A failed gate fails every format written from the argument
    that isn't written yet, with the gate's reason in plain words; one "Try
    again" queues them all again.
    """
    status = (status or "").strip()
    if status not in ARGUMENT_STATES:
        raise ReviewError(f"The argument status must be one of: {', '.join(ARGUMENT_STATES)}.")
    reason = " ".join(str(reason or "").split())
    if status == "failed" and not reason:
        raise ReviewError("Say in plain words why the argument gate failed.")
    failed = []
    with transaction.atomic():
        ensure_row(idea)
        row = ReviewIdea.objects.select_for_update().get(idea_id=idea.id)
        row.argument_status = status
        row.argument_reason = reason if status == "failed" else None
        row.argument_at = timezone.now()
        if folder:
            row.topic_folder = str(folder)[:1024]
        row.save(update_fields=["argument_status", "argument_reason", "argument_at", "topic_folder", "updated_at"])
        if status == "failed":
            outs = (
                IdeaOutput.objects.select_for_update()
                .filter(idea_id=idea.id, status__in=(OUT.QUEUED, OUT.WRITING))
                .filter(Q(uses_argument=True) | Q(format=LINKEDIN))
            )
            for out in outs:
                out.status, out.failure_reason, out.failed_step = OUT.FAILED, reason, ARGUMENT
                out.claim_token = None
                out.save(update_fields=["status", "failure_reason", "failed_step", "claim_token", "updated_at"])
                failed.append(out.format)
            # An essay's argument is drafted from the shared argument: it fails with it, and Try again drafts it again.
            EssayArgument.objects.filter(idea_id=idea.id, status=EssayArgument.Status.DRAFTING).update(
                status=EssayArgument.Status.FAILED,
                failure_reason=reason[:1000],
                claim_token=None,
                claim_expires_at=None,
                updated_at=timezone.now(),
            )
    if failed:
        settle(idea)
        verb = "weren't" if len(failed) > 1 else "wasn't"
        what = _format_list(failed)
        chat.agent_message(
            workspace,
            f'{what[0].upper()}{what[1:]} from the idea "{idea.title}" {verb} written: {reason} '
            "Press Try again on the card to check the sources and the argument again.",
        )
    return row


def _done_formats(idea) -> dict:
    """Each format of the idea with its output's status. A post linked before outputs existed counts as written."""
    found = {o.format: o.status for o in idea.outputs.all()}
    if idea.post_id and LINKEDIN not in found:
        found[LINKEDIN] = OUT.WRITTEN
    return found


def produce_options(idea, *, via_essay: bool = False) -> list[dict]:
    """The types the idea can also be produced as: those with no work yet, or whose output failed.

    From an essay (*via_essay*), the LinkedIn post and the tweet are the essay's introduction pieces: each is
    written from the essay's folder, and each introduces the essay. Otherwise a type is written from the idea's
    research and argument as a piece of its own. A type already produced stays as it is.
    """
    out = []
    for f in FORMATS:
        if via_essay:
            essay, piece = _piece_of(idea, f)
            if essay is None or piece_status(essay, piece) is not None:
                continue
            out.append({"key": f, "label": f"Produce {_PRODUCE_WORDS[f]}", "enabled": True, "note": "", "piece": piece})
            continue
        status = unit_status(idea, f)
        output = _output_of(idea, f)
        if status is None or (status == OUT.FAILED and output is not None):
            out.append({"key": f, "label": f"Produce {_PRODUCE_WORDS[f]}", "enabled": True, "note": ""})
    return out


_PRODUCE_WORDS = {ESSAY: "essay", LINKEDIN: "LinkedIn post", TWEET: "tweet"}


def also_note(idea) -> str:
    """What "Also produce" does for this idea, from what the Mac last reported about its shared argument."""
    row = _row(idea)
    status = row.argument_status if row else None
    if status == "passed" and row.topic_folder:
        return (
            "Your Mac writes it from the research and argument behind this idea, "
            "so it states the same facts and the same take."
        )
    if status == "running":
        return "Your Mac is checking the sources and the argument for this idea. It writes this format after they pass."
    return "Your Mac checks the sources and the argument from the idea's research first, then writes it."


def produce(idea, fmt: str, user, page_path: str = "", *, announce: bool = True) -> list[IdeaOutput]:
    """Produce a written idea as one more type, from the same research and argument (phase 6, EXE-328).

    The type is queued as a pick queues it: a LinkedIn post through a chat
    request, a tweet as a ``write`` job, an essay with its argument. It is
    marked ``uses_argument``, so the Mac writes it from the idea's shared
    argument file, or runs the argument step first when that file doesn't exist.
    The idea's own type and any other type already produced stay as they are,
    and the card appears on the new type's board. A tweet has no board: it shows on the Tweets page.
    """
    if fmt not in ENABLED_FORMATS:
        raise ReviewError("An idea is produced as an essay, a LinkedIn post, or a tweet.")
    idea = (
        Idea.objects.select_related("group", "workspace", "review_idea")
        .prefetch_related("outputs", "essays__piece_jobs")
        .get(id=idea.id)
    )
    found = _done_formats(idea)
    if OUT.WRITTEN not in found.values():
        raise ReviewError("Nothing is written from this idea yet. Move it to Write these to write it.", status=409)
    word = FORMAT_LABELS[fmt].lower()
    status = unit_status(idea, fmt)
    if status in (OUT.QUEUED, OUT.WRITING):
        raise ReviewError(f"The {word} from this idea is being written.", status=409)
    if status == OUT.WRITTEN:
        raise ReviewError(f"The {word} from this idea is already written.", status=409)
    if status == OUT.FAILED and _output_of(idea, fmt) is None:
        raise ReviewError(f"The {word} from this idea wasn't written. Press Try again to write it.", status=409)
    with transaction.atomic():
        if idea.post_id and not IdeaOutput.objects.filter(idea=idea, format=LINKEDIN).exists():
            # A post linked before outputs existed: record it, so the card counts it as written.
            IdeaOutput.objects.create(
                workspace_id=idea.workspace_id, idea=idea, format=LINKEDIN, post_id=idea.post_id, status=OUT.WRITTEN
            )
    started = start_writing(idea, user, page_path, announce=announce, shared=True, only=[fmt], formats=[fmt])
    if fmt == pipeline_of(idea):
        # The idea's own type, produced from a tweet that was written first: the card was still in Ideas on its
        # own board, and now moves to the column of the work.
        settle(idea, force=True)
    return started


def idea_of_post(post) -> Idea | None:
    """The idea a LinkedIn post was written from, or ``None`` for a post with no idea behind it."""
    out = IdeaOutput.objects.filter(post=post, format=LINKEDIN).select_related("idea").first()
    if out is not None:
        return out.idea
    return Idea.objects.filter(post=post).first()


def thought_url(idea) -> str:
    """The page of a Founder Thought's three pieces, or an empty string for an idea of any other type."""
    if idea is None or pipeline_of(idea) != THOUGHT:
        return ""
    return reverse("review:thought", kwargs={"workspace_id": idea.workspace_id, "idea_id": idea.id})


def idea_of_tweet(tweet) -> Idea | None:
    """The idea a tweet was written from, or ``None`` for a tweet from before the single ideas queue."""
    out = IdeaOutput.objects.filter(tweet=tweet).select_related("idea").first()
    return out.idea if out else None


_SIBLING_WORDS = {LINKEDIN: "post", TWEET: "tweet", ESSAY: "essay", SCRIPT: "video script"}


def board_url(workspace_id, pipeline: str) -> str:
    """The address of one type's Ideas board, or an empty string for a type with no board: a tweet."""
    name = BOARD_URL_NAMES.get(pipeline)
    return reverse(name, kwargs={"workspace_id": workspace_id}) if name else ""


BOARD_URL_NAMES = {
    THOUGHT: "composer:ideas_thoughts",
    ESSAY: "composer:ideas_essays",
    LINKEDIN: "composer:ideas_linkedin",
}


def related_view(idea, current: str, *, written: bool = True) -> dict | None:
    """What a written post's page or a tweet's card shows about the other types of its idea.

    ``siblings`` links each other type ("Also written as: tweet"), or says it
    is queued, being written, or not written. ``also`` lists the types not yet
    produced, for "Also produce", when *written* is true. ``None`` for an item
    with no idea behind it.
    """
    if idea is None:
        return None
    idea = (
        Idea.objects.select_related("group", "workspace", "review_idea")
        .prefetch_related("outputs", "essays__piece_jobs")
        .get(id=idea.id)
    )
    siblings = []
    outs = _outputs(idea)
    if idea.post_id and not any(o.format == LINKEDIN for o in outs):
        outs = [IdeaOutput(idea=idea, format=LINKEDIN, post_id=idea.post_id, status=OUT.WRITTEN), *outs]
    for out in outs:
        if out.format == current:
            continue
        word = _SIBLING_WORDS.get(out.format, out.format)
        view = {"format": out.format, "word": word, "status": out.status, "link": ""}
        if out.status == OUT.WRITTEN:
            view["link"] = _output_link(out, idea.workspace_id)
        elif out.status == OUT.FAILED:
            view["text"] = f"The {word} wasn't written: {out.failure_reason or 'the Mac gave no reason.'}"
        elif out.status == OUT.WRITING:
            view["text"] = f"The {word} is being written."
        else:
            view["text"] = f"The {word} is queued."
        siblings.append(view)
    also = produce_options(idea) if written else []
    thought = pipeline_of(idea) == THOUGHT
    return {
        "idea": idea,
        "idea_id": str(idea.id),
        # The idea's home board. Empty for an idea whose home is a tweet: the pages name it without a link.
        "board_url": board_url(idea.workspace_id, pipeline_of(idea)),
        # EXE-329. A post or a tweet of a Founder Thought is labeled, and links to the page of all three pieces.
        "is_thought": thought,
        "thought_url": reverse("review:thought", kwargs={"workspace_id": idea.workspace_id, "idea_id": idea.id})
        if thought
        else "",
        "written_links": [s for s in siblings if s["link"]],
        "others": [s for s in siblings if not s["link"]],
        "also": also,
        "also_open": any(o["enabled"] for o in also),
        "also_note": also_note(idea),
    }


# ---------------------------------------------------------------------------
# What the board, the chat, and the Mac read
# ---------------------------------------------------------------------------


def _outputs(idea) -> list[IdeaOutput]:
    return sorted(idea.outputs.all(), key=lambda o: ALL_FORMATS.index(o.format) if o.format in ALL_FORMATS else 9)


def output_payload(out: IdeaOutput) -> dict:
    return {
        "id": str(out.id),
        "format": out.format,
        "label": FORMAT_LABELS.get(out.format, out.format),
        "status": out.status,
        "post_id": str(out.post_id) if out.post_id else None,
        "tweet_id": str(out.tweet_id) if out.tweet_id else None,
        "request_id": str(out.request_id) if out.request_id else None,
        "failure_reason": out.failure_reason,
        # Phase 6: written from the idea's shared argument file, what the Mac wrote it from, and the failed step.
        "uses_argument": bool(out.uses_argument),
        "written_from": out.written_from,
        "failed_step": out.failed_step,
        # Phase 7: the essay written. ``not_before`` is empty since 8 December 2026: an essay waits for its
        # approved argument, not for a day.
        "not_before": out.not_before.isoformat() if out.not_before else None,
        "essay_id": str(out.essay_id) if out.essay_id else None,
        "created_at": out.created_at.isoformat(),
    }


def write_job_body(out: IdeaOutput) -> dict:
    """What a claimed ``write`` job carries: the output with its claim, and the idea with its research. An essay
    carries ``essay_argument``: the argument the owner approved, his direct edits included, as its only brief."""
    from . import essay_arguments

    body = {
        "output": {**output_payload(out), "claim_token": str(out.claim_token) if out.claim_token else None},
        "idea": payload(out.idea),
    }
    if out.format == ESSAY:
        # An essay job writes the essay and its cartoon only (EXE-328). Its LinkedIn post and tweet are separate
        # ``piece`` jobs the owner asks for from the essay's page. ``pieces`` lists any to write with it: none.
        body["pieces"] = []
    if out.format == ESSAY:
        arg = EssayArgument.objects.filter(output=out).first()
        body["essay_argument"] = essay_arguments.payload(arg) if arg else None
    return body


def payload(idea) -> dict:
    row = _row(idea)
    return {
        "id": str(idea.id),
        "title": idea.title,
        "text": idea.description,
        "tags": idea.tags or [],
        # A cleared idea is off the boards (EXE-330); only the research listing includes it.
        "column": CLEARED if is_cleared(row) else column_of(idea),
        "cleared": is_cleared(row),
        "cleared_on": today(row.cleared_at).isoformat() if is_cleared(row) else None,
        "post_id": str(idea.post_id) if idea.post_id else None,
        "batch": row.batch if row else None,
        "number": row.number if row else None,
        "source_id": row.source_id if row else None,
        # A card the owner typed has no research, even when its formats changed.
        "research": (row.research or None) if row else None,
        "news_date": row.news_date.isoformat() if row and row.news_date else None,
        "expires_on": row.expires_on.isoformat() if row and row.expires_on else None,
        "expires_reason": (row.expires_reason or None) if row else None,
        # True while the card is in Discarded because it expired, not because the owner discarded it.
        "expired": is_expired(row),
        "origin": origin_of(row),
        "suggested_formats": suggested_of(row),
        "formats_reason": (row.formats_reason or None) if row else None,
        # The types the idea is written as: its own pipeline, and any other type with an output.
        "pipeline": pipeline_of(idea),
        "formats": list(THOUGHT_FORMATS)
        if pipeline_of(idea) == THOUGHT
        else [f for f in FORMATS if f == pipeline_of(idea) or any(o.format == f for o in idea.outputs.all())],
        "outputs": [output_payload(o) for o in _outputs(idea)],
        # The column the idea shows in on each Ideas board (EXE-328). A board with no card is left out. A tweet has
        # no board: ``outputs`` gives its state.
        "columns": {f: c for f in BOARD_PIPELINES if (c := board_column(idea, f)) is not None},
        # The idea's shared research and argument on the Mac, as the Mac last reported it (phase 6).
        "topic_folder": (row.topic_folder or None) if row else None,
        "argument_status": (row.argument_status or None) if row else None,
        "argument_reason": (row.argument_reason or None) if row else None,
        "created_at": idea.created_at.isoformat(),
    }


def listing(workspace, *, research=True, cleared=False, now: dt.datetime | None = None) -> list[dict]:
    """Every idea on the board, newest batch first. The researchers read it to avoid repeats.

    A card outside the five columns, such as one in the upstream "Unassigned" group, shows in Ideas on
    the board, so it is listed in Ideas here too (EXE-282).

    A cleared idea is off the boards and out of the chat's listing (EXE-330). With *cleared*, as the researchers ask,
    the ideas cleared in the last ``CLEARED_RESEARCH_DAYS`` days are listed too, with ``cleared`` true.
    """
    ideas = (
        Idea.objects.filter(workspace=workspace)
        .select_related("group", "review_idea")
        .prefetch_related("outputs", "essays__piece_jobs")
        .order_by("-review_idea__batch", "review_idea__number", "-created_at")
    )
    if cleared:
        since = (now or timezone.now()) - dt.timedelta(days=CLEARED_RESEARCH_DAYS)
        ideas = ideas.filter(Q(review_idea__cleared_at__isnull=True) | Q(review_idea__cleared_at__gte=since))
    else:
        ideas = ideas.filter(review_idea__cleared_at__isnull=True)
    out = []
    for idea in ideas:
        row = payload(idea)
        if not research:
            row.pop("research")
        out.append(row)
    return out


# ---------------------------------------------------------------------------
# The card
# ---------------------------------------------------------------------------

_WORKING_TEXT = {
    LINKEDIN: "Your Mac is writing this post. The chat says when it's ready to review. Nothing is scheduled.",
    TWEET: "Your Mac is writing this tweet. The chat says when it's on the Tweets page.",
    ESSAY: "Argument approved, essay being written. The chat says when it's ready to review.",
    SCRIPT: "Your Mac is writing this video script. It's ready to read and film on the Founder Thought's page.",
}
_CHECKING_TEXT = (
    "Your Mac is checking the sources and the argument first. Every format of this idea is written from them."
)
_HELD_TEXT = "Waits for the sources and the argument. Your Mac writes it after they pass."
_OPEN_TEXT = {
    LINKEDIN: "Open the post",
    TWEET: "Open the tweet",
    ESSAY: "Open the essay",
    SCRIPT: "Open the script",
}
_SCRIPT_WAITS = (
    "Queued. Your Mac writes it within a minute when it has the Founder Thoughts update. "
    "Until it has the update, the script waits."
)


def _output_link(out: IdeaOutput, workspace_id) -> str:
    if out.format == LINKEDIN and out.post_id:
        return reverse("review:item", kwargs={"workspace_id": workspace_id, "post_id": out.post_id})
    if out.format == TWEET and out.tweet_id:
        return reverse("review:tweets", kwargs={"workspace_id": workspace_id}) + f"#tweet-{out.tweet_id}"
    if out.format == ESSAY and out.essay_id:
        return reverse("review:essay", kwargs={"workspace_id": workspace_id, "essay_id": out.essay_id})
    if out.format == SCRIPT:
        return reverse("review:thought", kwargs={"workspace_id": workspace_id, "idea_id": out.idea_id})
    return ""


def _piece_line(idea, essay: Essay, fmt: str, apart: bool = False) -> dict | None:
    """The card's line for an essay's introduction piece, when the type has no output of its own."""
    piece = PIECE_OF[fmt]
    status = piece_status(essay, piece)
    if status is None:
        return None
    label = FORMAT_LABELS[fmt] + (" that introduces the essay" if apart else "")
    view = {"format": fmt, "label": label, "status": status, "piece": piece}
    if status == OUT.WRITTEN:
        post_id, tweet_id = essay.intro_post_id, essay.intro_tweet_id
        out = IdeaOutput(idea=idea, format=fmt, post_id=post_id if fmt == LINKEDIN else None, status=OUT.WRITTEN)
        if fmt == TWEET:
            url = reverse("review:tweets", kwargs={"workspace_id": idea.workspace_id}) + f"#tweet-{tweet_id}"
        else:
            url = _output_link(out, idea.workspace_id)
        view.update(link=url, link_text=_OPEN_TEXT[fmt])
    elif status == OUT.FAILED:
        reason = (essay.missing_pieces or {}).get(piece) or "the Mac gave no reason."
        view.update(text=f"Not written: {reason}", piece_retry=True)
    elif status == OUT.WRITING:
        view.update(text=f"Your Mac is writing this {_PRODUCE_WORDS[fmt]} from the essay.")
    else:
        view.update(text="Queued. Your Mac starts it within a minute when it's on.")
    return view


def card_view(idea, pipeline: str | None = None) -> dict:
    """What a card shows on *pipeline*'s board: that type's line and state, and what it can still produce.

    A card on a board that isn't the idea's home says where it comes from, for
    example "From the essay". It shows only this board's type: its output line,
    its status, its Try again, and its link. A tweet has no Ideas board, so the
    card on the idea's home board also shows the tweet written from it: its
    status, its Try again, and its link to the Tweets page.
    """
    row = _row(idea)
    pipeline = pipeline or pipeline_of(idea)
    home = pipeline_of(idea)
    column = board_column(idea, pipeline) or column_of(idea)
    outputs = []
    found = [
        o
        for o in _outputs(idea)
        if o.format == pipeline
        or (pipeline == THOUGHT and o.format in THOUGHT_FORMATS)
        or (pipeline == home and o.format == TWEET)
    ]
    if pipeline == THOUGHT and idea.post_id and not any(o.format == LINKEDIN for o in found):
        found = [IdeaOutput(idea=idea, format=LINKEDIN, post_id=idea.post_id, status=OUT.WRITTEN), *found]
    if not found and pipeline == LINKEDIN and idea.post_id:
        # A card linked to a post before outputs existed.
        found = [IdeaOutput(idea=idea, format=LINKEDIN, post_id=idea.post_id, status=OUT.WRITTEN)]
    checking = bool(row and row.argument_status == "running")
    post_busy = any(o.format == LINKEDIN and o.status in (OUT.QUEUED, OUT.WRITING) for o in idea.outputs.all())
    for out in found:
        url = _output_link(out, idea.workspace_id)
        view = {"format": out.format, "label": FORMAT_LABELS.get(out.format, out.format), "status": out.status}
        if out.status == OUT.WRITTEN:
            view.update(link=url, link_text=_OPEN_TEXT.get(out.format, "Open it"))
        elif out.status == OUT.WRITING:
            text = (
                _CHECKING_TEXT
                if checking and out.format != ESSAY
                else _WORKING_TEXT.get(out.format, "Your Mac is writing it.")
            )
            view.update(text=text)
            if url:
                view.update(link=url, link_text="Open its place on the Review board")
            elif out.format == ESSAY:
                from . import essay_arguments

                arg = EssayArgument.objects.filter(output=out).first()
                if arg is not None:
                    view.update(link=essay_arguments.url_for(arg), link_text="Open the argument")
        elif out.status == OUT.FAILED:
            what = "Argument not drafted" if out.failed_step == "essay_argument" else "Not written"
            view.update(text=f"{what}: {out.failure_reason or 'the Mac gave no reason.'}", retry=True)
        elif out.format == ESSAY:
            # The essay's argument is drafted, revised, or waits for the owner's approval.
            from . import essay_arguments

            arg = EssayArgument.objects.filter(output=out).first()
            line = essay_arguments.card_line(arg) if arg else {"text": "Your Mac drafts the argument within a minute."}
            view.update(waiting=True, **line)
        elif out.uses_argument and out.format != LINKEDIN and post_busy and not _argument_passed(idea):
            view.update(text=_HELD_TEXT)
        elif out.format == SCRIPT:
            view.update(text=_SCRIPT_WAITS)
        else:
            view.update(text="Queued. Your Mac starts it within a minute when it's on.")
        outputs.append(view)
    if pipeline in PIECE_OF:
        # The essay's introduction piece is a second line when the idea also has its own output of this type.
        essay = _live_essay(idea)
        line = _piece_line(idea, essay, pipeline, apart=bool(outputs)) if essay is not None else None
        if line is not None:
            outputs.append(line)
    # A card in Written offers the types not yet produced: from an essay, its introduction pieces.
    also = produce_options(idea, via_essay=pipeline == ESSAY) if column == WRITTEN else []
    if not any(o["enabled"] for o in also):
        also = []
    unwritten = not has_work(idea)
    return {
        "pipeline": pipeline,
        "origin": ORIGIN_LABELS.get(origin_of(row), "") if pipeline == home else "",
        "source": f"From {SOURCE_WORDS[home]}" if pipeline != home else "",
        # The editor's Type select moves an idea that has no work yet to another pipeline.
        "retype": unwritten and pipeline == home,
        "types": [{"key": f, "label": PIPELINE_LABELS[f], "selected": f == home} for f in BOARD_PIPELINES],
        "outputs": outputs,
        "also": also,
        "also_note": also_note(idea) if also else "",
    }
