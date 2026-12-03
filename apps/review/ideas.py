"""Post ideas: the weekly research batch, the owner's pick, and the back burner.

The Ideas board on the Create page is a Kanban board of ``composer.Idea`` cards
in ``composer.IdeaGroup`` columns. This module gives seven of those columns a job:

* **This week** holds the ideas the Sunday research found. A new batch moves
  the ideas still here to the back burner.
* **Write these** is the pick. Moving a card here queues a request for the
  worker on the owner's Mac, which writes the post and sends it to the Review
  board.
* **Maybe**, **Back burner**, and **Discarded** hold the rest. A card in any of
  them can move to **Write these** later.
* **Writing** holds each idea while the Mac writes its post. The card links to
  the post's place on the Review board.
* **Written** holds each idea whose post is ready to review, linked to that post.

The owner moves cards by dragging them, by picking a column in the card's
editor, or by saying so in the workspace chat.
"""

from __future__ import annotations

from django.db import transaction
from django.db.models import F

from apps.composer.models import Idea, IdeaGroup, Post

from . import chat
from .models import ReviewIdea, WorkspaceChatRequest
from .services import ReviewError

THIS_WEEK = "This week"
WRITE = "Write these"
MAYBE = "Maybe"
BACK_BURNER = "Back burner"
DISCARDED = "Discarded"
WRITING = "Writing"
WRITTEN = "Written"
COLUMNS = (THIS_WEEK, WRITE, WRITING, MAYBE, BACK_BURNER, DISCARDED, WRITTEN)
# Columns the owner or the chat can move an idea to. The post's progress sets "Writing" and "Written".
MOVE_TO = (THIS_WEEK, WRITE, MAYBE, BACK_BURNER, DISCARDED)

MAX_BATCH = 20


def ensure_columns(workspace) -> dict[str, IdeaGroup]:
    """The seven columns by name, created at the left of the board when missing."""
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


def column_of(idea) -> str:
    return idea.group.name if idea.group_id else ""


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


def digest(batch: str, rows: list[Idea]) -> str:
    """The chat message that lists a new batch, numbered, so the owner can pick by number."""
    lines = [f"{len(rows)} post ideas for the week of {batch} are on the Ideas board, in This week."]
    for n, idea in enumerate(rows, start=1):
        take = (idea.review_idea.research or {}).get("angle") or ""
        lines.append(f"{n}. {idea.title}" + (f"\nYour take: {' '.join(take.split())}" if take else ""))
    lines.append(
        'Tell me which to write, for example "write 1, 4, and 7", or drag those cards to Write these. '
        "The others stay on the board: move each to Maybe, Back burner, or Discarded, or leave it, "
        "and next Sunday's batch moves what's left to Back burner."
    )
    return "\n\n".join(lines)


def submit_batch(workspace, batch: str, topics: list[dict], *, announce=True) -> dict:
    """Put a research batch on the board. Returns ``{"ideas": [...], "created": n, "moved_back": n}``.

    A repeat submit of the same batch updates the cards that are still in
    **This week** and leaves alone any card the owner already moved.
    """
    batch = (batch or "").strip()
    if not batch:
        raise ReviewError("Name the batch, for example the Monday date 2026-12-07.")
    if not topics:
        raise ReviewError("Send at least one idea.")
    if len(topics) > MAX_BATCH:
        raise ReviewError(f"A batch holds at most {MAX_BATCH} ideas.")
    for n, topic in enumerate(topics, start=1):
        if not str(topic.get("headline") or "").strip():
            raise ReviewError(f"Idea {n} has no headline.")

    with transaction.atomic():
        columns = ensure_columns(workspace)
        this_week = columns[THIS_WEEK]
        stale = Idea.objects.filter(workspace=workspace, group=this_week).exclude(review_idea__batch=batch)
        moved_back = stale.update(group=columns[BACK_BURNER])
        created = 0
        rows = []
        for n, topic in enumerate(topics, start=1):
            source_id = f"ideas:{batch}:{n}"
            title = " ".join(str(topic["headline"]).split())[:255]
            row = ReviewIdea.objects.select_related("idea").filter(workspace=workspace, source_id=source_id).first()
            if row is None:
                idea = Idea.objects.create(
                    workspace=workspace,
                    group=this_week,
                    title=title,
                    description=card_text(topic),
                    tags=_tags(topic),
                    position=n,
                )
                ReviewIdea.objects.create(
                    workspace=workspace, idea=idea, source_id=source_id, batch=batch, number=n, research=topic
                )
                created += 1
            else:
                idea = row.idea
                if idea.group_id == this_week.id:
                    idea.title, idea.description, idea.tags, idea.position = title, card_text(topic), _tags(topic), n
                    idea.save(update_fields=["title", "description", "tags", "position", "updated_at"])
                    row.research = topic
                    row.save(update_fields=["research", "updated_at"])
            rows.append(Idea.objects.select_related("group", "review_idea").get(id=idea.id))
        if announce and created:
            chat.agent_message(workspace, digest(batch, rows), changed=True)
    return {"ideas": rows, "created": created, "moved_back": moved_back}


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
    """Call after the owner moves *idea* to a column. A move into **Write these** starts the writer."""
    if not can_write or not idea.group_id or str(idea.group_id) == str(previous_group_id or ""):
        return None
    if idea.group.name != WRITE:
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
        "created_at": idea.created_at.isoformat(),
    }


def listing(workspace, *, research=True) -> list[dict]:
    """Every idea in the seven columns, newest batch first. The researcher reads it to avoid repeats."""
    ideas = (
        Idea.objects.filter(workspace=workspace, group__name__in=COLUMNS)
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
