"""The Show board: every guest interview and solo video for the show, from idea to published.

The Mac submits cards through the API, each with a stable key, so a repeat
submit makes no second card. The owner drags a card from one stage to the next.
These moves queue work for the Mac:

* **Reach out** queues ``outreach`` for a guest card (write the outreach email
  draft) or ``script`` for a solo card (write the script).
* **In conversation** queues ``followup`` for a guest card (write the follow-up
  email).
* **Booked** queues ``prepare`` for a guest card (write the interview questions
  and the confirmation email).
* **Recorded** queues ``produce``.
* **Published** queues ``share`` for a guest card (write the share email).

A solo card queues nothing at In conversation, Booked, or Published.

A guest card can't move to **Booked**, and no card can move to **Recorded**,
until the owner has picked a title from the card's title options (``title_plan``).
The Mac finds topic evidence and drafts the options. Only the owner picks.

A card has one open job of a kind at a time: a second move queues nothing while
a job of that kind is queued or claimed. A move to **Discarded** or back to
**Ideas** cancels the card's queued jobs. The Mac claims a job, does the work, updates the card (the
draft, the links, a note), and reports the job done.
"""

from __future__ import annotations

import datetime as dt
import uuid

from django.db import IntegrityError, transaction
from django.db.models import Max, Min, Q
from django.utils import timezone

from .ideas import age_label
from .models import ShowCard, ShowJob
from .services import ReviewError

STAGE = ShowCard.Stage
JOB = ShowJob.Status

MAX_CARDS_PER_SUBMIT = 200
CLAIM_SECONDS = 30 * 60
MAX_CLAIM_SECONDS = 6 * 60 * 60

# What an open job reads as on its card.
JOB_LINES = {
    (ShowJob.Kind.OUTREACH, JOB.QUEUED): "Outreach draft queued",
    (ShowJob.Kind.OUTREACH, JOB.CLAIMED): "Writing the outreach draft",
    (ShowJob.Kind.SCRIPT, JOB.QUEUED): "Script queued",
    (ShowJob.Kind.SCRIPT, JOB.CLAIMED): "Writing the script",
    (ShowJob.Kind.PRODUCE, JOB.QUEUED): "Production queued",
    (ShowJob.Kind.PRODUCE, JOB.CLAIMED): "Production is running",
    (ShowJob.Kind.FOLLOWUP, JOB.QUEUED): "Follow-up email queued",
    (ShowJob.Kind.FOLLOWUP, JOB.CLAIMED): "Writing the follow-up email",
    (ShowJob.Kind.PREPARE, JOB.QUEUED): "Interview preparation queued",
    (ShowJob.Kind.PREPARE, JOB.CLAIMED): "Writing the questions and the confirmation email",
    (ShowJob.Kind.SHARE, JOB.QUEUED): "Share email queued",
    (ShowJob.Kind.SHARE, JOB.CLAIMED): "Writing the share email",
}


# ---------------------------------------------------------------------------
# Stages
# ---------------------------------------------------------------------------


def stages() -> list[dict]:
    """The board's columns, in order."""
    return [{"key": key, "label": label} for key, label in STAGE.choices]


def stage_of(value) -> str:
    """The stage a key ("reach_out") or a label ("Reach out") names."""
    text = str(value or "").strip().lower()
    for key, label in STAGE.choices:
        if text in (key, label.lower()):
            return key
    raise ReviewError(f"Unknown stage: {value}. The stages are {', '.join(label for _, label in STAGE.choices)}.")


def job_kind_for(card: ShowCard, stage: str) -> str | None:
    """The job a move to *stage* queues for this card, when it queues one."""
    if stage == STAGE.REACH_OUT:
        return ShowJob.Kind.OUTREACH if card.kind == ShowCard.Kind.GUEST else ShowJob.Kind.SCRIPT
    if stage == STAGE.RECORDED:
        return ShowJob.Kind.PRODUCE
    if card.kind == ShowCard.Kind.GUEST:
        return {
            STAGE.IN_CONVERSATION: ShowJob.Kind.FOLLOWUP,
            STAGE.BOOKED: ShowJob.Kind.PREPARE,
            STAGE.PUBLISHED: ShowJob.Kind.SHARE,
        }.get(stage)
    return None


def title_options(card: ShowCard) -> list[str]:
    """The titles the Mac drafted for the card."""
    plan = card.title_plan if isinstance(card.title_plan, dict) else {}
    rows = plan.get("titles") if isinstance(plan.get("titles"), list) else []
    return [str(r.get("title")).strip() for r in rows if isinstance(r, dict) and str(r.get("title") or "").strip()]


def needs_title(card: ShowCard, stage: str) -> bool:
    """A guest card moving to Booked, or any card moving to Recorded, needs a picked title first."""
    if stage == STAGE.RECORDED:
        return True
    return stage == STAGE.BOOKED and card.kind == ShowCard.Kind.GUEST


def title_refusal(card: ShowCard, stage: str) -> str:
    """Why the card can't move yet, in plain words. Empty when it can."""
    if not needs_title(card, stage) or card.picked_title:
        return ""
    where = STAGE(stage).label
    if title_options(card):
        return f"Pick a title for {card.title} before you move it to {where}. Open the card and choose one of the title options."
    return (
        f"{card.title} has no title options yet, so it can't move to {where}. "
        "The Mac finds topic evidence and drafts five titles. Run the title step for this card, then pick one."
    )


def pick_title(card: ShowCard, title: str) -> ShowCard:
    """Record the owner's pick. It must be one of the drafted options. An empty title clears the pick."""
    title = str(title or "").strip()
    if title and title not in title_options(card):
        raise ReviewError("That title isn't one of the options on this card.")
    card.picked_title = title
    card.save(update_fields=["picked_title", "updated_at"])
    return card


# ---------------------------------------------------------------------------
# Cleaning what the Mac sends
# ---------------------------------------------------------------------------


def _is_web_url(value) -> bool:
    return isinstance(value, str) and value.strip().lower().startswith(("https://", "http://"))


def clean_links(value) -> list[dict]:
    """A list of ``{label, url}``. Every address is a web address."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ReviewError("links is a list of {label, url}.")
    links = []
    for n, row in enumerate(value, start=1):
        if not isinstance(row, dict) or not _is_web_url(row.get("url")):
            raise ReviewError(f"Link {n} needs a url that starts with https:// or http://.")
        url = row["url"].strip()
        links.append({"label": str(row.get("label") or "").strip() or url, "url": url})
    return links


def clean_details(value):
    """The research on a card: a structured record, or plain text."""
    if value is None:
        return {}
    if isinstance(value, (dict, str)):
        return value
    raise ReviewError("details is a record of fields, or text.")


def _clean_card(row, n: int) -> dict:
    if not isinstance(row, dict):
        raise ReviewError(f"Card {n} isn't a record.")
    key = str(row.get("key") or "").strip()
    title = str(row.get("title") or "").strip()
    kind = str(row.get("kind") or "").strip().lower()
    if not key or len(key) > 200:
        raise ReviewError(f"Card {n} needs a key of 200 characters or fewer.")
    if kind not in ShowCard.Kind.values:
        raise ReviewError(f"Card {n} needs a kind: guest or solo.")
    if not title or len(title) > 300:
        raise ReviewError(f"Card {n} needs a title of 300 characters or fewer.")
    return {
        "key": key,
        "kind": kind,
        "title": title,
        "summary": str(row.get("summary") or "").strip(),
        "details": clean_details(row.get("details")),
        "links": clean_links(row.get("links")),
    }


# ---------------------------------------------------------------------------
# Cards
# ---------------------------------------------------------------------------


def submit(workspace, rows) -> dict:
    """Put new cards at the bottom of **Ideas**, in the order sent. A card whose key is on the board stays as it is."""
    if not isinstance(rows, list) or not rows:
        raise ReviewError("Send at least one card.")
    if len(rows) > MAX_CARDS_PER_SUBMIT:
        raise ReviewError(f"Send {MAX_CARDS_PER_SUBMIT} cards or fewer in one call.")
    cleaned = [_clean_card(row, n) for n, row in enumerate(rows, start=1)]
    created, existing, cards = 0, 0, []
    with transaction.atomic():
        bottom = ShowCard.objects.filter(workspace=workspace, stage=STAGE.IDEAS).aggregate(m=Max("position"))["m"]
        position = 0 if bottom is None else bottom + 1
        for fields in cleaned:
            card, made = ShowCard.objects.get_or_create(
                workspace=workspace, key=fields["key"], defaults={**fields, "stage": STAGE.IDEAS, "position": position}
            )
            if made:
                created += 1
                position += 1
            else:
                existing += 1
            cards.append(card)
    return {"created": created, "existing": existing, "cards": cards}


def get(workspace, card_id) -> ShowCard:
    card = ShowCard.objects.filter(workspace=workspace, id=card_id).first()
    if card is None:
        raise ReviewError("That card isn't on the Show board.", status=404)
    return card


def listing(workspace) -> list[ShowCard]:
    """Every card, column by column in the board's order, each with its jobs."""
    order = {key: n for n, key in enumerate(STAGE.values)}
    cards = list(ShowCard.objects.filter(workspace=workspace).prefetch_related("jobs"))
    return sorted(cards, key=lambda c: (order.get(c.stage, len(order)), c.position, c.created_at))


def open_job(card: ShowCard, kind: str) -> ShowJob | None:
    return ShowJob.objects.filter(card=card, kind=kind, status__in=ShowJob.OPEN_STATUSES).first()


def queue_job(card: ShowCard, kind: str, user=None) -> ShowJob | None:
    """Queue one job of *kind* for the card. Returns ``None`` while one is queued or claimed."""
    if open_job(card, kind) is not None:
        return None
    try:
        with transaction.atomic():
            return ShowJob.objects.create(workspace=card.workspace, card=card, kind=kind, created_by=user)
    except IntegrityError:
        # Two moves at the same moment: the other one queued the job.
        return None


def cancel_queued(card: ShowCard) -> int:
    """Cancel the card's queued jobs. A job the Mac has claimed runs to its end."""
    return ShowJob.objects.filter(card=card, status=JOB.QUEUED).update(
        status=JOB.CANCELLED, completed_at=timezone.now(), updated_at=timezone.now()
    )


def move(card: ShowCard, stage, user=None) -> ShowCard:
    """Move a card to the top of a stage's column, and queue or cancel the jobs that move calls for."""
    stage = stage_of(stage)
    with transaction.atomic():
        card = ShowCard.objects.select_for_update().get(id=card.id)
        if card.stage != stage:
            refusal = title_refusal(card, stage)
            if refusal:
                raise ReviewError(refusal, status=409)
            top = (
                ShowCard.objects.filter(workspace=card.workspace, stage=stage)
                .exclude(id=card.id)
                .aggregate(m=Min("position"))["m"]
            )
            card.stage = stage
            card.position = 0 if top is None else top - 1
            card.save(update_fields=["stage", "position", "updated_at"])
            kind = job_kind_for(card, stage)
            if kind:
                queue_job(card, kind, user)
            if stage in (STAGE.DISCARDED, STAGE.IDEAS):
                cancel_queued(card)
    return card


def update(card: ShowCard, changes: dict, user=None) -> ShowCard:
    """Change the fields the Mac sent. A ``stage`` is a move, with the same job rules as a drag."""
    fields = []
    if changes.get("summary") is not None:
        card.summary = str(changes["summary"]).strip()
        fields.append("summary")
    if changes.get("details") is not None:
        card.details = clean_details(changes["details"])
        fields.append("details")
    if changes.get("links") is not None:
        card.links = clean_links(changes["links"])
        fields.append("links")
    if changes.get("draft") is not None:
        card.draft = str(changes["draft"])
        fields.append("draft")
    if changes.get("note") is not None:
        card.note = str(changes["note"]).strip()
        fields.append("note")
    if changes.get("title_plan") is not None:
        if not isinstance(changes["title_plan"], dict):
            raise ReviewError("title_plan is a record of evidence and title options.")
        card.title_plan = changes["title_plan"]
        fields.append("title_plan")
        # New options replace the old. A pick the new options no longer hold is cleared.
        if card.picked_title and card.picked_title not in title_options(card):
            card.picked_title = ""
            fields.append("picked_title")
    stage = stage_of(changes["stage"]) if changes.get("stage") is not None else None
    if fields:
        card.save(update_fields=[*fields, "updated_at"])
    if stage:
        card = move(card, stage, user)
    return card


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------


def claim_next(workspace, claim_seconds=None) -> ShowJob | None:
    """Claim the oldest queued job, or one whose claim ran out."""
    seconds = max(60, min(int(claim_seconds or CLAIM_SECONDS), MAX_CLAIM_SECONDS))
    now = timezone.now()
    with transaction.atomic():
        job = (
            ShowJob.objects.select_for_update(skip_locked=True, of=("self",))
            .filter(workspace=workspace)
            .filter(Q(status=JOB.QUEUED) | Q(status=JOB.CLAIMED, claim_expires_at__lt=now))
            .order_by("created_at", "id")
            .first()
        )
        if job is None:
            return None
        job.status = JOB.CLAIMED
        job.claim_token = uuid.uuid4()
        job.claimed_at = now
        job.claim_expires_at = now + dt.timedelta(seconds=seconds)
        job.claim_count += 1
        job.save(update_fields=["status", "claim_token", "claimed_at", "claim_expires_at", "claim_count", "updated_at"])
    return ShowJob.objects.select_related("card").get(id=job.id)


def finish(workspace, job_id, *, ok: bool, note: str = "", claim_token=None) -> ShowJob:
    """End a claimed job. The note goes on the card: a status line, or why the job failed."""
    with transaction.atomic():
        job = (
            ShowJob.objects.select_for_update(of=("self",))
            .select_related("card")
            .filter(workspace=workspace, id=job_id)
            .first()
        )
        if job is None:
            raise ReviewError("That job isn't on the hub.", status=404)
        if job.status != JOB.CLAIMED or (claim_token is not None and str(job.claim_token) != str(claim_token)):
            raise ReviewError("This claim is no longer held.", status=409)
        note = str(note or "").strip()
        job.status = JOB.DONE if ok else JOB.FAILED
        job.note = note
        job.completed_at = timezone.now()
        job.save(update_fields=["status", "note", "completed_at", "updated_at"])
        if note or not ok:
            label = ShowJob.Kind(job.kind).label
            job.card.note = note or f"{label} failed. The Mac gave no reason."
            job.card.save(update_fields=["note", "updated_at"])
    return job


# ---------------------------------------------------------------------------
# What the API answers
# ---------------------------------------------------------------------------


def _iso(value):
    return value.isoformat() if value else None


def job_payload(job: ShowJob) -> dict:
    return {
        "id": str(job.id),
        "kind": job.kind,
        "status": job.status,
        "note": job.note,
        "created_at": _iso(job.created_at),
        "claimed_at": _iso(job.claimed_at),
        "completed_at": _iso(job.completed_at),
    }


def payload(card: ShowCard) -> dict:
    return {
        "id": str(card.id),
        "key": card.key,
        "kind": card.kind,
        "title": card.title,
        "summary": card.summary,
        "details": card.details,
        "stage": card.stage,
        "stage_label": STAGE(card.stage).label,
        "position": card.position,
        "links": card.links,
        "draft": card.draft,
        "note": card.note,
        "title_plan": card.title_plan,
        "picked_title": card.picked_title,
        "jobs": [job_payload(j) for j in card.jobs.all()],
        "created_at": _iso(card.created_at),
        "updated_at": _iso(card.updated_at),
    }


def claim_payload(job: ShowJob) -> dict:
    return {"id": str(job.id), "kind": job.kind, "claim_token": str(job.claim_token), "card": payload(job.card)}


# ---------------------------------------------------------------------------
# What the page shows
# ---------------------------------------------------------------------------


def _text(value) -> str:
    return str(value).strip() if isinstance(value, (str, int, float)) else ""


def _item(text="", url="") -> dict:
    """One line of a section: its text, and a web address when it has a safe one."""
    return {"text": _text(text), "url": url.strip() if _is_web_url(url) else ""}


def _joined(*parts, sep=", ") -> str:
    return sep.join(p for p in (_text(part) for part in parts) if p)


def _rows(value) -> list[dict]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _section(label, text="", items=None, plain_links=False) -> dict | None:
    items = [i for i in (items or []) if i["text"] or i["url"]]
    if not _text(text) and not items:
        return None
    return {"label": label, "text": _text(text), "items": items, "plain_links": plain_links}


def _guest_sections(d: dict) -> list[dict]:
    audience = [
        _item(
            _joined(_joined(row.get("what"), row.get("figure"), sep=": "), _as_of(row.get("as_of")), sep=" "),
            row.get("url", ""),
        )
        for row in _rows(d.get("audience"))
    ]
    interviews = [
        _item(_joined(row.get("show"), row.get("date")), row.get("url", ""))
        for row in _rows(d.get("recent_interviews"))
    ]
    works = [_item(_joined(row.get("title"), row.get("year")), row.get("url", "")) for row in _rows(d.get("works"))]
    claim = d.get("disagreement") if isinstance(d.get("disagreement"), dict) else {}
    contact = d.get("contact") if isinstance(d.get("contact"), dict) else {}
    sources = (
        [_item(url, url) for url in (d.get("sources") or []) if isinstance(url, str)]
        if isinstance(d.get("sources"), list)
        else []
    )
    sections = [
        _section("Role", d.get("role")),
        _section("Why they draw viewers", d.get("title_draw")),
        _section("Audience", items=audience),
        _section("Recent interviews", items=interviews),
        _section("Work", items=works),
        _section("The conversation", d.get("conversation")),
        _section(
            "The claim to challenge",
            claim.get("claim"),
            [_item("Where they said it", claim.get("url", ""))] if _is_web_url(claim.get("url")) else None,
        ),
        _section("What they're promoting", d.get("promoting") or "Nothing found."),
        _section(
            "Contact route",
            _joined(contact.get("route"), contact.get("detail"), sep=": "),
            [_item("Where this contact is published", contact.get("url", ""))]
            if _is_web_url(contact.get("url"))
            else None,
        ),
        _section("Chance of a yes", _joined(_text(d.get("landable")).capitalize(), d.get("landable_reason"), sep=". ")),
        _section("Sources", items=sources, plain_links=True),
    ]
    return [s for s in sections if s]


def _as_of(value) -> str:
    return f"(as of {_text(value)})" if _text(value) else ""


def _generic_sections(d: dict) -> list[dict]:
    """A record with fields this page has no layout for: each field is a section."""
    sections = []
    for key, value in d.items():
        label = str(key).replace("_", " ").strip().capitalize()
        if isinstance(value, list):
            items = [
                _item(v, v) if _is_web_url(v) else _item(v if not isinstance(v, dict) else _joined(*v.values()))
                for v in value
            ]
            sections.append(_section(label, items=items, plain_links=True))
        elif isinstance(value, dict):
            sections.append(_section(label, _joined(*value.values())))
        else:
            sections.append(_section(label, value))
    return [s for s in sections if s]


GUEST_FIELDS = ("role", "title_draw", "audience", "conversation", "disagreement", "contact", "sources")


def detail_sections(card: ShowCard) -> list[dict]:
    """The research on an open card, as labelled sections."""
    d = card.details
    if isinstance(d, str):
        return [s for s in [_section("Details", d)] if s]
    if not isinstance(d, dict):
        return []
    if card.kind == ShowCard.Kind.GUEST and any(k in d for k in GUEST_FIELDS):
        return _guest_sections(d)
    return _generic_sections(d)


def job_line(card: ShowCard) -> str:
    """What the Mac is doing for the card, such as "Outreach draft queued"."""
    for job in card.jobs.all():
        line = JOB_LINES.get((job.kind, job.status))
        if line:
            return line
    return ""


def _count(n) -> str:
    return f"{n:,}" if isinstance(n, int) else ""


def title_view(card: ShowCard) -> dict:
    """The evidence and the title options as the card shows them."""
    plan = card.title_plan if isinstance(card.title_plan, dict) else {}
    evidence = plan.get("evidence") if isinstance(plan.get("evidence"), dict) else {}
    videos = []
    for row in _rows(evidence.get("videos")):
        subs = row.get("subscribers")
        videos.append(
            {
                "title": _text(row.get("title")),
                "channel": _text(row.get("channel")),
                "url": row.get("link") if _is_web_url(row.get("link")) else "",
                "views": _count(row.get("views")),
                "ratio": _text(row.get("ratio")),
                "median": _count(row.get("channel_median_views")),
                "published": _text(row.get("published")),
                "subscribers": f"{_count(subs)} subscribers" if isinstance(subs, int) else "subscribers not shown",
                "small_channel": bool(row.get("small_channel")),
            }
        )
    titles = []
    for row in _rows(plan.get("titles")):
        text = _text(row.get("title"))
        if text:
            titles.append(
                {"title": text, "format_used": _text(row.get("format_used")), "picked": text == card.picked_title}
            )
    thumbs = [_text(r.get("text")) for r in _rows(plan.get("thumbnail_texts")) if _text(r.get("text"))]
    checked = bool(evidence)
    return {
        "checked": checked,
        "no_evidence": checked and not videos,
        "videos": videos,
        "titles": titles,
        "thumbnail_texts": thumbs,
        "picked": card.picked_title,
        "needs_pick": bool(titles) and not card.picked_title,
    }


def card_view(card: ShowCard) -> dict:
    return {
        "title_view": title_view(card),
        "card": card,
        "kind_label": ShowCard.Kind(card.kind).label,
        "age_label": age_label(card.created_at),
        "job_line": job_line(card),
        "draft_label": "Latest email draft and notes" if card.kind == ShowCard.Kind.GUEST else "Script",
        "links": [link for link in (card.links or []) if isinstance(link, dict) and _is_web_url(link.get("url"))],
        "sections": detail_sections(card),
    }


def columns(workspace) -> list[dict]:
    """The board: every stage in order, each with its cards from the top."""
    cards = listing(workspace)
    return [
        {"key": key, "label": label, "cards": [card_view(c) for c in cards if c.stage == key]}
        for key, label in STAGE.choices
    ]
