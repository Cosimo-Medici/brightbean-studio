"""Post ideas: the weekly research batch and the owner's pick.

The Ideas board on the Create page is a Kanban board of ``composer.Idea`` cards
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
"""

from __future__ import annotations

from django.db import transaction
from django.db.models import F

from apps.composer.models import Idea, IdeaGroup, Post

from . import chat
from .models import ReviewIdea, WorkspaceChatRequest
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
    lines = [f"{len(rows)} post ideas for the week of {batch} are on the Ideas board, at the top of Ideas."]
    for n, idea in enumerate(rows, start=1):
        take = (idea.review_idea.research or {}).get("angle") or ""
        lines.append(f"{n}. {idea.title}" + (f"\nYour take: {' '.join(take.split())}" if take else ""))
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
    for n, topic in enumerate(topics, start=1):
        if not str(topic.get("headline") or "").strip():
            raise ReviewError(f"Idea {n} has no headline.")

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
                    workspace=workspace, idea=idea, source_id=source_id, batch=batch, number=n, research=topic
                )
                created += 1
            else:
                idea = row.idea
                if idea.group_id == ideas_column.id:
                    idea.title, idea.description, idea.tags, idea.position = title, card_text(topic), _tags(topic), n
                    idea.save(update_fields=["title", "description", "tags", "position", "updated_at"])
                    row.research = topic
                    row.save(update_fields=["research", "updated_at"])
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
    """Every idea in the five columns, newest batch first. The researcher reads it to avoid repeats."""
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
