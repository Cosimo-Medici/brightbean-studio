"""Replies: funny replies to larger accounts' posts on X (EXE-332).

The worker on the owner's Mac reads recent posts through the hub, picks the few
that deserve a joke, and submits a reply to each with its context. On the
Replies tab of the Tweets area the owner reads the post and the context, edits
the reply, copies it, opens the post on X, and posts the reply himself.

This module never posts, likes, follows, or quotes. A reply has no link to a
hub post, the publish engine, or the Mac's tweet posting job, and
``claim_next`` hands the Mac rewrite jobs only.
"""

from __future__ import annotations

import datetime as dt
import re
import uuid
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import Reply
from .services import ReviewError
from .tweets import weighted_length

S = Reply.Status
CLAIM_SECONDS = 15 * 60
MAX_BATCH = 10
MAX_ALTERNATIVES = 2
# A reply the owner hasn't acted on leaves the open list after this many hours. Nothing is deleted.
OPEN_HOURS = 24
NEW_YORK = ZoneInfo("America/New_York")
HANDLE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
POST_ID = re.compile(r"^[0-9]{1,19}$")
EDITABLE = (S.REVIEW,)


def _clean(text) -> str:
    return "\n".join(line.rstrip() for line in str(text or "").replace("\r\n", "\n").strip().split("\n"))


def _check_text(text, max_chars: int | None = None) -> str:
    text = _clean(text)
    if not text:
        raise ReviewError("The reply is empty.")
    length = weighted_length(text)
    if max_chars is not None and length > max_chars:
        raise ReviewError(f"The reply is {length} characters, and X takes {max_chars}.")
    return text


def new_york_day(moment: dt.datetime) -> dt.date:
    return moment.astimezone(NEW_YORK).date()


def _context(value) -> dict:
    """about, why_funny, and facts as [{claim, url}]. Anything else is dropped."""
    value = value if isinstance(value, dict) else {}
    facts = []
    for fact in value.get("facts") or []:
        if isinstance(fact, dict) and str(fact.get("claim") or "").strip():
            facts.append({"claim": str(fact["claim"]).strip(), "url": str(fact.get("url") or "").strip()})
    return {
        "about": str(value.get("about") or "").strip(),
        "why_funny": str(value.get("why_funny") or "").strip(),
        "facts": facts,
    }


def _alternatives(value, max_chars: int) -> list[str]:
    out = []
    for item in value or []:
        text = _clean(item)
        if text and weighted_length(text) <= max_chars and text not in out:
            out.append(text)
    return out[:MAX_ALTERNATIVES]


def _when(value):
    from django.utils.dateparse import parse_datetime

    moment = parse_datetime(str(value or ""))
    if moment is not None and timezone.is_naive(moment):
        moment = timezone.make_aware(moment, dt.UTC)
    return moment


def submit(workspace, rows: list[dict], now: dt.datetime | None = None) -> dict:
    """Add replies for review. Returns ``{"replies": [...], "created": n, "refused": [...]}``.

    The hub refuses a second reply to one post, and a second reply to one account on the same New York day.
    A repeat submit of a source ID changes the reply only while the owner hasn't touched it.
    """
    if not rows:
        raise ReviewError("Send at least one reply.")
    if len(rows) > MAX_BATCH:
        raise ReviewError(f"One call adds at most {MAX_BATCH} replies.")
    now = now or timezone.now()
    out, refused, created = [], [], 0
    with transaction.atomic():
        for n, row in enumerate(rows, start=1):
            source_id = str(row.get("source_id") or "").strip()
            if not source_id:
                raise ReviewError(f"Reply {n} has no source ID.")
            handle = str(row.get("author_handle") or "").lstrip("@").strip()
            post_id = str(row.get("post_id") or "").strip()
            if not HANDLE.match(handle):
                raise ReviewError(f"Reply {n} has no valid author handle.")
            if not POST_ID.match(post_id):
                raise ReviewError(f"Reply {n} has no valid post ID.")
            max_chars = int(row.get("max_chars") or 280)
            text = _check_text(row.get("text"), max_chars)
            if not str(row.get("post_text") or "").strip():
                raise ReviewError(f"Reply {n} has no post text.")
            fields = {
                "author_handle": handle,
                "author_name": str(row.get("author_name") or "")[:255],
                "post_text": str(row.get("post_text")).strip(),
                "quoted_text": str(row.get("quoted_text") or "").strip(),
                "post_created_at": _when(row.get("post_created_at")),
                "metrics": row.get("metrics") if isinstance(row.get("metrics"), dict) else {},
                "alternatives": _alternatives(row.get("alternatives"), max_chars),
                "context": _context(row.get("context")),
                "max_chars": max_chars,
            }
            existing = Reply.objects.select_for_update().filter(workspace=workspace, source_id=source_id).first()
            if existing is not None:
                if (
                    existing.status == S.REVIEW
                    and existing.text == existing.written_text
                    and not existing.change_request
                ):
                    for key, value in {**fields, "text": text, "written_text": text}.items():
                        setattr(existing, key, value)
                    existing.save()
                out.append(existing)
                continue
            if Reply.objects.filter(workspace=workspace, post_id=post_id).exists():
                refused.append({"source_id": source_id, "reason": "This post already has a reply."})
                continue
            same_day = Reply.objects.filter(workspace=workspace, author_handle__iexact=handle).values_list(
                "created_at", flat=True
            )
            if any(new_york_day(when) == new_york_day(now) for when in same_day):
                refused.append({"source_id": source_id, "reason": "This account already has a reply today."})
                continue
            reply = Reply.objects.create(
                workspace=workspace,
                source_id=source_id,
                batch=str(row.get("batch") or "")[:64],
                number=int(row.get("number") or 0),
                post_id=post_id,
                text=text,
                written_text=text,
                **fields,
            )
            created += 1
            out.append(reply)
    return {"replies": out, "created": created, "refused": refused}


# ---------------------------------------------------------------------------
# The Mac's jobs: rewrites only
# ---------------------------------------------------------------------------


def claim_next(workspace) -> Reply | None:
    """The Mac's next rewrite. A reply never has any other kind of job."""
    now = timezone.now()
    free = Q(claim_token__isnull=True) | Q(claim_expires_at__lt=now)
    with transaction.atomic():
        reply = (
            Reply.objects.select_for_update(skip_locked=True)
            .filter(free, workspace=workspace, status=S.REVIEW)
            .exclude(change_request="")
            .order_by("updated_at", "id")
            .first()
        )
        if reply is None:
            return None
        reply.claim_token = uuid.uuid4()
        reply.claim_expires_at = now + dt.timedelta(seconds=CLAIM_SECONDS)
        reply.save(update_fields=["claim_token", "claim_expires_at", "updated_at"])
    return reply


def _claimed(workspace, reply_id, claim_token) -> Reply:
    reply = Reply.objects.select_for_update().filter(id=reply_id, workspace=workspace).first()
    if reply is None:
        raise ReviewError("Reply not found.", status=404)
    if reply.claim_token is None or str(reply.claim_token) != str(claim_token):
        raise ReviewError("This claim is no longer held.", status=409)
    return reply


@transaction.atomic
def rewritten(workspace, reply_id, claim_token, text: str, alternatives=None, context=None) -> Reply:
    reply = _claimed(workspace, reply_id, claim_token)
    reply.text = reply.written_text = _check_text(text, reply.max_chars)
    reply.alternatives = _alternatives(alternatives, reply.max_chars)
    if isinstance(context, dict) and context:
        reply.context = _context(context)
    reply.change_request, reply.change_note, reply.claim_token = "", "", None
    reply.save(
        update_fields=[
            "text",
            "written_text",
            "alternatives",
            "context",
            "change_request",
            "change_note",
            "claim_token",
            "updated_at",
        ]
    )
    return reply


@transaction.atomic
def rewrite_failed(workspace, reply_id, claim_token, reason: str) -> Reply:
    reply = _claimed(workspace, reply_id, claim_token)
    reply.change_note = f"The change wasn't made: {(reason or '').strip()}"
    reply.change_request, reply.claim_token = "", None
    reply.save(update_fields=["change_request", "change_note", "claim_token", "updated_at"])
    return reply


# ---------------------------------------------------------------------------
# The owner's actions on the Replies tab
# ---------------------------------------------------------------------------


def _locked(reply: Reply) -> Reply:
    return Reply.objects.select_for_update().get(id=reply.id)


def _editable(reply: Reply) -> None:
    if reply.status not in EDITABLE:
        raise ReviewError(f"This reply is {reply.get_status_display().lower()}, so it can't change.", status=409)
    if reply.change_request:
        raise ReviewError(
            "The agent is rewriting this reply. It can change again when the rewrite arrives.", status=409
        )


@transaction.atomic
def save_text(reply: Reply, text: str) -> Reply:
    """Save the owner's edit. An edit never marks the reply posted."""
    reply = _locked(reply)
    _editable(reply)
    reply.text = _check_text(text)
    reply.save(update_fields=["text", "updated_at"])
    return reply


@transaction.atomic
def swap(reply: Reply, index: int) -> Reply:
    """Put another take in the box. The take it replaces takes its place in the list."""
    reply = _locked(reply)
    _editable(reply)
    options = list(reply.alternatives or [])
    if not 0 <= index < len(options):
        raise ReviewError("That take isn't there.", status=404)
    options[index], reply.text = reply.text, options[index]
    reply.alternatives = options
    reply.written_text = reply.text
    reply.save(update_fields=["text", "written_text", "alternatives", "updated_at"])
    return reply


@transaction.atomic
def mark_posted(reply: Reply, user, text: str | None = None) -> Reply:
    """The owner posted it. Saves the text as it reads in the box, so what he posted is on record."""
    reply = _locked(reply)
    if reply.status != S.REVIEW:
        raise ReviewError(f"This reply is {reply.get_status_display().lower()}.", status=409)
    if text is not None and _clean(text):
        reply.text = _check_text(text)
    reply.status, reply.decided_by, reply.posted_at = S.POSTED, user, timezone.now()
    reply.change_request, reply.claim_token = "", None
    reply.save(
        update_fields=["text", "status", "decided_by", "posted_at", "change_request", "claim_token", "updated_at"]
    )
    return reply


@transaction.atomic
def skip(reply: Reply, user) -> Reply:
    reply = _locked(reply)
    if reply.status != S.REVIEW:
        raise ReviewError(f"This reply is {reply.get_status_display().lower()}.", status=409)
    reply.status, reply.decided_by, reply.skipped_at = S.SKIPPED, user, timezone.now()
    reply.change_request, reply.claim_token = "", None
    reply.save(update_fields=["status", "decided_by", "skipped_at", "change_request", "claim_token", "updated_at"])
    return reply


@transaction.atomic
def restore(reply: Reply) -> Reply:
    reply = _locked(reply)
    if reply.status != S.SKIPPED:
        raise ReviewError("Only a skipped reply can come back.", status=409)
    reply.status, reply.skipped_at = S.REVIEW, None
    reply.save(update_fields=["status", "skipped_at", "updated_at"])
    return reply


@transaction.atomic
def request_change(reply: Reply, body: str, text: str | None = None) -> Reply:
    """Ask the agent on the Mac to rewrite the reply, starting from the owner's own edits."""
    reply = _locked(reply)
    _editable(reply)
    body = (body or "").strip()
    if not body:
        raise ReviewError("Say what to change.")
    if text is not None and _clean(text):
        reply.text = _check_text(text)
    reply.change_request, reply.change_note, reply.claim_token = body, "", None
    reply.save(update_fields=["text", "change_request", "change_note", "claim_token", "updated_at"])
    return reply


# ---------------------------------------------------------------------------
# Listings and payloads
# ---------------------------------------------------------------------------


def open_cutoff(now: dt.datetime | None = None) -> dt.datetime:
    return (now or timezone.now()) - dt.timedelta(hours=OPEN_HOURS)


def open_replies(workspace, now: dt.datetime | None = None) -> list[Reply]:
    """Replies the owner can still act on: to review, and written in the last 24 hours."""
    rows = Reply.objects.filter(workspace=workspace, status=S.REVIEW, created_at__gte=open_cutoff(now))
    return list(rows.order_by("-created_at", "number"))


def earlier_replies(workspace, now: dt.datetime | None = None, limit: int = 30) -> list[Reply]:
    """Replies nobody acted on within 24 hours. They stay stored and listed here."""
    rows = Reply.objects.filter(workspace=workspace, status=S.REVIEW, created_at__lt=open_cutoff(now))
    return list(rows.order_by("-created_at")[:limit])


def listing(workspace, days: int = 14) -> list[Reply]:
    since = timezone.now() - dt.timedelta(days=days)
    return list(Reply.objects.filter(workspace=workspace, created_at__gte=since).order_by("-created_at", "number"))


def payload(reply: Reply) -> dict:
    return {
        "id": str(reply.id),
        "source_id": reply.source_id,
        "batch": reply.batch,
        "post_id": reply.post_id,
        "post_url": reply.post_url,
        "author_handle": reply.author_handle,
        "post_text": reply.post_text,
        "quoted_text": reply.quoted_text,
        "text": reply.text,
        "written_text": reply.written_text,
        "edited_by_owner": reply.text != reply.written_text,
        "alternatives": reply.alternatives,
        "context": reply.context,
        "status": reply.status,
        "change_request": reply.change_request,
        "posted_at": reply.posted_at.isoformat() if reply.posted_at else None,
        "skipped_at": reply.skipped_at.isoformat() if reply.skipped_at else None,
        "created_at": reply.created_at.isoformat(),
    }


def job_body(reply: Reply) -> dict:
    """The rewrite job the Mac receives."""
    return {
        "claim_token": str(reply.claim_token),
        "reply": {
            **payload(reply),
            "metrics": reply.metrics,
            "author_name": reply.author_name,
            "max_chars": reply.max_chars,
        },
    }
