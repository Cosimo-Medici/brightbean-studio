"""The marketing and sales control center (EXE-298, phase 1: read only).

The Mac posts one snapshot every five minutes to ``POST /api/v1/review/control/snapshot``. The hub keeps the last 20
for each workspace and shows the newest on the Control center page. The page reads the Content section live from the
hub's own tables, so only the other sections depend on the snapshot.

The snapshot is JSON with ``schemaVersion`` 1. Every figure in it is ``{value, reason}``: a figure that is not known
has ``value: null`` and a plain reason, and the page shows "Not known yet", never zero. Nothing on the page sends,
schedules, or changes anything.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import uuid

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.composer.models import Idea, PlatformPost

from . import ideas
from .models import ControlSnapshot, Essay, Tweet
from .posting_days import POSTING_ZONE
from .services import ReviewError

SCHEMA_VERSION = 1
MAX_BYTES = 1024 * 1024
STALE_AFTER = dt.timedelta(minutes=20)
NOT_KNOWN = "Not known yet"
SECTION_NAMES = {
    "needsAttention": "Needs attention",
    "goals": "Goals",
    "funnel": "Sales funnel",
    "prospects": "Prospects",
    "tests": "Tests",
}
REQUIRED_SECTIONS = ("needsAttention", "goals", "funnel", "prospects", "tests", "freshness")


# ---------------------------------------------------------------------------
# Receiving a snapshot
# ---------------------------------------------------------------------------


def store(workspace, payload, *, size: int, now: dt.datetime | None = None) -> ControlSnapshot:
    """Validate and store one snapshot, then delete all but the newest 20 for the workspace."""
    if size > MAX_BYTES:
        raise ReviewError("The snapshot is over 1 MB.", 413)
    if not isinstance(payload, dict):
        raise ReviewError("The snapshot must be a JSON object.")
    if payload.get("schemaVersion") != SCHEMA_VERSION:
        raise ReviewError(
            f"This hub reads schemaVersion {SCHEMA_VERSION}. The snapshot says {payload.get('schemaVersion')!r}."
        )
    as_of = parse_datetime(str(payload.get("asOf", "")))
    if as_of is None or as_of.tzinfo is None:
        raise ReviewError("asOf must be a date and time with a time zone.")
    missing = [k for k in REQUIRED_SECTIONS if not isinstance(payload.get(k), dict)]
    if missing:
        raise ReviewError(f"The snapshot has no {', '.join(missing)} section.")
    received = now or timezone.now()
    with transaction.atomic():
        snap = ControlSnapshot.objects.create(
            workspace=workspace, payload=payload, as_of=as_of, received_at=received, state_token=uuid.uuid4().hex
        )
        stale_ids = list(
            ControlSnapshot.objects.filter(workspace=workspace)
            .order_by("-received_at", "-id")
            .values_list("id", flat=True)[ControlSnapshot.KEEP :]
        )
        if stale_ids:
            ControlSnapshot.objects.filter(id__in=stale_ids).delete()
    return snap


def latest(workspace) -> ControlSnapshot | None:
    return ControlSnapshot.objects.filter(workspace=workspace).order_by("-received_at", "-id").first()


# ---------------------------------------------------------------------------
# Content: read live from the hub's own tables
# ---------------------------------------------------------------------------


def content(workspace, now: dt.datetime | None = None) -> dict:
    """Ideas waiting, and for each format the pieces scheduled and the pieces published in the last 30 days."""
    now = now or timezone.now()
    since = now - dt.timedelta(days=30)
    other_columns = [ideas.WRITE, ideas.WRITING, ideas.DISCARDED, ideas.WRITTEN]
    waiting = (
        Idea.objects.filter(workspace=workspace)
        .filter(Q(group__isnull=True) | ~Q(group__name__in=other_columns))
        .count()
    )
    linkedin = PlatformPost.objects.filter(post__workspace=workspace, social_account__platform__startswith="linkedin")
    rows = [
        {
            "label": "Essays",
            "scheduled": Essay.objects.filter(workspace=workspace, status=Essay.Status.SCHEDULED).count(),
            "published": Essay.objects.filter(
                workspace=workspace, status=Essay.Status.PUBLISHED, published_at__gte=since
            ).count(),
        },
        {
            "label": "LinkedIn posts",
            "scheduled": linkedin.filter(status="scheduled").values("post_id").distinct().count(),
            "published": linkedin.filter(status="published", published_at__gte=since)
            .values("post_id")
            .distinct()
            .count(),
        },
        {
            "label": "Tweets",
            "scheduled": Tweet.objects.filter(workspace=workspace, status=Tweet.Status.SCHEDULED).count(),
            "published": Tweet.objects.filter(
                workspace=workspace, status=Tweet.Status.POSTED, posted_at__gte=since
            ).count(),
        },
    ]
    return {"ideas_waiting": waiting, "rows": rows}


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------


def age_words(age: dt.timedelta) -> str:
    minutes = int(age.total_seconds() // 60)
    if minutes < 1:
        return "less than a minute ago"
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''} ago"
    hours = minutes // 60
    if hours < 48:
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    return f"{hours // 24} days ago"


def _day(text, today: dt.date) -> str:
    """'2026-12-08' as 'Dec 8', with the year when it is not this year. Anything else returns as it came."""
    try:
        d = dt.date.fromisoformat(str(text)[:10])
    except ValueError:
        return str(text or "")
    return f"{d:%b} {d.day}" + (f", {d.year}" if d.year != today.year else "")


def _cell(c) -> dict:
    """A figure as the page shows it: its text, and its reason when it is not known."""
    if isinstance(c, dict) and isinstance(c.get("value"), int | float) and not isinstance(c.get("value"), bool):
        v = c["value"]
        return {"text": f"{v:,.0f}" if float(v).is_integer() else f"{v:,.1f}", "known": True, "reason": ""}
    reason = c.get("reason") if isinstance(c, dict) else None
    return {"text": NOT_KNOWN, "known": False, "reason": str(reason or "No reason was sent.")}


FUNNEL_COLUMNS = (
    ("emailsSent", "Emails sent"),
    ("replies", "Replies from a person"),
    ("meetingsBooked", "Meetings booked"),
    ("callsHeld", "Calls held"),
    ("firms", "Distinct firms"),
)


def _funnel(payload) -> dict:
    f = payload.get("funnel") or {}
    periods = f.get("periods") or {}

    def line(label, block, note=""):
        return {
            "label": label,
            "note": note or "",
            "cells": [
                {
                    "this": _cell((block.get("thisMonth") or {}).get(k)),
                    "last": _cell((block.get("lastMonth") or {}).get(k)),
                }
                for k, _ in FUNNEL_COLUMNS
            ],
        }

    return {
        "this_label": (periods.get("thisMonth") or {}).get("label", "This month"),
        "last_label": (periods.get("lastMonth") or {}).get("label", "Last month"),
        "columns": [
            {"key": k, "label": label, "help": (f.get("definitions") or {}).get(k, "")} for k, label in FUNNEL_COLUMNS
        ],
        "rows": [line(r.get("label", ""), r, r.get("note")) for r in f.get("rows") or []],
        "total": line(
            "All buyer types",
            {
                "thisMonth": (f.get("totals") or {}).get("thisMonth"),
                "lastMonth": (f.get("totals") or {}).get("lastMonth"),
            },
        ),
    }


def _goals(payload) -> dict:
    g = payload.get("goals") or {}
    items = g.get("items") or []
    behind = [i for i in items if i.get("state") == "behind"]
    rest = [i for i in items if i.get("state") != "behind"]
    return {"count": len(items), "behind": behind, "rest": rest}


def _prospects(payload, today: dt.date) -> dict:
    p = payload.get("prospects") or {}
    rows = []
    for r in p.get("rows") or []:
        rows.append(
            {
                "firm": r.get("firm", ""),
                "buyer_type": r.get("buyerType") or "Other and unclassified",
                "stage": r.get("stage") or "No stage recorded",
                "last_contact": _day(r["lastContact"], today) if r.get("lastContact") else "None recorded",
                "next_step": r.get("nextStep") or "None recorded",
                "due": _day(r["dueDate"], today) if r.get("dueDate") else "",
                "calls_month": r.get("callsThisMonth"),
                "calls_total": r.get("callsTotal"),
                "stall": r.get("stall"),
            }
        )
    return {"rows": rows, "count": p.get("count")}


def _tests(payload, today: dt.date) -> dict:
    t = payload.get("tests") or {}
    decisions = []
    for d in t.get("decisions") or []:
        decisions.append(
            {
                "what": d.get("what", ""),
                "why": d.get("why") or "",
                "goal": d.get("goal") or "",
                "evaluate_on": _day(d["evaluateOn"], today) if d.get("evaluateOn") else "",
                "due": bool(d.get("due")),
            }
        )
    return {"experiments": t.get("experiments") or [], "decisions": decisions}


def _freshness(payload) -> list[dict]:
    """The sections that are stale or not read, each with its plain reason."""
    out = []
    for key, name in SECTION_NAMES.items():
        f = (payload.get("freshness") or {}).get(key) or {}
        if not f:
            out.append(
                {
                    "key": key,
                    "name": name,
                    "known": False,
                    "reason": "The snapshot has no reading time for this section.",
                }
            )
        elif f.get("known") is False:
            out.append(
                {"key": key, "name": name, "known": False, "reason": f.get("reason") or "This section was not read."}
            )
        elif f.get("stale"):
            out.append({"key": key, "name": name, "known": True, "reason": f.get("reason") or "The reading is old."})
    return out


def page_context(workspace, now: dt.datetime | None = None) -> dict:
    """Everything the page and its live poll show. Without a snapshot the page says so and still shows Content."""
    now = now or timezone.now()
    snap = latest(workspace)
    ctx: dict = {
        "workspace": workspace,
        "snapshot": snap,
        "content": content(workspace, now),
        "stale_limit": int(STALE_AFTER.total_seconds() // 60),
    }
    if snap is None:
        ctx["token"] = _token(None, False, ctx["content"])
        return ctx
    payload = snap.payload
    today = now.astimezone(POSTING_ZONE).date()
    age = max(now - snap.as_of, dt.timedelta(0))
    stale = age > STALE_AFTER
    ctx.update(
        {
            "payload": payload,
            "as_of": snap.as_of,
            "as_of_iso": snap.as_of.isoformat(),
            "age_words": age_words(age),
            "stale": stale,
            "stale_sections": _freshness(payload),
            "attention": payload.get("needsAttention") or {},
            "goals": _goals(payload),
            "funnel": _funnel(payload),
            "prospects": _prospects(payload, today),
            "tests": _tests(payload, today),
            "section_state": {k: (payload.get("freshness") or {}).get(k) or {} for k in SECTION_NAMES},
        }
    )
    ctx["token"] = _token(snap, stale, ctx["content"])
    return ctx


def _token(snap, stale: bool, content_counts: dict) -> str:
    raw = json.dumps([snap.state_token if snap else "", stale, content_counts], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def state_token(workspace, now: dt.datetime | None = None) -> str:
    """A short string that changes when a new snapshot arrives, when the snapshot turns stale, or when Content changes."""
    now = now or timezone.now()
    snap = latest(workspace)
    stale = bool(snap and now - snap.as_of > STALE_AFTER)
    return _token(snap, stale, content(workspace, now))
