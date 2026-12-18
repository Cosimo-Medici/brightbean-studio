"""The marketing and sales control center (EXE-298).

The Mac posts one snapshot every five minutes to ``POST /api/v1/review/control/snapshot``. The hub keeps the last 20
for each workspace and shows the newest on the Control center page. The page reads the Content section live from the
hub's own tables, so only the other sections depend on the snapshot.

Phase 3 adds goal target changes and the test loop. Each is a ``ControlRequest`` of its own kind (``goal_target``,
``test_approve``, ``test_drop``, ``test_keep``). The Mac applies it to its own records, so approving a test or changing a
goal changes records on the Mac only. Nothing here sends, posts, or schedules anything.

Phase 2 adds the stall record. The owner sets why a prospect stalled in an inline editor. The hub stores each change as
a ``ControlRequest``, shows the requested value at once, and waits for the Mac. The Mac pulls pending requests,
applies each to its own records, and reports the result. The hub never edits the Mac's records.

The snapshot is JSON with ``schemaVersion`` 1. Every figure in it is ``{value, reason}``: a figure that is not known
has ``value: null`` and a plain reason, and the page shows "Not known yet", never zero. Nothing on the page sends,
schedules, or changes anything.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import uuid

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.composer.models import Idea, PlatformPost

from . import control_funds, ideas
from .models import ControlRequest, ControlSnapshot, Essay, Tweet
from .posting_days import POSTING_ZONE
from .services import ReviewError

SCHEMA_VERSION = 1
MAX_BYTES = 1024 * 1024
STALE_AFTER = dt.timedelta(minutes=20)
STALE_CHIP_AFTER = dt.timedelta(minutes=10)
NOT_KNOWN = "Not known yet"
SECTION_NAMES = {
    "needsAttention": "Needs attention",
    "goals": "Goals",
    "funnel": "Sales funnel",
    "prospects": "Prospects",
    "tests": "Tests",
}
STALL_REASONS = (
    ("timing", "Timing: asked to wait"),
    ("budget", "Budget"),
    ("security_review", "Security review"),
    ("internal_event", "Busy with an internal event"),
    ("not_urgent", "Pain is not urgent"),
    ("no_reply", "No reply"),
    ("not_stalled", "Not stalled"),
)
STALL_LABELS = dict(STALL_REASONS)
MAX_NEXT_STEP = 300
MAX_PENDING = 200
REQUEST_LIST_LIMIT = 100
GOAL_LIMIT = 1_000_000
DOLLAR_LIMIT = 100_000_000
TEST_ACTIONS = {"approve": "test_approve", "drop": "test_drop", "keep": "test_keep"}
MAX_DROP_REASON = 200
UNDO_SECONDS = 10
TEST_KINDS = tuple(TEST_ACTIONS.values())
TEST_STATUS_WORDS = {
    "kept": "Kept",
    "dropped": "Dropped",
    "dropped_before_start": "Dropped before it started",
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
# Stall requests: the owner's changes, waiting for the Mac
# ---------------------------------------------------------------------------


def prospect_firm_ids(workspace) -> set[str]:
    """The Firm IDs of the prospects in the newest snapshot. A request for any other firm is refused."""
    snap = latest(workspace)
    rows = ((snap.payload if snap else {}).get("prospects") or {}).get("rows") or []
    return {str(r["firmId"]) for r in rows if isinstance(r, dict) and r.get("firmId")}


def create_stall_request(workspace, user, data) -> ControlRequest:
    """Validate one editor change and store it as a pending request. ``data`` is the posted form.

    Raises ``ReviewError`` with a plain message when the reason, the date, or the text is not valid, or when the firm is
    not a prospect in the newest snapshot. A change that equals the newest pending request for the firm returns that
    request, so a repeated autosave stores nothing new.
    """
    firm_id = str(data.get("firm_id", "")).strip()
    if firm_id not in prospect_firm_ids(workspace):
        raise ReviewError("That firm is not in the prospect list on this page.", 404)
    reason = str(data.get("reason", "")).strip()
    if reason not in STALL_LABELS:
        raise ReviewError("Pick a reason from the list.")
    revisit = str(data.get("revisit_date", "")).strip()
    if revisit:
        try:
            dt.date.fromisoformat(revisit)
        except ValueError as exc:
            raise ReviewError("The revisit date must be a real date.") from exc
        if len(revisit) != 10:
            raise ReviewError("The revisit date must be a real date.")
    next_step = " ".join(str(data.get("next_step", "")).split())
    if len(next_step) > MAX_NEXT_STEP:
        raise ReviewError(f"The next step is {len(next_step)} characters. The limit is {MAX_NEXT_STEP}.")
    if reason == "not_stalled":
        revisit, next_step = "", ""
    payload = {"reason": reason, "revisit_date": revisit or None, "next_step": next_step or None}
    with transaction.atomic():
        pending = ControlRequest.objects.filter(
            workspace=workspace, kind="stall", status=ControlRequest.Status.PENDING
        ).order_by("-created_at")
        newest = pending.filter(firm_id=firm_id).first()
        if newest is not None and newest.payload == payload:
            return newest
        if pending.count() >= MAX_PENDING:
            raise ReviewError("Your Mac has 200 changes waiting. Wait for it to catch up.", 429)
        return ControlRequest.objects.create(
            workspace=workspace, kind="stall", firm_id=firm_id, payload=payload, created_by=user
        )


def pending_requests(workspace) -> list[ControlRequest]:
    return list(
        ControlRequest.objects.select_related("created_by")
        .filter(workspace=workspace, status=ControlRequest.Status.PENDING)
        .order_by("created_at", "id")[:REQUEST_LIST_LIMIT]
    )


def request_payload(r: ControlRequest) -> dict:
    return {
        "id": str(r.id),
        "kind": r.kind,
        "firm_id": r.firm_id,
        "payload": r.payload,
        "created_at": r.created_at.isoformat(),
    }


def record_result(workspace, request_id, status, reason="", *, now: dt.datetime | None = None) -> ControlRequest:
    """Store the Mac's answer for one pending request. Only a pending request in this workspace takes an answer."""
    if status not in ("applied", "rejected"):
        raise ReviewError("The status must be applied or rejected.")
    reason = " ".join(str(reason or "").split())[:300]
    if status == "rejected" and not reason:
        raise ReviewError("A rejected request needs a reason.")
    with transaction.atomic():
        req = ControlRequest.objects.select_for_update().filter(id=request_id, workspace=workspace).first()
        if req is None:
            raise ReviewError("No such request.", 404)
        if req.status != ControlRequest.Status.PENDING:
            raise ReviewError(f"That request is already {req.status}.", 409)
        req.status = status
        req.applied_at = now or timezone.now()
        req.error = reason if status == "rejected" else ""
        req.save(update_fields=["status", "applied_at", "error"])
    return req


def latest_requests(workspace, kinds: tuple[str, ...] = ("stall",)) -> dict[str, ControlRequest]:
    """The newest request of the given kinds for each subject (a firm, a goal, or a test)."""
    rows = (
        ControlRequest.objects.filter(workspace=workspace, kind__in=kinds)
        .order_by("firm_id", "-created_at", "-id")
        .distinct("firm_id")
    )
    return {r.firm_id: r for r in rows}


def _requests_signature(workspace, now: dt.datetime | None = None) -> list:
    """Changes when a request is stored or answered, and when a pending one turns old."""
    now = now or timezone.now()
    rows = (
        ControlRequest.objects.filter(workspace=workspace)
        .order_by("kind", "firm_id", "-created_at", "-id")
        .distinct("kind", "firm_id")
    )
    return sorted(
        (r.kind, r.firm_id, str(r.id), r.status, r.status == "pending" and now - r.created_at > STALE_AFTER)
        for r in rows
    )


# ---------------------------------------------------------------------------
# Goal targets: the owner changes a target, and the Mac keeps the earlier one in history
# ---------------------------------------------------------------------------


def _pending_or_unseen(workspace, snap, kinds) -> list[ControlRequest]:
    """Requests the newest snapshot does not carry yet: every pending one, and each applied after the snapshot was built."""
    q = Q(status=ControlRequest.Status.PENDING)
    if snap is not None:
        q |= Q(status=ControlRequest.Status.APPLIED, applied_at__gt=snap.as_of)
    return list(ControlRequest.objects.filter(q, workspace=workspace, kind__in=kinds).order_by("created_at", "id"))


def goal_measure(snap, goal_key: str, measure_id: str) -> dict | None:
    items = ((snap.payload if snap else {}).get("goals") or {}).get("items") or []
    goal = next((g for g in items if isinstance(g, dict) and g.get("key") == goal_key), None)
    if goal is None:
        return None
    return next((m for m in goal.get("measures") or [] if isinstance(m, dict) and m.get("id") == measure_id), None)


def effective_target(workspace, snap, goal_key: str, measure_id: str, unseen=None) -> dict:
    """The target the owner sees: the snapshot's value, then each request the snapshot does not carry yet."""
    m = goal_measure(snap, goal_key, measure_id) or {}
    out = {"min": m.get("targetMin"), "max": m.get("targetMax")}
    for r in _pending_or_unseen(workspace, snap, ("goal_target",)) if unseen is None else unseen:
        if r.firm_id != goal_key:
            continue
        for c in (r.payload or {}).get("changes") or []:
            if c.get("measure") == measure_id:
                for f in ("min", "max"):
                    if f in c:
                        out[f] = c[f]
    return out


def parse_target_value(raw, label: str) -> int | float:
    """A number from what the owner typed. Raises ``ReviewError`` with a plain reason."""
    if isinstance(raw, bool) or raw is None:
        raise ReviewError(f"{label} needs a number.")
    text = str(raw).strip().replace(",", "")
    if not text:
        raise ReviewError(f"{label} needs a number.")
    if not re.fullmatch(r"-?\d+(\.\d+)?", text):
        raise ReviewError(f'{label} must be a plain number such as 40 or 1,450. "{str(raw).strip()[:20]}" is not one.')
    n = float(text)
    if n < 0:
        raise ReviewError(f"{label} cannot be negative.")
    return int(n) if n.is_integer() else n


def create_goal_target_request(workspace, user, data) -> ControlRequest | None:
    """Validate one target change and store it as a pending request. ``data`` is the posted form.

    The form holds ``goal_key``, ``measure``, and ``min`` and/or ``max``. The goal and measure must be in the newest
    snapshot, and only the fields the snapshot marks as editable can change. Returns ``None`` when the values equal the
    target the owner already sees, so a repeated autosave stores nothing.
    """
    snap = latest(workspace)
    goal_key = str(data.get("goal_key", "")).strip()[:200]
    measure_id = str(data.get("measure", "")).strip()[:120]
    m = goal_measure(snap, goal_key, measure_id)
    if m is None or not m.get("editable") or len(goal_key) > 80:
        raise ReviewError("That target is not on this page.", 404)
    label = str(m.get("label") or "This target")
    unit = str(m.get("unit") or "")
    at_most = m.get("editable") == ["max"]
    current = effective_target(workspace, snap, goal_key, measure_id)
    values: dict = {}
    for field in m["editable"]:
        if field not in data:
            continue
        word = f'The {"minimum" if field == "min" else "maximum"} for "{label}"'
        n = parse_target_value(data.get(field), word)
        if unit == "percent" and n > 100:
            raise ReviewError(f"{word} is a percent, so it cannot pass 100.")
        if n > (DOLLAR_LIMIT if unit.startswith("dollar") else GOAL_LIMIT):
            raise ReviewError(f"{word} is larger than any real target. Check the number.")
        if unit != "percent" and not unit.startswith("dollar") and not isinstance(n, int):
            raise ReviewError(f"{word} counts {unit}, so it must be a whole number.")
        if n == 0 and not at_most:
            raise ReviewError(
                f"{word} cannot be zero, because a goal with a zero target is always met. Enter a number above zero."
            )
        values[field] = n
    if not values:
        raise ReviewError("No new value was given.")
    lo = values.get("min", current.get("min"))
    hi = values.get("max", current.get("max"))
    if not at_most and lo is not None and hi is not None and lo > hi:
        raise ReviewError(f'The minimum for "{label}" ({lo}) cannot be above its maximum ({hi}).')
    changed = {f: v for f, v in values.items() if current.get(f) != v}
    if not changed:
        return None
    payload = {"changes": [{"measure": measure_id, **changed}]}
    with transaction.atomic():
        pending = ControlRequest.objects.filter(
            workspace=workspace, kind="goal_target", status=ControlRequest.Status.PENDING
        ).order_by("-created_at")
        newest = pending.filter(firm_id=goal_key).first()
        if newest is not None and newest.payload == payload:
            return newest
        if pending.count() >= MAX_PENDING:
            raise ReviewError("Your Mac has 200 changes waiting. Wait for it to catch up.", 429)
        return ControlRequest.objects.create(
            workspace=workspace, kind="goal_target", firm_id=goal_key, payload=payload, created_by=user
        )


# ---------------------------------------------------------------------------
# Tests: Approve, Drop, and Keep are decisions, so each is a request the Mac applies
# ---------------------------------------------------------------------------


def _snapshot_test(snap, key: str) -> tuple[str | None, dict | None]:
    t = ((snap.payload if snap else {}).get("tests")) or {}
    for slot in ("proposed", "running"):
        v = t.get(slot)
        if isinstance(v, dict) and v.get("key") == key:
            return slot, v
    for v in t.get("finished") or []:
        if isinstance(v, dict) and v.get("key") == key:
            return "finished", v
    return None, None


def create_test_request(workspace, user, data) -> ControlRequest:
    """Validate one Approve, Drop, or Keep press and store it as a pending request. ``data`` is the posted form.

    Approve needs the proposed test. Drop needs the proposed test or the running test, before or at its end date, and
    can carry a one-line ``reason`` that the Mac records with the decision. Keep needs the running test once it has
    reached its end date. A press that equals the request already waiting for that test returns that request. Any other
    press for a test with a request waiting is refused.
    """
    snap = latest(workspace)
    key = str(data.get("test_key", "")).strip()[:200]
    action = str(data.get("action", "")).strip()
    if action not in TEST_ACTIONS:
        raise ReviewError("Pick Approve, Drop, or Keep.")
    slot, test = _snapshot_test(snap, key)
    if test is None or len(key) > 80:
        raise ReviewError("That test is not on this page.", 404)
    ended = bool(test.get("ended"))
    allowed = {
        "approve": slot == "proposed",
        "drop": slot in ("proposed", "running"),
        "keep": slot == "running" and ended,
    }[action]
    if not allowed:
        raise ReviewError(
            {
                "approve": "Only a proposed test can be approved.",
                "drop": "A test can be dropped while it is proposed or running.",
                "keep": "A test can be kept when it reaches its end date.",
            }[action]
        )
    kind = TEST_ACTIONS[action]
    payload: dict = {}
    if action == "drop":
        reason = " ".join(str(data.get("reason", "")).split())
        if len(reason) > MAX_DROP_REASON:
            raise ReviewError(f"Keep the reason to {MAX_DROP_REASON} characters or fewer.")
        if reason:
            payload["reason"] = reason
    with transaction.atomic():
        pending = ControlRequest.objects.filter(
            workspace=workspace, kind__in=TEST_KINDS, status=ControlRequest.Status.PENDING
        ).order_by("-created_at")
        waiting = pending.filter(firm_id=key).first()
        if waiting is not None:
            if waiting.kind == kind:
                return waiting
            raise ReviewError("A change to this test is already waiting for your Mac.", 409)
        if pending.count() >= MAX_PENDING:
            raise ReviewError("Your Mac has 200 changes waiting. Wait for it to catch up.", 429)
        return ControlRequest.objects.create(workspace=workspace, kind=kind, firm_id=key, payload=payload, created_by=user)


def cancel_test_drop(workspace, data) -> None:
    """Undo a Drop that your Mac has not applied. The pending request is deleted, so the Mac never sees it."""
    key = str(data.get("test_key", "")).strip()[:80]
    with transaction.atomic():
        req = (
            ControlRequest.objects.select_for_update()
            .filter(workspace=workspace, kind="test_drop", firm_id=key)
            .order_by("-created_at", "-id")
            .first()
        )
        if req is None:
            raise ReviewError("There is no drop to undo.", 404)
        if req.status != ControlRequest.Status.PENDING:
            raise ReviewError("Your Mac already applied this drop, so it can't be undone here.", 409)
        req.delete()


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
        # A card the daily clearing took off the boards isn't waiting (EXE-330).
        .filter(review_idea__cleared_at__isnull=True)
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


def age_short(age: dt.timedelta) -> str:
    """'3 min ago', '2 h ago', or '4 d ago'. The page script keeps the same wording current."""
    minutes = int(age.total_seconds() // 60)
    if minutes < 1:
        return "under 1 min ago"
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 48 * 60:
        return f"{minutes // 60} h ago"
    return f"{minutes // (24 * 60)} d ago"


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


FUNNEL_SHORT = {
    "emailsSent": "Emails",
    "replies": "Replies",
    "meetingsBooked": "Meetings",
    "callsHeld": "Calls",
    "firms": "Firms",
}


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
            {"key": k, "label": label, "short": FUNNEL_SHORT[k], "help": (f.get("definitions") or {}).get(k, "")}
            for k, label in FUNNEL_COLUMNS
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


def _num(v) -> str:
    """A target for an input box: 25, 0.1, or an empty string."""
    if isinstance(v, bool) or not isinstance(v, int | float):
        return ""
    return str(int(v)) if float(v).is_integer() else str(v)


def _request_state(req: ControlRequest | None, snap, now: dt.datetime) -> dict:
    """The words beside a goal or test control. A pending request reads Saving to your Mac. A rejected one says why."""
    if req is None:
        return {"state": "", "note": ""}
    if req.status == ControlRequest.Status.PENDING:
        note = "Saving to your Mac"
        if now - req.created_at > STALE_AFTER:
            note = f"Waiting for your Mac. It has not picked this up for {age_words(now - req.created_at).removesuffix(' ago')}."
        return {"state": "pending", "note": note}
    if req.status == ControlRequest.Status.APPLIED:
        return {"state": "saved", "note": "Saved"}
    return {"state": "rejected", "note": f"Your Mac did not save this change. {req.error}".strip()}


def _goal_measure_view(m: dict, goal_key: str, workspace, snap, today: dt.date, unseen) -> dict:
    """One measure with its change control: the fields the Mac allows, each holding the target the owner sees."""
    fields = [f for f in (m.get("editable") or []) if f in ("min", "max")]
    eff = effective_target(workspace, snap, goal_key, str(m.get("id") or ""), unseen) if fields and m.get("id") else {}
    earlier = m.get("earlier") if isinstance(m.get("earlier"), dict) else None
    return {
        **m,
        "fields": [
            {
                "name": f,
                "label": "Maximum" if f == "max" else ("Minimum" if "max" in fields else "Target"),
                "value": _num(eff.get(f)),
            }
            for f in fields
        ],
        "unit_label": str(m.get("unit") or ""),
        "earlier_text": earlier.get("text") if earlier else "",
        "earlier_day": _day(earlier["changedOn"], today) if earlier and earlier.get("changedOn") else "",
    }


def _goals(payload, workspace=None, snap=None, now: dt.datetime | None = None) -> dict:
    g = payload.get("goals") or {}
    now = now or timezone.now()
    today = now.astimezone(POSTING_ZONE).date()
    requests = latest_requests(workspace, ("goal_target",)) if workspace is not None else {}
    unseen = _pending_or_unseen(workspace, snap, ("goal_target",)) if workspace is not None else []
    items = []
    for i in g.get("items") or []:
        if not isinstance(i, dict):
            continue
        key = str(i.get("key") or "")
        measures = [
            _goal_measure_view(m, key, workspace, snap, today, unseen)
            for m in i.get("measures") or []
            if isinstance(m, dict)
        ]
        edit = _request_state(requests.get(key), snap, now) if key in requests else {"state": "", "note": ""}
        items.append(
            {
                **i,
                "measures": measures,
                "editable": any(m["fields"] for m in measures),
                "inline_edit": len(measures) == 1 and bool(measures[0]["fields"]),
                "edit": edit,
                "earlier_target": i.get("earlierTarget") or "",
                "changed_on": _day(i["targetChangedOn"], today) if i.get("targetChangedOn") else "",
            }
        )
    for i in items:
        _goal_view(i)
    behind = [i for i in items if i.get("state") == "behind"]
    # Gaps have different units, so the rows sort by the gap as a share of the pace value. A tie keeps the manager's rank.
    behind.sort(key=lambda i: (-(i["worst"].get("ratio") or 0), i.get("rank") or 0))
    rest = [i for i in items if i.get("state") != "behind"]
    on_pace = sum(1 for i in items if i.get("state") in ("on_pace", "ahead", "met"))
    return {
        "count": len(items),
        "behind": behind,
        "rest": rest,
        "on_pace": on_pace,
        "unknown": sum(1 for i in items if i.get("state") == "unknown"),
    }


STATE_CHIPS = {
    "behind": ("Behind", "behind"),
    "on_pace": ("On pace", "good"),
    "ahead": ("On pace", "good"),
    "met": ("Met", "good"),
    "unknown": ("No data", "quiet"),
    "not_due": ("Not due", "quiet"),
}
_NUMBER = re.compile(r"\$?\d[\d,]*(?:\.\d+)?%?")
_TARGET = re.compile(r"^(?P<q>below|under|above|over)?\s*(?P<a>\$?\d[\d,]*(?:\.\d+)?%?)(?:\s+to\s+(?P<b>\$?\d[\d,]*(?:\.\d+)?%?))?")


def _first_number(text) -> float | None:
    m = _NUMBER.search(str(text or ""))
    return float(m.group(0).replace("$", "").replace(",", "").replace("%", "")) if m else None


def _short_target(text) -> str:
    """'25 to 50 calls each month' as '25 to 50'. '1.8% or more' as '1.8%'. 'below 0.1%' stays."""
    m = _TARGET.match(str(text or "").strip())
    if not m:
        return str(text or "")
    out = m.group("a") + (f" to {m.group('b')}" if m.group("b") else "")
    return f"{m.group('q')} {out}" if m.group("q") else out


def _short_actual(text) -> str:
    m = _NUMBER.search(str(text or ""))
    return m.group(0) if m else "No data"


def _pct(v: float, scale: float) -> float:
    return round(max(0.0, min(100.0, v / scale * 100)), 1) if scale > 0 else 0.0


def _trim(v: float) -> str:
    """One decimal at most; a value of 100 or more shows as a whole number."""
    if abs(v) >= 100:
        return f"{round(v):,}"
    return f"{v:,.1f}".rstrip("0").rstrip(".")


def _gap_figure(m: dict) -> str:
    """A short gap from the snapshot's own behindBy and gap sentence: '2.3 behind pace', '40 points under', '282 behind'."""
    by = m.get("behindBy")
    if not isinstance(by, int | float) or isinstance(by, bool):
        return ""
    gap = str(m.get("gap") or "")
    n = _trim(float(by))
    if gap.startswith("Under the target"):
        return f"{n} points under" if " points" in gap else f"{n} under"
    if gap.startswith("Over the limit"):
        return f"{n} points over" if " points" in gap else f"{n} over"
    return f"{n} behind pace" if gap.startswith("Behind pace") else f"{n} behind"


def _bullet(m: dict) -> dict:
    """What a bullet graph needs for one measure: the bar, the target tick, and the pace marker, each as a percent of the track."""
    state = m.get("state") or "unknown"
    word, tone = STATE_CHIPS.get(state, ("No data", "quiet"))
    known = state != "unknown" and str(m.get("current")) != NOT_KNOWN
    actual = _first_number(m.get("current")) if known else None
    pace = _first_number(m.get("onPace")) if known and state != "not_due" else None
    at_most = str(m.get("target") or "").lower().startswith(("below", "under"))
    tmin, tmax = m.get("targetMin"), m.get("targetMax")
    target = tmax if at_most else tmin
    if not isinstance(target, int | float) or isinstance(target, bool):
        target = _first_number(m.get("target"))
    scale = max([v for v in (target, actual, pace) if v is not None] or [0])
    ratio = None
    if state == "behind" and isinstance(m.get("behindBy"), int | float):
        ratio = m["behindBy"] / pace if pace else float(m["behindBy"])
    gap_figure = _gap_figure(m) if state == "behind" else ""
    reason = str(m.get("reason") or "") if state == "unknown" else ""
    note_parts = []
    if known and pace is not None and state != "not_due":
        note_parts.append(f"Pace today {_trim(pace)}")
    if gap_figure:
        note_parts.append(gap_figure)
    if state == "not_due":
        note_parts.append(re.sub(r"^Not due yet\.?\s*", "", str(m.get("gap") or "")).strip() or "Not due yet")
    return {
        **m,
        "gap_figure": gap_figure,
        "note_parts": note_parts,
        "reason_text": reason,
        "reason_long": len(reason) > 90,
        "chip": word,
        "tone": tone,
        "known": known,
        "actual_text": _short_actual(m.get("current")) if known else "No data",
        "target_text": _short_target(m.get("target")),
        "show_bar": known and scale > 0,
        "actual_pct": _pct(actual, scale) if actual is not None else 0,
        "target_pct": _pct(target, scale) if target is not None else 100,
        "pace_pct": _pct(pace, scale) if pace is not None else None,
        "pace_text": _trim(pace) if pace is not None else "",
        "ratio": ratio,
    }


def _goal_view(g: dict) -> None:
    """Adds the row's short label, chip, and worst measure to a goal."""
    measures = [_bullet(m) for m in g["measures"]]
    behind = [m for m in measures if m["ratio"] is not None]
    if behind:
        worst = max(behind, key=lambda m: m["ratio"])
    else:
        order = {"unknown": 0, "not_due": 1}
        worst = min(measures, key=lambda m: order.get(m.get("state"), 2)) if measures else {}
    word, tone = STATE_CHIPS.get(g.get("state"), ("No data", "quiet"))
    g.update(
        {
            "measures": measures,
            "worst": worst,
            "short": g.get("shortLabel") or g.get("title") or "",
            "chip": word,
            "tone": tone,
            "multi": len(measures) > 1,
            "gap_figure": worst.get("gap_figure", "") if g.get("state") == "behind" else "",
        }
    )


def _stall_values(stall) -> dict:
    """The editor's three values from a snapshot stall or a request payload."""
    stall = stall if isinstance(stall, dict) else {}
    reason = stall.get("reason") if stall.get("reason") in STALL_LABELS else "not_stalled"
    return {
        "reason": reason,
        "revisit_date": stall.get("revisitDate", stall.get("revisit_date")) or "",
        "next_step": stall.get("nextStep", stall.get("next_step")) or "",
    }


def _stall_state(row_stall, req: ControlRequest | None, snap, now: dt.datetime) -> dict:
    """What a row's editor shows and the words next to it.

    A pending request shows its requested value at once, marked "Saving to your Mac". An applied request shows its value
    as "Saved" until a snapshot built after the apply arrives, which carries the same value. A rejected request keeps the
    Mac's value and says why the Mac refused.
    """
    values = _stall_values(row_stall)
    state, note = "", ""
    if req is not None:
        mine = _stall_values(req.payload)
        if req.status == ControlRequest.Status.PENDING:
            values, state, note = mine, "pending", "Saving to your Mac"
            if now - req.created_at > STALE_AFTER:
                note = f"Waiting for your Mac. It has not picked this up for {age_words(now - req.created_at).removesuffix(' ago')}."
        elif req.status == ControlRequest.Status.APPLIED:
            if snap is not None and req.applied_at and snap.as_of < req.applied_at:
                values = mine
            state, note = "saved", "Saved"
        else:
            state, note = "rejected", f"Your Mac did not save this change. {req.error}".strip()
    return {**values, "state": state, "note": note}


def _iso_date(text) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(text)[:10])
    except ValueError:
        return None


def _relative_day(d: dt.date | None, today: dt.date) -> str:
    """'3 d ago', 'today', 'in 5 d', or '2 mo ago'. An empty string when there is no date."""
    if d is None:
        return ""
    days = (today - d).days
    if days == 0:
        return "today"
    if days < 0:
        return f"in {-days} d"
    if days < 90:
        return f"{days} d ago"
    return f"{days // 30} mo ago"


REVISIT_WINDOW_DAYS = 14
RECENT_DAYS = 60


def _prospect_row(r, today: dt.date, requests, snap, now) -> dict:
    firm_id = str(r.get("firmId") or "")
    row = _prospect_base(r, today, requests, snap, now, firm_id)
    stall = row["stall"] or {}
    last, due = _iso_date(r.get("lastContact")), _iso_date(r.get("dueDate"))
    revisit = _iso_date(stall.get("revisit_date"))
    stalled = bool(stall) and stall.get("reason") not in ("", "not_stalled")
    due_past = bool(due and due < today)
    revisit_soon = bool(stalled and revisit and revisit <= today + dt.timedelta(days=REVISIT_WINDOW_DAYS))
    contacted_lately = bool(last and (today - last).days <= RECENT_DAYS)
    row.update(
        {
            "last_iso": last.isoformat() if last else "",
            "last_rel": _relative_day(last, today),
            "due_iso": due.isoformat() if due else "",
            "due_past": due_past,
            "stalled": stalled,
            "stall_label": STALL_LABELS.get(stall.get("reason"), "") if stalled else "",
            "needs_action": revisit_soon or (due_past and contacted_lately),
            "active": row["recent"],
            "quiet": not row["recent"],
        }
    )
    return row


def _prospect_base(r, today: dt.date, requests, snap, now, firm_id: str) -> dict:
    return {
        "firm_id": firm_id,
        "firm": r.get("firm", ""),
        "buyer_type": r.get("buyerType") or "Other and unclassified",
        "stage": r.get("stage") or "No stage recorded",
        "last_contact": _day(r["lastContact"], today) if r.get("lastContact") else "None recorded",
        "next_step": r.get("nextStep") or "None recorded",
        "due": _day(r["dueDate"], today) if r.get("dueDate") else "",
        "calls_month": r.get("callsThisMonth"),
        "calls_total": r.get("callsTotal"),
        "recent": r.get("recent", True) is not False,
        "stall": _stall_state(r.get("stall"), requests.get(firm_id), snap, now) if firm_id else None,
    }


def _stall_summary(payload, today: dt.date) -> dict | None:
    s = (payload.get("prospects") or {}).get("stallSummary")
    if not isinstance(s, dict):
        return None
    due = [
        {
            "firm": d.get("firm", ""),
            "reason": d.get("reasonLabel") or STALL_LABELS.get(d.get("reason"), ""),
            "date": _day(d["revisitDate"], today),
            "overdue": bool(d.get("overdue")),
            "next_step": d.get("nextStep") or "None recorded",
        }
        for d in s.get("dueToRevisit") or []
        if d.get("revisitDate")
    ]
    return {
        "stalled": s.get("stalledCount", 0),
        "total": s.get("prospectCount", 0),
        "by_reason": s.get("byReason") or [],
        "by_buyer_type": s.get("byBuyerType") or [],
        "due": due,
        "window": s.get("revisitWindowDays", 14),
    }


def _prospects(payload, today: dt.date, workspace=None, snap=None, now: dt.datetime | None = None) -> dict:
    p = payload.get("prospects") or {}
    now = now or timezone.now()
    requests = latest_requests(workspace) if workspace is not None else {}
    rows = [_prospect_row(r, today, requests, snap, now) for r in p.get("rows") or []]
    # Needs action first, most recent contact first inside each group.
    rows.sort(key=lambda r: r["last_iso"], reverse=True)
    rows.sort(key=lambda r: not r["needs_action"])
    return {
        "rows": rows,
        "counts": {
            "needs": sum(1 for r in rows if r["needs_action"]),
            "active": sum(1 for r in rows if r["active"]),
            "all": len(rows),
            "quiet": sum(1 for r in rows if r["quiet"]),
        },
        "recent": [r for r in rows if r["recent"]],
        "idle": [r for r in rows if not r["recent"]],
        "recent_days": p.get("recentDays", 60),
        "count": p.get("count"),
        "summary": _stall_summary(payload, today),
    }


def _test_view(t: dict, today: dt.date) -> dict:
    """One test as the page shows it. The snapshot supplies plain text. The page adds the dates and the outcome words."""
    status = t.get("status")
    outcome = t.get("outcome")
    outcome_key = "dropped_before_start" if status == "dropped_before_start" else outcome
    return {
        **t,
        "start_text": _day(t["windowStart"], today) if t.get("windowStart") else "",
        "end_text": _day(t["windowEnd"], today) if t.get("windowEnd") else "",
        "decided_text": _day(t["decidedOn"], today) if t.get("decidedOn") else "",
        "outcome_text": TEST_STATUS_WORDS.get(outcome_key, ""),
        "days_left_text": (
            "Ends today" if t.get("daysLeft") == 0 else f"{t['daysLeft']} day{'s' if t['daysLeft'] != 1 else ''} left"
        )
        if t.get("daysLeft") is not None
        else "",
        "recommendation_action": (t.get("recommendation") or {}).get("action"),
        "recommendation_text": (t.get("recommendation") or {}).get("text") or "",
    }


def _test_buttons(t: dict, slot: str, req: ControlRequest | None, snap, now: dt.datetime) -> dict:
    """Which buttons a test shows. A request that waits, or that the newest snapshot does not carry yet, hides them."""
    state = _request_state(req, snap, now)
    unseen = (
        req is not None
        and req.status == ControlRequest.Status.APPLIED
        and snap is not None
        and req.applied_at is not None
        and snap.as_of < req.applied_at
    )
    if unseen:
        state = {
            "state": "saved",
            "note": "Saved. This page shows the new state when your Mac posts its next snapshot.",
        }
    busy = (req is not None and req.status == ControlRequest.Status.PENDING) or unseen
    ended = bool(t.get("ended"))
    return {
        **state,
        "approve": slot == "proposed" and not busy,
        "drop": slot in ("proposed", "running") and not busy,
        "keep": slot == "running" and ended and not busy,
    }


def _tests(payload, today: dt.date, workspace=None, snap=None, now: dt.datetime | None = None) -> dict:
    t = payload.get("tests") or {}
    now = now or timezone.now()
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
    requests = latest_requests(workspace, TEST_KINDS) if workspace is not None else {}

    def slot(name):
        v = t.get(name)
        if not isinstance(v, dict) or not v.get("key"):
            return None
        return {**_test_view(v, today), "buttons": _test_buttons(v, name, requests.get(v["key"]), snap, now)}

    finished = [_test_view(v, today) for v in t.get("finished") or [] if isinstance(v, dict)]
    return {
        "experiments": t.get("experiments") or [],
        "decisions": decisions,
        "proposed": slot("proposed"),
        "running": slot("running"),
        "finished": finished,
        "has_loop": any(k in t for k in ("proposed", "running", "finished")),
    }


# ---------------------------------------------------------------------------
# Page view models: alerts, tiles, funnel card, test card, content, decisions
# ---------------------------------------------------------------------------

ALERT_CAUSES = {"sending_stopped": "sending", "stop_not_cleared": "sending", "scheduled_not_sent": "sending"}
ALERT_HEADLINES = {
    "sending": "Email sending stopped",
    "first_touch_hold": "First emails held",
}
MAX_ALERT_ROWS = 3


def _clock(value) -> str:
    """'8 Dec, 3:03 p.m.' in New York time, from an ISO time. An empty string when the time is missing."""
    when = parse_datetime(str(value or ""))
    if when is None:
        return ""
    local = when.astimezone(POSTING_ZONE)
    hour = local.hour % 12 or 12
    return f"{local.day} {local:%b}, {hour}:{local.minute:02d} {'a.m.' if local.hour < 12 else 'p.m.'}"


def _headline(text: str, limit: int = 8) -> str:
    words = str(text).replace("_", " ").split()
    return " ".join(words[:limit]).rstrip(".,;:")


def _alerts(attention: dict) -> dict:
    """At most three rows. Items that share one cause merge into one row, and each row keeps every original sentence."""
    status = attention.get("status")
    if status == "clear":
        return {"state": "clear", "rows": [], "summary": "Nothing needs attention"}
    if status != "attention":
        return {"state": "unknown", "rows": [], "summary": "Alert state not known"}
    facts = attention.get("facts") or {}
    groups: dict[str, list[dict]] = {}
    for item in attention.get("items") or []:
        if isinstance(item, dict):
            groups.setdefault(ALERT_CAUSES.get(item.get("id"), str(item.get("id") or "other")), []).append(item)
    rows = []
    for cause, items in groups.items():
        severity = "stopped" if any(i.get("severity") == "stopped" for i in items) else "held"
        lead = [i for i in items if i.get("id") == "sending_stopped"] or items
        since = sorted(str(i.get("since")) for i in lead if i.get("since"))
        pieces = [f"since {_clock(since[0])}"] if since and _clock(since[0]) else []
        if cause == "sending":
            if facts.get("scheduledPastDue"):
                pieces.append(f"{facts['scheduledPastDue']:,} emails past due")
            elif facts.get("scheduledEmails"):
                pieces.append(f"{facts['scheduledEmails']:,} emails scheduled, none sent")
        elif cause == "first_touch_hold":
            if facts.get("heldEmails"):
                pieces.append(f"{facts['heldEmails']:,} emails held")
            reason = re.search(r"reason recorded: ([^.]+)\.", " ".join(str(i.get("text") or "") for i in items))
            if reason:
                pieces.append(reason.group(1))
        rows.append(
            {
                "cause": cause,
                "severity": severity,
                "headline": ALERT_HEADLINES.get(cause) or _headline(cause if len(items) > 1 else cause.replace("_", " ").capitalize()),
                "facts": " \u00b7 ".join(pieces),
                "texts": [str(i.get("text") or "") for i in items] + ([attention["rule"]] if attention.get("rule") else []),
                "count": len(items),
            }
        )
    rows.sort(key=lambda r: r["severity"] != "stopped")
    if len(rows) > MAX_ALERT_ROWS:
        rest = rows[MAX_ALERT_ROWS - 1 :]
        rows = rows[: MAX_ALERT_ROWS - 1] + [
            {
                "cause": "more",
                "severity": "stopped" if any(r["severity"] == "stopped" for r in rest) else "held",
                "headline": f"{len(rest)} more conditions",
                "facts": " \u00b7 ".join(r["headline"] for r in rest),
                "texts": [t for r in rest for t in r["texts"]],
                "count": len(rest),
            }
        ]
    return {"state": "attention", "rows": rows, "summary": ""}


def _compare(this: str, last: str, last_label: str) -> dict:
    a, b = _first_number(this), _first_number(last)
    if a is None or b is None:
        return {"dir": "none", "text": "No comparison"}
    return {"dir": "up" if a > b else "down" if a < b else "same", "text": f"{last} {last_label}"}


def _tiles(goals: dict, funnel: dict, prospects: dict) -> list[dict]:
    total = funnel["total"]["cells"]
    last_label = "last month"
    on_pace = {
        "key": "goals",
        "label": "Goals on pace",
        "value": f"{goals['on_pace']} of {goals['count']}",
        "compare": {"dir": "none", "text": f"{len(goals['behind'])} behind pace"},
        "help": "Goals on pace or met. Goals with no data or not yet due do not count.",
    }
    out = [on_pace]
    for idx, label in ((0, "Emails sent this month"), (1, "Replies from a person"), (3, "Calls held")):
        cell = total[idx]
        out.append(
            {
                "key": FUNNEL_COLUMNS[idx][0],
                "label": label,
                "value": cell["this"]["text"] if cell["this"]["known"] else "No data",
                "compare": _compare(cell["this"]["text"], cell["last"]["text"], last_label)
                if cell["this"]["known"] and cell["last"]["known"]
                else {"dir": "none", "text": "No comparison"},
                "help": funnel["columns"][idx]["help"],
            }
        )
    counts = prospects.get("counts") or {"needs": 0, "all": 0}
    out.append(
        {
            "key": "prospects",
            "label": "Prospects needing action",
            "value": str(counts["needs"]),
            "compare": {"dir": "none", "text": f"of {counts['all']} prospects"},
            "help": "Prospects marked as stalled with a revisit date in the next 14 days or past, or with a past due date and a contact in the last 60 days.",
        }
    )
    return out


def _funnel_card(funnel: dict) -> dict:
    """Five stages with a count, the share of the stage before, and last month's count."""
    stages, previous, top = [], None, None
    for (key, label), cell in zip(FUNNEL_COLUMNS, funnel["total"]["cells"], strict=True):
        this = _first_number(cell["this"]["text"]) if cell["this"]["known"] else None
        if top is None and this is not None:
            top = this
        share = None
        if this is not None and previous:
            share = round(this / previous * 100)
        stages.append(
            {
                "key": key,
                "label": label,
                "this": cell["this"]["text"] if cell["this"]["known"] else "No data",
                "reason": cell["this"]["reason"],
                "known": cell["this"]["known"],
                "last": cell["last"]["text"] if cell["last"]["known"] else "No data",
                "share": share,
                "width": max(1.5, round(this / top * 100, 1)) if this and top else 0,
                "zero": this == 0 and bool(previous),
                "help": funnel["columns"][len(stages)]["help"],
            }
        )
        previous = this
    return {"stages": stages}


def _content_card(content_data: dict) -> dict:
    rows = content_data["rows"]
    return {
        "ideas": content_data["ideas_waiting"],
        "scheduled": sum(r["scheduled"] for r in rows),
        "published": sum(r["published"] for r in rows),
        "scheduled_detail": ", ".join(f"{r['label']} {r['scheduled']}" for r in rows),
        "published_detail": ", ".join(f"{r['label']} {r['published']}" for r in rows),
    }


def _test_number(block) -> float | None:
    if not isinstance(block, dict):
        return None
    v = block.get("value")
    if isinstance(v, int | float) and not isinstance(v, bool):
        return float(v)
    return _first_number(block.get("text"))


def _test_card_slot(t: dict, today: dt.date) -> dict:
    """The one-line view of a test: the bullet numbers and the days-left progress."""
    current, baseline, win = (_test_number(t.get(k)) for k in ("current", "baseline", "win"))
    target = win if win is not None else baseline
    scale = max([v for v in (current, baseline, target) if v is not None] or [0])
    start, end = _iso_date(t.get("windowStart")), _iso_date(t.get("windowEnd"))
    progress = None
    if start and end and end > start:
        progress = round(max(0, min(1, (today - start).days / (end - start).days)) * 100)
    return {
        "bullet": scale > 0 and current is not None,
        "actual_pct": _pct(current, scale) if current is not None else 0,
        "baseline_pct": _pct(baseline, scale) if baseline is not None else None,
        "target_pct": _pct(target, scale) if target is not None else None,
        "progress": progress,
    }


def _next_review(tests: dict) -> str:
    """The date of the next weekly review, from the snapshot's own ``nextReviewOn``. Empty when the snapshot has none."""
    d = _iso_date(tests.get("nextReviewOn")) if tests.get("nextReviewOn") else None
    return f"{d.day} {d:%b}" if d else ""


def _decision_rows(decisions: list[dict]) -> list[dict]:
    out = []
    for d in decisions:
        words = d["what"].split()
        first = re.split(r"(?<=[.!?])\s", d["what"].strip(), maxsplit=1)[0]
        short = first if len(first.split()) <= 12 else " ".join(words[:12]) + " ..."
        out.append({**d, "short": short, "more": len(first.split()) > 12 or first != d["what"].strip() or bool(d["why"])})
    return out


def _freshness(payload) -> list[dict]:
    """The sections that are stale or not read, each with its plain reason."""
    out = []
    names = dict(SECTION_NAMES)
    if "email" in payload:
        names["email"] = "Email"
    if "funds" in payload:
        names["funds"] = "Fund brief"
    for key, name in names.items():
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


# ---------------------------------------------------------------------------
# The Email tab (EXE-298). Every figure comes from the snapshot's `email` section, which the Mac reads from the outreach database.
# ---------------------------------------------------------------------------

EMAIL_TONES = {"behind": "behind", "warn": "warn", "good": "good", "quiet": "quiet", "stopped": "stopped"}
CHECK_WORDS = {"behind": "Fail", "warn": "Warning", "good": "Pass"}
CHECK_ORDER = {"behind": 0, "warn": 1, "good": 2, "quiet": 3}
ENGINE_WORDS = {"sending": ("good", "Sending"), "stopped": ("stopped", "Stopped"), "held": ("held", "Held")}
JUDGEMENT_WORDS = {
    "interested": ("good", "Interested"),
    "declined": ("stopped", "Declined"),
    "neutral": ("plain", "No decision"),
    "automatic": ("quiet", "Automatic"),
}
ADDRESS_GROUP_AFTER = 8


def _rate(v) -> str:
    """A rate as a percent: whole numbers, except a rate under 10 percent shows one decimal."""
    if not isinstance(v, int | float) or isinstance(v, bool):
        return "No data"
    p = v * 100
    return f"{p:.1f}%" if p < 10 else f"{p:.0f}%"


def _n(v) -> str:
    return f"{v:,}" if isinstance(v, int | float) and not isinstance(v, bool) else "No data"


def _rate_bullet(rate, target) -> dict:
    """The bullet graph input for a reply rate against its target rate."""
    if not isinstance(rate, int | float) or not isinstance(target, int | float):
        return {"show_bar": False}
    scale = max(target * 1.5, rate * 1.1) or 1
    return {
        "show_bar": True,
        "actual_text": _rate(rate),
        "target_text": _rate(target),
        "actual_pct": round(min(100.0, rate / scale * 100), 1),
        "target_pct": round(min(100.0, target / scale * 100), 1),
        "pace_pct": None,
        "pace_text": "",
    }


def _group_names(g: dict) -> dict:
    """The words for one group. A group with a plain title shows the title and, below it, the code name and arm."""
    label = str(g.get("label") or "")
    code, _, arm = label.partition(": ")
    running = "(running)" in code
    code = code.replace(" (running)", "")
    arm_text = (arm.capitalize() + (", running" if running else "")) if arm else ""
    title = str(g.get("title") or "")
    if title:
        return {"name": title, "sub": arm_text, "code": code, "show_code": True}
    return {"name": code, "sub": arm_text, "code": code, "show_code": False}


def _email_groups(email: dict) -> list[dict]:
    target = (email.get("targets") or {}).get("replyRate")
    rows = []
    for g in email.get("groups") or []:
        j = g.get("judgement") or {}
        rows.append(
            {
                "key": g.get("key"),
                "label": g.get("label"),
                **_group_names(g),
                "emails": _n(g.get("emails")),
                "follow_ups": _n(g.get("followUps")),
                "replies": _n(g.get("replies")),
                "rate": _rate(g.get("replyRate")) if g.get("emails") else "No data",
                "bullet": _rate_bullet(g.get("replyRate") if g.get("emails") else None, target),
                "meetings": _n(g.get("meetings")),
                "tone": EMAIL_TONES.get(j.get("tone"), "quiet"),
                "word": j.get("word") or "No data",
                "why": j.get("why") or "",
                "_sort": (j.get("rank", 9), g.get("replyRate") if isinstance(g.get("replyRate"), int | float) else 1),
            }
        )
    rows.sort(key=lambda r: r["_sort"])
    return rows


def _email_follow_up_totals(email: dict) -> dict | None:
    """Follow-ups in the two version groups and from other sending addresses, which add up to the overall figure."""
    t = email.get("totals") or {}
    if not all(isinstance(t.get(k), int) for k in ("followUps", "followUpsInGroups", "followUpsOther")):
        return None
    return {
        "all": _n(t["followUps"]),
        "in_groups": _n(t["followUpsInGroups"]),
        "other": _n(t["followUpsOther"]),
        "show_other": t["followUpsOther"] > 0,
    }


def _email_days(email: dict, today: dt.date) -> dict:
    days = email.get("daily") or []
    top = max([d.get("emails", 0) for d in days] or [0])
    stopped = (email.get("engine") or {}).get("state") == "stopped"
    out = []
    for d in days:
        try:
            when = dt.date.fromisoformat(str(d.get("day")))
        except ValueError:
            continue
        sent, replies = int(d.get("emails") or 0), int(d.get("replies") or 0)
        out.append(
            {
                "label": f"{when:%b} {when.day}",
                "weekday": f"{when:%a}",
                "day_number": when.day,
                "sent": sent,
                "replies": replies,
                "height": round(sent / top * 100, 1) if top else 0,
                "zero": sent == 0,
                "aria": f"{when:%A}, {when:%b} {when.day}: {sent} emails sent, "
                f"{replies} {'reply' if replies == 1 else 'replies'} from a person",
            }
        )
    return {
        "bars": out,
        "max": top,
        "first": out[0]["label"] if out else "",
        "last": out[-1]["label"] if out else "",
        "stopped": stopped,
    }


def _email_addresses(email: dict) -> dict:
    rows = []
    for a in email.get("addresses") or []:
        st = a.get("state") or {}
        rows.append(
            {
                "address": a.get("address") or "",
                "domain": a.get("domain") or "",
                "sent": _n(a.get("sentToday")),
                "cap": _n(a.get("cap")),
                "rate": _rate(a.get("bounceRate")) if a.get("sent30") else "No data",
                "bounced": f"{_n(a.get('bounced30'))} of {_n(a.get('sent30'))}",
                "tone": EMAIL_TONES.get(st.get("tone"), "quiet"),
                "word": st.get("word") or "No data",
                "firms": _n(a.get("firms")),
                "first": _n(a.get("firstEmails")),
                "follow": _n(a.get("followUps")),
                "still": _n(a.get("stillToday")),
                "replies": _n(a.get("replies")),
                "declines": _n(a.get("declines")),
                "daily": a.get("daily") or [],
                "_sent": a.get("sentToday") or 0,
                "_cap": a.get("cap") or 0,
            }
        )
    rows.sort(key=lambda r: ({"stopped": 0, "warn": 1}.get(r["tone"], 2), r["address"]))
    grouped = len(rows) > ADDRESS_GROUP_AFTER
    domains: dict[str, dict] = {}
    if grouped:
        for r in rows:
            g = domains.setdefault(r["domain"], {"domain": r["domain"], "rows": [], "sent": 0, "cap": 0, "tone": "good"})
            g["rows"].append(r)
            g["sent"] += r["_sent"]
            g["cap"] += r["_cap"]
            if r["tone"] == "stopped" or (r["tone"] == "warn" and g["tone"] != "stopped"):
                g["tone"] = r["tone"]
    for g in domains.values():
        g["word"] = {"stopped": "Stopped", "warn": "Above limit"}.get(g["tone"], "Healthy")
    return {"rows": rows, "grouped": grouped, "domains": list(domains.values())}


def _email_spam(email: dict) -> dict:
    spam = email.get("spam") or {}
    rows = []
    for c in spam.get("checks") or []:
        tone = c.get("tone") if c.get("tone") in CHECK_ORDER else "quiet"
        word = CHECK_WORDS.get(tone) or ("No data" if c.get("key") == "complaints" else "No limit")
        value = re.sub(r"\d{4,}", lambda m: f"{int(m.group()):,}", str(c.get("value") or "No data"))
        if c.get("rate") is not None and c.get("key") != "complaints":
            value = f"{value} ({_rate(c['rate'])})"
        limit = c.get("limit")
        rows.append(
            {
                "label": c.get("label"),
                "value": value,
                "tone": "behind" if tone == "behind" else tone,
                "word": word,
                "tip": f"Limit {_rate(limit)}." if isinstance(limit, int | float) else "",
                "_order": CHECK_ORDER[tone],
            }
        )
    rows.sort(key=lambda r: r["_order"])
    risk = spam.get("risk")
    tone, word = {"low": ("good", "Low risk"), "watch": ("warn", "Watch"), "high": ("behind", "High risk")}.get(risk, ("quiet", "No data"))
    return {"rows": rows, "risk_tone": tone, "risk_word": word}


def _email_linkedin(email: dict) -> dict:
    li = ((email.get("linkedin") or {}).get("last30")) or {}
    conn, inm = li.get("connections") or {}, li.get("inmails") or {}
    return {
        "figs": [
            {"num": _n(li.get("people")), "label": "People reached", "tip": "People who got a LinkedIn first touch in the last 30 days."},
            {"num": f"{_n(li.get('replies'))}", "label": "Replies", "tip": f"Reply rate {_rate(li.get('replyRate'))}. A reply counts once for the person."},
            {"num": f"{_n(conn.get('accepted'))} of {_n(conn.get('sent'))}", "label": "Connections accepted", "tip": f"Acceptance rate {_rate(conn.get('rate'))}."},
            {"num": f"{_n(inm.get('replied'))} of {_n(inm.get('sent'))}", "label": "InMails replied", "tip": f"Reply rate {_rate(inm.get('rate'))}."},
        ],
        "detail": li,
        "versions": ((email.get("linkedin") or {}).get("versions")) or {},
    }


def _email_replies(email: dict, now: dt.datetime) -> dict:
    block = email.get("replies") or {}
    rows = []
    for r in block.get("rows") or []:
        when = parse_datetime(str(r.get("receivedAt") or ""))
        tone, word = JUDGEMENT_WORDS.get(r.get("judgement"), ("quiet", "No decision"))
        type_tone = {"interested": "good", "declined": "stopped"}.get(r.get("judgement"), "plain")
        contact = r.get("person") or ""
        sender = r.get("sender") or ""
        # With a stored sender, the sender is the main name and the contact emailed is the muted second line when it differs.
        main = sender or contact
        second = contact if sender and contact and sender.strip().lower() != contact.strip().lower() else ""
        rows.append(
            {
                "id": r.get("id"),
                "firm": r.get("firm") or "",
                "person": main,
                "second": second,
                "contact": contact,
                "contact_email": r.get("contactEmail") or "",
                "contact_basis": r.get("contactBasis") or "",
                "rel": age_short(max(now - when, dt.timedelta(0))) if when else "",
                "when": _clock(r.get("receivedAt")),
                "channel": "LinkedIn" if r.get("channel") == "linkedin" else "Email",
                "type": r.get("type") or "Replied",
                "type_tone": type_tone,
                "judgement": word,
                "judgement_tone": tone,
                "from_person": bool(r.get("fromPerson")),
                "needs": bool(r.get("needsResponse")) and bool(r.get("fromPerson")),
                "summary": r.get("summary") or "",
            }
        )
    people = [r for r in rows if r["from_person"]]
    needs = [r for r in rows if r["needs"]]
    sender_stored = bool(block.get("senderStored")) or any(r.get("sender") for r in block.get("rows") or [])
    return {
        "rows": rows,
        "counts": {"people": len(people), "all": len(rows), "needs": len(needs)},
        "default": "needs" if needs else "people",
        "sender_stored": sender_stored,
        "person_header": "Replied from" if sender_stored else "Contact emailed",
        "person_note": ""
        if sender_stored
        else "The outreach database does not store who sent a reply. This is the contact the engine emailed.",
    }


def _email_tiles(email: dict) -> list[dict]:
    sent_today, month = email.get("sentToday") or {}, email.get("month") or {}
    replies, bounce, buyers = email.get("replies") or {}, email.get("bounce") or {}, email.get("buyers") or {}
    month_cmp = _compare(_n(month.get("sent")), _n(month.get("lastSent")), "last month") if month.get("lastSent") is not None else {"dir": "none", "text": "No comparison"}
    return [
        {"key": "sent_today", "label": "Sent today", "value": _n(sent_today.get("value")), "compare": {"dir": "none", "text": f"of {_n(sent_today.get('cap'))} daily cap"}, "help": "Emails sent today from the sending addresses, against the total of their daily caps."},
        {"key": "sent_month", "label": "Sent this month", "value": _n(month.get("sent")), "compare": month_cmp, "help": "Emails sent this month from the sending addresses. The comparison is last month in full."},
        {"key": "replies", "label": "Replies from a person", "value": _n(replies.get("fromPeople")), "compare": {"dir": "none", "text": f"{_rate(replies.get('rate'))} reply rate"}, "help": f"All time. The reply rate is the firms that replied, {_n(replies.get('repliedFirms'))}, out of the people contacted, {_n(replies.get('contacted'))}. Automatic replies do not count."},
        {"key": "bounce", "label": "Bounce rate", "value": _rate(bounce.get("rate")), "compare": {"dir": "none", "text": f"limit {_rate(bounce.get('limit'))}"}, "help": f"Emails that bounced over 30 days: {_n(bounce.get('bounced'))} of {_n(bounce.get('sent'))}, follow-ups included."},
        {"key": "buyers", "label": "Buyers found", "value": _n(buyers.get("month")), "compare": {"dir": "none", "text": f"of {_n(buyers.get('target'))} this month"}, "help": "A buyer counts once a named person at a target firm has a verified email address."},
    ]


def _email_more(email: dict, today: dt.date) -> dict:
    """The detail that the engine's own dashboard showed and the default view leaves collapsed."""
    totals, buyers, queue = email.get("totals") or {}, email.get("buyers") or {}, email.get("queue") or {}
    alloc = email.get("allocation") or {}
    days = [
        {"label": _day(d.get("day"), today), "n": d.get("leads") or 0}
        for d in email.get("daily") or []
    ]
    peak = max([d["n"] for d in days] or [0])
    for d in days:
        d["height"] = round(d["n"] / peak * 100, 1) if peak else 0
    return {
        "totals": totals,
        "buyers": buyers,
        "queue": queue,
        "alloc": alloc,
        "alloc_day": _day(alloc.get("date"), today) if alloc else "",
        "checks": sorted(email.get("checks") or [], key=lambda c: {False: 0, None: 1}.get(c.get("ok"), 2)),
        "problems": sum(1 for c in email.get("checks") or [] if c.get("ok") is False),
        "unchecked": sum(1 for c in email.get("checks") or [] if c.get("ok") is None),
        "buyer_days": days,
        "declines": [{"firm": d.get("firm"), "when": _clock(d.get("at")), "how": d.get("how")} for d in email.get("declines") or []],
        "stops": [{"label": STOP_WORDS.get(s.get("reason"), s.get("reason")), "n": s.get("n")} for s in email.get("stops") or []],
        "recent": [{"when": _clock(m.get("sentAt")), "person": m.get("person"), "firm": m.get("firm"), "what": m.get("what")} for m in email.get("recent") or []],
        "next_day": _day(queue.get("nextDay"), today) if queue.get("nextDay") else "",
        "week": totals.get("week") or {},
        "today": totals.get("today") or {},
    }


STOP_WORDS = {
    "Hard bounce": "Address bounced",
    "Unreachable": "Address cannot receive email",
    "Unsubscribe": "Unsubscribed",
    "Departed": "Left the firm",
}


def _email(payload: dict, today: dt.date, now: dt.datetime) -> dict:
    """The Email tab's view model. `ready` is false when the snapshot has no email section or the Mac could not read it."""
    email = payload.get("email")
    if not isinstance(email, dict):
        return {"ready": False, "reason": "The Mac has not sent email figures yet."}
    if email.get("error"):
        return {"ready": False, "reason": str(email["error"])}
    engine = email.get("engine") or {}
    tone, word = ENGINE_WORDS.get(engine.get("state"), ("quiet", "No data"))
    return {
        "ready": True,
        "engine": {"tone": tone, "word": word, "reason": engine.get("reason") or "", "since": _clock(engine.get("since")), "state": engine.get("state")},
        "tiles": _email_tiles(email),
        "groups": _email_groups(email),
        "follow_up_totals": _email_follow_up_totals(email),
        "target_text": _rate((email.get("targets") or {}).get("replyRate")),
        "days": _email_days(email, today),
        "addresses": _email_addresses(email),
        "spam": _email_spam(email),
        "linkedin": _email_linkedin(email),
        "replies": _email_replies(email, now),
        "more": _email_more(email, today),
        "gaps": email.get("gaps") or [],
    }


def page_context(workspace, now: dt.datetime | None = None) -> dict:
    """Everything the page and its live poll show. Without a snapshot the page says so and still shows Content."""
    now = now or timezone.now()
    snap = latest(workspace)
    ctx: dict = {
        "workspace": workspace,
        "snapshot": snap,
        "content": content(workspace, now),
        "content_card": None,
        "stale_chip_limit": int(STALE_CHIP_AFTER.total_seconds() // 60),
        "stale_limit": int(STALE_AFTER.total_seconds() // 60),
    }
    ctx["content_card"] = _content_card(ctx["content"])
    if snap is None:
        ctx["token"] = _token(None, False, ctx["content"], _requests_signature(workspace, now))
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
            "age_short": age_short(age),
            "stale": stale,
            "stale_sections": _freshness(payload),
            "attention": payload.get("needsAttention") or {},
            "goals": _goals(payload, workspace, snap, now),
            "funnel": _funnel(payload),
            "prospects": _prospects(payload, today, workspace, snap, now),
            "stall_reasons": STALL_REASONS,
            "tests": _tests(payload, today, workspace, snap, now),
            "chip_stale": age > STALE_CHIP_AFTER,
            "section_state": {k: (payload.get("freshness") or {}).get(k) or {} for k in (*SECTION_NAMES, "email")},
        }
    )
    ctx["email"] = _email(payload, today, now)
    ctx["funds"] = control_funds.present(payload.get("funds"))
    if ctx["funds"] and not ctx["funds"].get("error"):
        watch = payload["funds"].get("watch")
        if isinstance(watch, dict):
            ctx["funds"]["last_check"] = _clock(watch.get("lastCheckAt"))
        results = payload["funds"].get("results")
        coverage = results.get("coverage") if isinstance(results, dict) else None
        if isinstance(coverage, dict):
            ctx["funds"]["last_sync"] = _clock(coverage.get("lastOutcomeSync"))
    ctx["alerts"] = _alerts(ctx["attention"])
    ctx["tiles"] = _tiles(ctx["goals"], ctx["funnel"], ctx["prospects"])
    ctx["funnel_card"] = _funnel_card(ctx["funnel"])
    for slot in ("proposed", "running"):
        if ctx["tests"][slot]:
            ctx["tests"][slot]["graph"] = _test_card_slot(ctx["tests"][slot], today)
    ctx["tests"]["next_review"] = _next_review(payload.get("tests") or {})
    ctx["tests"]["decision_rows"] = _decision_rows(ctx["tests"]["decisions"])
    ctx["token"] = _token(snap, stale, ctx["content"], _requests_signature(workspace, now))
    return ctx


def _token(snap, stale: bool, content_counts: dict, requests: list) -> str:
    raw = json.dumps([snap.state_token if snap else "", stale, content_counts, requests], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def state_token(workspace, now: dt.datetime | None = None) -> str:
    """A short string that changes when a new snapshot arrives, when the snapshot turns stale, when Content changes, or when a stall request is stored or answered."""
    now = now or timezone.now()
    snap = latest(workspace)
    stale = bool(snap and now - snap.as_of > STALE_AFTER)
    return _token(snap, stale, content(workspace, now), _requests_signature(workspace, now))
