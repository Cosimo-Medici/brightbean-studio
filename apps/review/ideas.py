"""Ideas: one queue for every format, from every research run, and the owner's pick (EXE-282).

The Ideas page is a Kanban board of ``composer.Idea`` cards
in ``composer.IdeaGroup`` columns. This module gives five of those columns a job:

* **Ideas** holds every idea that is neither written nor discarded. The Sunday
  research and the two daily runs add their ideas at the top.
* **Write these** is the pick. Moving a card here queues one writing job for
  each format ticked on the card: a LinkedIn post, a tweet, or both. Essays
  arrive in a later update (phase 7).
* **Writing** holds each idea while any of its formats is being written.
* **Discarded** holds the ideas the owner rejected. A card here can move to
  **Write these** later. Its queued jobs are cancelled, so a discarded idea is
  never written.
* **Written** holds each idea whose every picked format is written, with a link
  to each: "Open the post", "Open the tweet".

Each researched idea carries its ``origin`` (``weekly`` for the Sunday
research, ``daily`` for the 10 a.m. and 2:30 p.m. runs), the formats the
research suggests with a one-line reason, and the formats the owner selected,
which start as the suggestion. ``IdeaOutput`` records each format written from
an idea. A LinkedIn output is written through a chat request that names the
idea, as before, and its post also fills ``Idea.post``. A tweet output is a job
the Mac claims with the kind ``write``. A failed output shows its reason on the
card with a "Try again" control, and doesn't stop the other format.

The owner moves cards by dragging them, by picking a column in the card's
editor, or by saying so in the workspace chat ("write 3 as a tweet and a post").

Each card in **Ideas** shows its age, counted in New York days from the day it
reached the board. The research marks an idea as time-sensitive with
``expires_on``, the last day the idea is current. A time-sensitive card shows
when it expires, and the day after that date the background task
``run_idea_expiry_cycle`` moves it from **Ideas** to **Discarded**, where it
reads "Expired on 12 December". Only cards in **Ideas** expire. When the owner
moves an expired card out of **Discarded**, it doesn't expire again (EXE-282).
"""

from __future__ import annotations

import datetime as dt
import re
import uuid

from django.db import transaction
from django.db.models import F, Q
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import Idea, IdeaGroup, Post

from . import chat
from .models import IdeaOutput, ReviewIdea, WorkspaceChatRequest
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
# The formats the Mac writes. Essays arrive in phase 7; until then an essay suggestion is stored and not written.
ENABLED_FORMATS = (LINKEDIN, TWEET)
FORMAT_LABELS = {ESSAY: "Essay", LINKEDIN: "LinkedIn post", TWEET: "Tweet"}
FORMAT_WORDS = {ESSAY: "an essay", LINKEDIN: "a post", TWEET: "a tweet"}
ESSAY_LATER = "Essays arrive in a later update"
ORIGINS = ("weekly", "daily")
ORIGIN_LABELS = {"weekly": "Sunday research", "daily": "Daily research"}
# What each research run suggests when it sends no formats, as an older Mac does.
DEFAULT_SUGGESTION = {"weekly": [LINKEDIN], "daily": [TWEET]}
NO_FORMAT = "Tick a format before you move this card to Write these."
MAX_FORMATS_REASON = 500
WRITE_CLAIM_SECONDS = 60 * 60
MAX_WRITE_CLAIM_SECONDS = 4 * 60 * 60


def format_info() -> list[dict]:
    """Every format as the Mac reads it. The hub lists these only when it has one ideas queue for every format."""
    return [{"key": f, "label": FORMAT_LABELS[f], "enabled": f in ENABLED_FORMATS} for f in FORMATS]


def clean_formats(value, where: str = "The formats") -> list[str]:
    """A list of format keys in the board's order, without repeats. Anything else is refused."""
    if value is None:
        return []
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise ReviewError(f'{where} must be a list such as ["linkedin", "tweet"].')
    unknown = sorted({str(v) for v in value} - set(FORMATS))
    if unknown:
        raise ReviewError(
            f"{where} name an unknown format: {', '.join(unknown)}. The formats are {', '.join(FORMATS)}."
        )
    return [f for f in FORMATS if f in value]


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
    """The research's suggestion. A row from before the formats suggests its origin's default."""
    if row is None:
        return []
    if row.suggested_formats is None:
        return list(DEFAULT_SUGGESTION.get(origin_of(row), [LINKEDIN]))
    return [f for f in FORMATS if f in row.suggested_formats]


def selected_of(row: ReviewIdea | None) -> list[str]:
    """The formats a move to **Write these** writes. A card with no row writes a LinkedIn post, as before."""
    if row is None:
        chosen = [LINKEDIN]
    elif row.formats is None:
        chosen = suggested_of(row)
    else:
        chosen = row.formats
    return [f for f in ENABLED_FORMATS if f in chosen]


def selected_formats(idea) -> list[str]:
    return selected_of(_row(idea))


def ensure_row(idea) -> ReviewIdea:
    """The idea's research row. A card the owner typed gets one the first time its formats change."""
    row = ReviewIdea.objects.filter(idea_id=idea.id).first()
    if row is None:
        row = ReviewIdea.objects.create(
            workspace_id=idea.workspace_id,
            idea=idea,
            source_id=f"card:{idea.id}",
            batch="",
            number=0,
            research={},
            origin="owner",
            suggested_formats=[],
            formats=[LINKEDIN],
        )
    return row


def set_formats(idea, formats) -> ReviewIdea:
    """Save the owner's selection. An essay can't be selected until phase 7."""
    chosen = clean_formats(formats)
    if ESSAY in chosen:
        raise ReviewError(f"{ESSAY_LATER}. Tick a LinkedIn post or a tweet.", status=409)
    row = ensure_row(idea)
    row.formats = chosen
    row.save(update_fields=["formats", "updated_at"])
    return row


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


def _line(label: str, text) -> str:
    text = " ".join(str(text or "").split())
    return f"{label}: {text}" if text else ""


KIND_LABELS = {"followed": "A story readers follow", "overlooked": "A story almost nobody covers"}


def card_text(topic: dict) -> str:
    """The card's text: the take first, because the card shows the first two lines."""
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


def is_expired(row: ReviewIdea | None) -> bool:
    """True for an idea the hub moved to Discarded because it expired, until the owner moves it out."""
    return bool(row and row.expired_at and not row.restored_at)


def card_labels(idea, now: dt.datetime | None = None) -> dict:
    """The age and expiry lines a card shows. Empty strings for a card that shows none.

    * A card in **Ideas** shows its age, and when it expires if it is time-sensitive.
    * A card that expired shows "Expired on 12 December" in **Discarded**.
    * A card in any other column shows neither.
    """
    row = _row(idea)
    column = column_of(idea)
    labels = {"age": "", "expiry": "", "expired": ""}
    if column == IDEAS:
        labels["age"] = age_label(idea.created_at, now)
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


# ---------------------------------------------------------------------------
# A research batch
# ---------------------------------------------------------------------------


def _batch_label(batch: str) -> str:
    """A daily batch such as 2026-12-08-am, in words: "the morning research on 8 December"."""
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2})-(am|pm)", batch or "")
    if not match:
        return "the daily research"
    day = dt.date.fromisoformat(match.group(1))
    half = "morning" if match.group(2) == "am" else "afternoon"
    return f"the {half} research on {day_label(day)}"


def _fits_sentence(formats) -> str:
    words = fits_words(formats)
    return f"{words[0].upper()}{words[1:]}." if words else ""


def digest(batch: str, rows: list[Idea], origin: str = "weekly") -> str:
    """The chat message that lists a new batch, numbered, so the owner can pick by number.

    Each idea says the formats the research suggests in words. The Sunday
    message gives each idea's take and the last day it is current. A daily
    message is one line per idea.
    """
    if origin == "daily":
        lines = [
            f"{len(rows)} {'idea' if len(rows) == 1 else 'ideas'} from {_batch_label(batch)}, at the top of Ideas:"
        ]
        for n, idea in enumerate(rows, start=1):
            fits = fits_words(suggested_of(idea.review_idea))
            lines.append(f"{n}. {idea.title}" + (f" ({fits})" if fits else ""))
        lines.append('Tell me which to write, for example "write 2 as a tweet", or drag the card to Write these.')
        return "\n".join(lines)
    lines = [f"{len(rows)} ideas for the week of {batch} are on the Ideas board, at the top of Ideas."]
    for n, idea in enumerate(rows, start=1):
        row = idea.review_idea
        take = (row.research or {}).get("angle") or ""
        fits = _fits_sentence(suggested_of(row))
        lines.append(
            f"{n}. {idea.title}"
            + (f"\nYour take: {' '.join(take.split())}" if take else "")
            + (f"\n{fits}" if fits else "")
            + (f"\nExpires on {row.expires_on:%A}, {day_label(row.expires_on)}." if row.expires_on else "")
        )
    lines.append(
        'Tell me which to write, for example "write 1, 4, and 7" or "write 3 as a tweet only", or drag those cards '
        "to Write these. Each card writes the formats ticked on it. The others stay in Ideas until you write or "
        "discard them."
    )
    return "\n\n".join(lines)


def _suggestion(topic: dict, origin: str, n: int) -> tuple[list[str], str | None]:
    """The research's suggested formats and its reason. An older Mac sends none: its origin's default."""
    if topic.get("suggested_formats") is None:
        return list(DEFAULT_SUGGESTION[origin]), None
    suggested = clean_formats(topic.get("suggested_formats"), f"Idea {n}'s suggested formats")
    reason = " ".join(str(topic.get("formats_reason") or "").split())[:MAX_FORMATS_REASON]
    return suggested, reason or None


def submit_batch(workspace, batch: str, topics: list[dict], *, origin: str = "weekly", announce=True) -> dict:
    """Put a research batch on the board. Returns ``{"ideas": [...], "created": n}``.

    *origin* is ``weekly`` for the Sunday research and ``daily`` for the 10 a.m.
    and 2:30 p.m. runs. A repeat submit of the same batch updates the cards that
    are still in **Ideas** and leaves alone any card the owner already moved. The
    owner's format selection starts as the research's suggestion, without an
    essay until phase 7, and a repeat submit keeps the selection.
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
    timings, suggestions = [], []
    for n, topic in enumerate(topics, start=1):
        if not str(topic.get("headline") or "").strip():
            raise ReviewError(f"Idea {n} has no headline.")
        timings.append(timing(topic, n))
        suggestions.append(_suggestion(topic, origin, n))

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
                    formats=[f for f in ENABLED_FORMATS if f in suggested],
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
                    for key, value in timings[n - 1].items():
                        setattr(row, key, value)
                    row.save(
                        update_fields=[
                            "research",
                            "origin",
                            "suggested_formats",
                            "formats_reason",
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


def start_writing(idea, user, page_path: str = "", *, announce: bool = True) -> list[IdeaOutput]:
    """Queue one writing job for each selected format of *idea*. Returns the outputs queued by this call.

    A format already queued, being written, or written isn't queued again. A
    failed one is queued again. The LinkedIn job is a chat request that names
    the idea, which the Mac writes with the post writer. The tweet job waits for
    the Mac's claim with the kind ``write``.
    """
    queued = []
    with transaction.atomic():
        idea = Idea.objects.select_for_update(of=("self",)).select_related("group", "workspace").get(id=idea.id)
        for fmt in selected_formats(idea):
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
            out.completed_at = None
            out.save()
            queued.append(out)
    settle(idea)
    return queued


def cancel_queued(idea) -> int:
    """Cancel the jobs of an idea that left the write columns: a queued or failed format is removed and never written.

    A format the Mac is already writing can't be stopped. A queued chat request
    for it closes without a message. Returns how many formats were cancelled.
    """
    cancelled = 0
    with transaction.atomic():
        for out in IdeaOutput.objects.select_for_update().filter(idea_id=idea.id, status__in=(OUT.QUEUED, OUT.FAILED)):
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
    return cancelled


def settle(idea, *, force: bool = False) -> Idea:
    """Put the card in the column its outputs call for.

    Every output written: **Written**. Any output being written, or some
    written and others not: **Writing**. Only queued or failed outputs:
    **Write these**. A card outside the write columns stays where the owner put
    it, unless *force*: a post linked to it from the chat brings it in.
    """
    idea = Idea.objects.select_related("group", "workspace").get(id=idea.id)
    column = column_of(idea)
    if column not in WRITE_FLOW and not force:
        return idea
    statuses = list(IdeaOutput.objects.filter(idea=idea).values_list("status", flat=True))
    if not statuses:
        return idea
    if all(s == OUT.WRITTEN for s in statuses):
        target = WRITTEN
    elif any(s in (OUT.WRITING, OUT.WRITTEN) for s in statuses):
        target = WRITING
    else:
        target = WRITE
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


def moved(idea, user, previous_group_id, *, can_write: bool, page_path: str = "") -> str | None:
    """Call after the owner moves *idea* to a column. Returns why the move was refused, or ``None``.

    A move into **Write these** queues one writing job for each selected
    format. A card with no format ticked goes back where it was, and the reason
    shows on the card. A move to **Ideas** or **Discarded** cancels the jobs
    not yet started. A move out of **Discarded** keeps an expired card from
    expiring again.
    """
    if not idea.group_id or str(idea.group_id) == str(previous_group_id or ""):
        return None
    _note_restore(idea)
    column = column_of(idea)
    if column == WRITE and not selected_formats(idea):
        _put_back(idea, previous_group_id)
        return NO_FORMAT
    if column in (IDEAS, DISCARDED):
        cancel_queued(idea)
    if not can_write or column != WRITE:
        return None
    start_writing(idea, user, page_path)
    return None


def move(idea, column: str, *, post: Post | None = None, user=None, formats=None) -> Idea:
    """Move *idea* to the named column from the chat.

    With *formats*, the selection changes first. A move to **Write these**
    queues one writing job per selected format, as a board move does. With
    *post*, link the LinkedIn post written from it: the idea goes to
    **Writing** while the post is in production, and on once every format is
    written.
    """
    columns = ensure_columns(idea.workspace)
    if formats is not None:
        set_formats(idea, formats)
        idea.refresh_from_db()
    if post is not None:
        return link_post(idea, post)
    if column not in MOVE_TO:
        raise ReviewError(f"Move an idea to one of: {', '.join(MOVE_TO)}.")
    if column == WRITE and not selected_formats(idea):
        raise ReviewError(NO_FORMAT, status=409)
    idea.group = columns[column]
    idea.save(update_fields=["group", "updated_at"])
    _note_restore(idea)
    if column in (IDEAS, DISCARDED):
        cancel_queued(idea)
    else:
        start_writing(idea, user, announce=False)
    return Idea.objects.select_related("group", "workspace", "review_idea").get(id=idea.id)


def link_post(idea, post: Post) -> Idea:
    """Link the LinkedIn post the Mac started from *idea*, and record it as the idea's LinkedIn output."""
    if Idea.objects.filter(post=post).exclude(id=idea.id).exists():
        raise ReviewError("That post was written from another idea.", status=409)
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


def post_submitted(post) -> Idea | None:
    """Call after a producer submits *post*. Its LinkedIn output is written once the post is ready."""
    outs = list(IdeaOutput.objects.filter(post=post, format=LINKEDIN).exclude(status=OUT.WRITTEN))
    legacy = Idea.objects.filter(post=post, group__name=WRITING).first()
    if (not outs and legacy is None) or in_production(post):
        return None
    for out in outs:
        out.status, out.completed_at, out.failure_reason = OUT.WRITTEN, timezone.now(), ""
        out.save(update_fields=["status", "completed_at", "failure_reason", "updated_at"])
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


def claim_write(workspace, claim_seconds=None) -> IdeaOutput | None:
    """Claim the oldest queued format the Mac writes as a job of its own (a tweet), or one whose claim ran out.

    Only an idea in **Write these** or **Writing** is written: a discarded or
    expired idea never is.
    """
    seconds = max(5 * 60, min(int(claim_seconds or WRITE_CLAIM_SECONDS), MAX_WRITE_CLAIM_SECONDS))
    now = timezone.now()
    with transaction.atomic():
        out = (
            IdeaOutput.objects.select_for_update(skip_locked=True, of=("self",))
            .filter(workspace=workspace, format__in=[f for f in ENABLED_FORMATS if f != LINKEDIN])
            .filter(Q(status=OUT.QUEUED) | Q(status=OUT.WRITING, claim_expires_at__lt=now))
            .filter(idea__group__name__in=(WRITE, WRITING))
            .order_by("created_at", "id")
            .first()
        )
        if out is None:
            return None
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


def tweet_written(workspace, output_id, claim_token, row: dict) -> IdeaOutput:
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
        if column_of(idea) == DISCARDED:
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
        out.save(update_fields=["tweet", "status", "failure_reason", "completed_at", "updated_at"])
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
    """Queue a failed format again. The card moves back to **Write these** or stays in **Writing**."""
    if not IdeaOutput.objects.filter(idea=idea, format=fmt, status=OUT.FAILED).exists():
        raise ReviewError("Only a format that wasn't written can be tried again.", status=409)
    with transaction.atomic():
        row = ensure_row(idea) if fmt not in selected_formats(idea) else None
        if row is not None:
            row.formats = [f for f in ENABLED_FORMATS if f in [*selected_of(row), fmt]]
            row.save(update_fields=["formats", "updated_at"])
            idea = Idea.objects.select_related("group", "workspace", "review_idea").get(id=idea.id)
    if column_of(idea) not in WRITE_FLOW:
        idea.group = ensure_columns(idea.workspace)[WRITE]
        idea.save(update_fields=["group", "updated_at"])
    return start_writing(idea, user, page_path)


# ---------------------------------------------------------------------------
# What the board, the chat, and the Mac read
# ---------------------------------------------------------------------------


def _outputs(idea) -> list[IdeaOutput]:
    return sorted(idea.outputs.all(), key=lambda o: FORMATS.index(o.format) if o.format in FORMATS else 9)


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
        "created_at": out.created_at.isoformat(),
    }


def write_job_body(out: IdeaOutput) -> dict:
    """What a claimed ``write`` job carries: the output with its claim, and the idea with its research."""
    return {
        "output": {**output_payload(out), "claim_token": str(out.claim_token) if out.claim_token else None},
        "idea": payload(out.idea),
    }


def payload(idea) -> dict:
    row = _row(idea)
    return {
        "id": str(idea.id),
        "title": idea.title,
        "text": idea.description,
        "tags": idea.tags or [],
        "column": column_of(idea),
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
        "formats": selected_of(row),
        "outputs": [output_payload(o) for o in _outputs(idea)],
        "created_at": idea.created_at.isoformat(),
    }


def listing(workspace, *, research=True) -> list[dict]:
    """Every idea on the board, newest batch first. The researchers read it to avoid repeats.

    A card outside the five columns, such as one in the upstream "Unassigned" group, shows in Ideas on
    the board, so it is listed in Ideas here too (EXE-282).
    """
    ideas = (
        Idea.objects.filter(workspace=workspace)
        .select_related("group", "review_idea")
        .prefetch_related("outputs")
        .order_by("-review_idea__batch", "review_idea__number", "-created_at")
    )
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
}
_OPEN_TEXT = {LINKEDIN: "Open the post", TWEET: "Open the tweet"}


def _output_link(out: IdeaOutput, workspace_id) -> str:
    if out.format == LINKEDIN and out.post_id:
        return reverse("review:item", kwargs={"workspace_id": workspace_id, "post_id": out.post_id})
    if out.format == TWEET and out.tweet_id:
        return reverse("review:tweets", kwargs={"workspace_id": workspace_id}) + f"#tweet-{out.tweet_id}"
    return ""


def card_view(idea) -> dict:
    """What a card shows about its formats: the origin, the toggles, the suggestion, and each output's state."""
    row = _row(idea)
    column = column_of(idea)
    selected, suggested = selected_of(row), suggested_of(row)
    editable = column in (IDEAS, DISCARDED)
    outputs = []
    found = _outputs(idea)
    if not found and idea.post_id:
        # A card linked to a post before outputs existed.
        found = [IdeaOutput(idea=idea, format=LINKEDIN, post_id=idea.post_id, status=OUT.WRITTEN)]
    for out in found:
        url = _output_link(out, idea.workspace_id)
        view = {"format": out.format, "label": FORMAT_LABELS.get(out.format, out.format), "status": out.status}
        if out.status == OUT.WRITTEN:
            view.update(link=url, link_text=_OPEN_TEXT.get(out.format, "Open it"))
        elif out.status == OUT.WRITING:
            view.update(text=_WORKING_TEXT.get(out.format, "Your Mac is writing it."))
            if url:
                view.update(link=url, link_text="Open its place on the Review board")
        elif out.status == OUT.FAILED:
            view.update(text=f"Not written: {out.failure_reason or 'the Mac gave no reason.'}", retry=True)
        else:
            view.update(text="Queued. Your Mac starts it within a minute when it's on.")
        outputs.append(view)
    return {
        "origin": ORIGIN_LABELS.get(origin_of(row), ""),
        "editable": editable,
        "toggles": [
            {
                "key": f,
                "label": FORMAT_LABELS[f],
                "checked": f in selected,
                "enabled": f in ENABLED_FORMATS,
                "note": "" if f in ENABLED_FORMATS else ESSAY_LATER,
            }
            for f in FORMATS
        ],
        "suggestion": f"Research suggests {fits_words(suggested)[len('fits ') :]}." if suggested else "",
        "reason": (row.formats_reason or "") if row else "",
        "no_format": NO_FORMAT if editable and not selected else "",
        "outputs": outputs,
    }
