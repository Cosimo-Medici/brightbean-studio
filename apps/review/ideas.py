"""Post ideas: the weekly research batch and the owner's pick.

The Ideas page is a Kanban board of ``composer.Idea`` cards
in ``composer.IdeaGroup`` columns. This module gives five of those columns a job:

* **Ideas** holds every idea that is neither written nor discarded. The Sunday
  research adds its batch at the top.
* **Write these** is the pick. Moving a card here queues a request for the
  worker on the owner's Mac, which writes the post and sends it to the Review
  board.
* **Writing** holds each idea while the Mac writes its post. The card links to
  the post's place on the Review board.
* **Discarded** holds the ideas the owner rejected. A card here can move to
  **Write these** later.
* **Written** holds each idea whose post is ready to review, linked to that post.

The owner moves cards by dragging them, by picking a column in the card's
editor, or by saying so in the workspace chat.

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

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.composer.models import Idea, IdeaGroup, Post

from . import chat
from .models import ReviewIdea, WorkspaceChatRequest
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
# Columns the owner or the chat can move an idea to. The post's progress sets "Writing" and "Written".
MOVE_TO = (IDEAS, WRITE, DISCARDED)

MAX_BATCH = 20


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


def card_text(topic: dict) -> str:
    """The card's text: the take first, because the card shows the first two lines."""
    kind = "A story readers follow" if topic.get("kind") == "followed" else "A story almost nobody covers"
    lines = [
        _line("Your take", topic.get("angle")),
        _line("What everyone says", topic.get("common_take")),
        _line("The fact most readers don't know", topic.get("surprise")),
        _line("Source", topic.get("surprise_url")),
        _line("Why it matters", topic.get("why_it_matters")),
        _line("Kind", kind),
    ]
    return "\n\n".join(line for line in lines if line)


def _tags(topic: dict) -> list[str]:
    names = [str(n).strip()[:40] for n in topic.get("headliner") or [] if str(n).strip()]
    kind = "Followed" if topic.get("kind") == "followed" else "Overlooked"
    return [kind, *names][:6]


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
    row = getattr(idea, "review_idea", None)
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
    Running it twice moves nothing the second time.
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
            moved_count += 1
    return moved_count


def _note_restore(idea) -> None:
    """Record that the owner moved an expired card out of **Discarded**, so it doesn't expire again."""
    row = ReviewIdea.objects.filter(idea_id=idea.id).first()
    if row is None or not is_expired(row) or column_of(idea) == DISCARDED:
        return
    row.restored_at = timezone.now()
    row.save(update_fields=["restored_at", "updated_at"])


def digest(batch: str, rows: list[Idea]) -> str:
    """The chat message that lists a new batch, numbered, so the owner can pick by number.

    A time-sensitive idea ends with the last day it is current.
    """
    lines = [f"{len(rows)} post ideas for the week of {batch} are on the Ideas board, at the top of Ideas."]
    for n, idea in enumerate(rows, start=1):
        take = (idea.review_idea.research or {}).get("angle") or ""
        expires_on = idea.review_idea.expires_on
        lines.append(
            f"{n}. {idea.title}"
            + (f"\nYour take: {' '.join(take.split())}" if take else "")
            + (f"\nExpires on {expires_on:%A}, {day_label(expires_on)}." if expires_on else "")
        )
    lines.append(
        'Tell me which to write, for example "write 1, 4, and 7", or drag those cards to Write these. '
        "The others stay in Ideas until you write or discard them."
    )
    return "\n\n".join(lines)


def submit_batch(workspace, batch: str, topics: list[dict], *, announce=True) -> dict:
    """Put a research batch on the board. Returns ``{"ideas": [...], "created": n}``.

    A repeat submit of the same batch updates the cards that are still in
    **Ideas** and leaves alone any card the owner already moved.
    """
    batch = (batch or "").strip()
    if not batch:
        raise ReviewError("Name the batch, for example the Monday date 2026-12-07.")
    if not topics:
        raise ReviewError("Send at least one idea.")
    if len(topics) > MAX_BATCH:
        raise ReviewError(f"A batch holds at most {MAX_BATCH} ideas.")
    timings = []
    for n, topic in enumerate(topics, start=1):
        if not str(topic.get("headline") or "").strip():
            raise ReviewError(f"Idea {n} has no headline.")
        timings.append(timing(topic, n))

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
                    **timings[n - 1],
                )
                created += 1
            else:
                idea = row.idea
                if idea.group_id == ideas_column.id:
                    idea.title, idea.description, idea.tags, idea.position = title, card_text(topic), _tags(topic), n
                    idea.save(update_fields=["title", "description", "tags", "position", "updated_at"])
                    row.research = topic
                    for key, value in timings[n - 1].items():
                        setattr(row, key, value)
                    row.save(update_fields=["research", *TIMING_FIELDS, "updated_at"])
            rows.append(Idea.objects.select_related("group", "review_idea").get(id=idea.id))
        if announce and created:
            chat.agent_message(workspace, digest(batch, rows), changed=True)
    return {"ideas": rows, "created": created}


def open_write_request(idea):
    return WorkspaceChatRequest.objects.filter(idea=idea, status__in=WorkspaceChatRequest.OPEN_STATUSES).first()


def start_writing(idea, user, page_path: str = "") -> WorkspaceChatRequest | None:
    """Queue the worker on the Mac to write a post from *idea*. Returns the request, or ``None`` if one is under way."""
    if idea.post_id is not None or open_write_request(idea) is not None:
        return None
    request = chat.send(idea.workspace, user, f'Write a post from the idea "{idea.title}".', page_path)
    request.idea = idea
    request.save(update_fields=["idea", "updated_at"])
    return request


def moved(idea, user, previous_group_id, *, can_write: bool, page_path: str = ""):
    """Call after the owner moves *idea* to a column. A move into **Write these** starts the writer.

    A move out of **Discarded** keeps an expired card from expiring again.
    """
    if not idea.group_id or str(idea.group_id) == str(previous_group_id or ""):
        return None
    _note_restore(idea)
    if not can_write or idea.group.name != WRITE:
        return None
    return start_writing(idea, user, page_path)


def move(idea, column: str, *, post: Post | None = None) -> Idea:
    """Move *idea* to the named column.

    With *post*, link the post written from it. The idea goes to **Writing**
    while the post is still in production, and to **Written** once it is ready.
    """
    columns = ensure_columns(idea.workspace)
    if post is not None:
        taken = Idea.objects.filter(post=post).exclude(id=idea.id).exists()
        if taken:
            raise ReviewError("That post was written from another idea.", status=409)
        idea.post = post
        column = WRITING if in_production(post) else WRITTEN
    elif column not in MOVE_TO:
        raise ReviewError(f"Move an idea to one of: {', '.join(MOVE_TO)}.")
    idea.group = columns[column]
    idea.save(update_fields=["group", "post", "updated_at"])
    _note_restore(idea)
    return idea


def in_production(post) -> bool:
    """True until the producer submits the finished post for review."""
    statuses = set(post.platform_posts.values_list("status", flat=True))
    return not statuses or statuses == {"draft"}


def post_submitted(post) -> Idea | None:
    """Call after a producer submits *post*. Its idea moves from **Writing** to **Written** once the post is ready."""
    idea = Idea.objects.select_related("group").filter(post=post, group__name=WRITING).first()
    if idea is None or in_production(post):
        return None
    idea.group = ensure_columns(idea.workspace)[WRITTEN]
    idea.save(update_fields=["group", "updated_at"])
    return idea


def payload(idea) -> dict:
    row = getattr(idea, "review_idea", None)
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
        "research": row.research if row else None,
        "news_date": row.news_date.isoformat() if row and row.news_date else None,
        "expires_on": row.expires_on.isoformat() if row and row.expires_on else None,
        "expires_reason": (row.expires_reason or None) if row else None,
        # True while the card is in Discarded because it expired, not because the owner discarded it.
        "expired": is_expired(row),
        "created_at": idea.created_at.isoformat(),
    }


def listing(workspace, *, research=True) -> list[dict]:
    """Every idea on the board, newest batch first. The researcher reads it to avoid repeats.

    A card outside the five columns, such as one in the upstream "Unassigned" group, shows in Ideas on
    the board, so it is listed in Ideas here too (EXE-282).
    """
    ideas = (
        Idea.objects.filter(workspace=workspace)
        .select_related("group", "review_idea")
        .order_by("-review_idea__batch", "review_idea__number", "-created_at")
    )
    out = []
    for idea in ideas:
        row = payload(idea)
        if not research:
            row.pop("research")
        out.append(row)
    return out
