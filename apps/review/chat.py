"""The workspace chat: one chat on every hub page that runs the whole hub.

The owner writes what they want in plain English. The message is stored and
queued. The worker on the owner's Mac claims it, reads the calendar, and calls
the actions in this module through ``/api/v1/review/chat/`` as the person who
sent the message:

* ``move_post`` puts a post at another time, scheduled or not.
* ``revise_post`` sends a change to the post's own review chat, so the agent
  that made it rewrites it. A scheduled post goes back to review first.
* ``approve_post`` approves a post and schedules it: at the time set for it, or
  in the next open slot (``posting_days.next_open_slot``).
* ``remove_post`` takes a post off the calendar and moves it to Rejected.
* New posts arrive through ``POST /api/v1/review/items`` like any producer's.

The worker then completes the request with a reply. Later messages about the
same request, such as "the new post is ready", go in with ``agent_message``.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from apps.approvals import services as approvals
from apps.calendar.models import PostingSlot, QueueEntry
from apps.common.templatetags.common_extras import clock_12h
from apps.composer.models import PlatformPost, Post
from apps.composer.services import sync_post_scheduled_at
from apps.members.models import WorkspaceMembership

from . import posting_days, services
from .models import ReviewItem, RevisionRequest, WorkspaceChatMessage, WorkspaceChatRequest
from .services import MINIMUM_SCHEDULE_LEAD, ReviewError

HISTORY_LIMIT = 40
DEFAULT_CLAIM_SECONDS = 30 * 60
MAX_CLAIM_SECONDS = 2 * 60 * 60
# A request can act for this long after it was sent: long enough for a new post
# to be written and submitted, short enough that an old message can't be replayed.
ACTION_WINDOW = dt.timedelta(hours=12)

# Statuses a move, an edit, or a removal can't touch: the post is out or going out.
POSTED_STATUSES = frozenset({"publishing", "published"})


# ---------------------------------------------------------------------------
# Messages and the queue
# ---------------------------------------------------------------------------


def history(workspace, limit=HISTORY_LIMIT):
    """The latest *limit* messages, oldest first."""
    rows = list(
        WorkspaceChatMessage.objects.filter(workspace=workspace)
        .select_related("author", "request")
        .order_by("-created_at", "-id")[:limit]
    )
    rows.reverse()
    return rows


def open_request(workspace):
    return (
        WorkspaceChatRequest.objects.filter(workspace=workspace, status__in=WorkspaceChatRequest.OPEN_STATUSES)
        .order_by("created_at")
        .first()
    )


def state_token(workspace) -> str:
    """A short string that changes whenever the chat panel needs new content."""
    messages = WorkspaceChatMessage.objects.filter(workspace=workspace).aggregate(n=Max("created_at"))["n"]
    count = WorkspaceChatMessage.objects.filter(workspace=workspace).count()
    pending = ",".join(
        sorted(
            f"{r.id}:{r.status}"
            for r in WorkspaceChatRequest.objects.filter(
                workspace=workspace, status__in=WorkspaceChatRequest.OPEN_STATUSES
            )
        )
    )
    raw = f"{messages.isoformat() if messages else ''}|{count}|{pending}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def last_change_id(workspace) -> str:
    """The ID of the latest agent message that changed posts, or an empty string."""
    latest = (
        WorkspaceChatMessage.objects.filter(workspace=workspace, changed=True)
        .order_by("-created_at", "-id")
        .values_list("id", flat=True)
        .first()
    )
    return str(latest) if latest else ""


def send(workspace, user, body: str, page_path: str = "") -> WorkspaceChatRequest:
    """Store the owner's message and queue it for the worker on the Mac."""
    body = (body or "").strip()
    if not body:
        raise ReviewError("Write a message before sending it.")
    if len(body) > 20000:
        raise ReviewError("The message is longer than 20,000 characters. Split it into two messages.")
    with transaction.atomic():
        request = WorkspaceChatRequest.objects.create(
            workspace=workspace, body=body, page_path=(page_path or "")[:1024], created_by=user
        )
        WorkspaceChatMessage.objects.create(
            workspace=workspace, role=WorkspaceChatMessage.Role.USER, author=user, body=body, request=request
        )
    return request


def claim_next(workspace, claim_seconds=None):
    """Claim the oldest queued message, or an expired claim. Returns the request or ``None``."""
    seconds = max(60, min(int(claim_seconds or DEFAULT_CLAIM_SECONDS), MAX_CLAIM_SECONDS))
    now = timezone.now()
    qs = WorkspaceChatRequest.objects.filter(workspace=workspace).filter(
        Q(status=WorkspaceChatRequest.Status.QUEUED)
        | Q(status=WorkspaceChatRequest.Status.CLAIMED, claim_expires_at__lt=now)
    )
    with transaction.atomic():
        request = qs.select_for_update(skip_locked=True).order_by("created_at", "id").first()
        if request is None:
            return None
        request.status = WorkspaceChatRequest.Status.CLAIMED
        request.claim_token = uuid.uuid4()
        request.claimed_at = now
        request.claim_expires_at = now + dt.timedelta(seconds=seconds)
        request.claim_count += 1
        request.save(
            update_fields=["status", "claim_token", "claimed_at", "claim_expires_at", "claim_count", "updated_at"]
        )
    if request.idea_id:
        # The request writes an idea's LinkedIn post: the card shows it being written (EXE-282).
        from . import ideas

        ideas.request_claimed(request)
    return request


def _locked(workspace, request_id, claim_token, finished_status):
    request = WorkspaceChatRequest.objects.select_for_update().filter(id=request_id, workspace=workspace).first()
    if request is None:
        raise ReviewError("Chat request not found.", status=404)
    if request.claim_token is not None and str(request.claim_token) == str(claim_token):
        if request.status == finished_status:
            return request, True
        if request.status == WorkspaceChatRequest.Status.CLAIMED:
            return request, False
    raise ReviewError("This claim is no longer yours. Claim the next request again.", status=409)


def agent_message(workspace, body: str, *, request=None, changed=False) -> WorkspaceChatMessage:
    body = (body or "").strip()
    if not body:
        raise ReviewError("Write a message before sending it.")
    return WorkspaceChatMessage.objects.create(
        workspace=workspace,
        role=WorkspaceChatMessage.Role.AGENT,
        body=body,
        request=request,
        changed=bool(changed),
    )


def complete(workspace, request_id, claim_token, reply: str, *, changed=False):
    """Post the agent's reply and close the request."""
    reply = (reply or "").strip()
    if not reply:
        raise ReviewError("Send a reply that says what happened.")
    with transaction.atomic():
        request, replay = _locked(workspace, request_id, claim_token, WorkspaceChatRequest.Status.DONE)
        if replay:
            return request
        agent_message(workspace, reply, request=request, changed=changed)
        request.status = WorkspaceChatRequest.Status.DONE
        request.completed_at = timezone.now()
        request.save(update_fields=["status", "completed_at", "updated_at"])
    return request


def fail(workspace, request_id, claim_token, reason: str):
    """Say in the chat that the request couldn't be handled, and close it."""
    reason = (reason or "").strip()
    if not reason:
        raise ReviewError("Say in plain English why the request couldn't be handled.")
    with transaction.atomic():
        request, replay = _locked(workspace, request_id, claim_token, WorkspaceChatRequest.Status.FAILED)
        if replay:
            return request
        agent_message(workspace, f"I couldn't do that: {reason}", request=request)
        request.status = WorkspaceChatRequest.Status.FAILED
        request.failure_reason = reason
        request.completed_at = timezone.now()
        request.save(update_fields=["status", "failure_reason", "completed_at", "updated_at"])
    if request.idea_id:
        # The card shows the reason beside the LinkedIn post, with "Try again" (EXE-282).
        from . import ideas

        ideas.request_failed(request, reason)
    return request


def acting_request(workspace, request_id, *, now=None):
    """The chat request an action is for, with its sender's permissions. Returns ``(request, user, perms)``.

    Every action runs as the person who sent the message, with that person's
    permissions in the workspace, and only within ``ACTION_WINDOW`` of sending.
    """
    request = (
        WorkspaceChatRequest.objects.select_related("created_by").filter(id=request_id, workspace=workspace).first()
    )
    if request is None:
        raise ReviewError("Chat request not found.", status=404)
    now = now or timezone.now()
    if now - request.created_at > ACTION_WINDOW:
        raise ReviewError("That chat message is more than 12 hours old, so it can't change posts.", status=409)
    user = request.created_by
    membership = (
        WorkspaceMembership.objects.filter(user=user, workspace=workspace).select_related("custom_role").first()
        if user
        else None
    )
    if membership is None:
        raise ReviewError("The person who sent that message isn't a member of this workspace.", status=403)
    perms = membership.effective_permissions
    if not perms.get("approve_posts", False):
        raise ReviewError("The person who sent that message can't change posts in this workspace.", status=403)
    return request, user, perms


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------


def _name(pp) -> str:
    return pp.social_account.account_name or pp.social_account.get_platform_display()


def _local(workspace, value) -> str:
    """For example "Tue 9 Dec at 12:15 p.m. EST", in the workspace time zone."""
    local = value.astimezone(ZoneInfo(workspace.effective_timezone or "UTC"))
    return f"{local:%a %-d %b} at {clock_12h(local.hour, local.minute)} {local:%Z}"


def _lock_post(post) -> Post:
    return Post.objects.select_for_update().get(id=post.id)


def _platform_posts(post):
    return list(post.platform_posts.select_related("social_account").order_by("created_at"))


def _refresh_proposed(post):
    """Show an unscheduled post at the earliest time set for it, or at no time."""
    sync_post_scheduled_at(post)
    post.refresh_from_db()
    if post.scheduled_at is not None:
        return
    planned = [pp.planned_at for pp in post.platform_posts.all() if pp.planned_at]
    proposed = min(planned) if planned else None
    if post.proposed_publish_at != proposed:
        post.proposed_publish_at = proposed
        post.save(update_fields=["proposed_publish_at", "updated_at"])


def move_post(post, at: dt.datetime, *, now=None) -> str:
    """Put *post* at *at*. A scheduled version moves its publish time; any other version holds *at*.

    A post in review holds the time until approval, which schedules it then.
    """
    if at is None or at.tzinfo is None:
        raise ReviewError("Give the new time with its time zone.")
    now = now or timezone.now()
    if at <= now:
        raise ReviewError("The new time is in the past. Pick a time that hasn't happened yet.")
    workspace = post.workspace
    with transaction.atomic():
        post = _lock_post(post)
        pps = _platform_posts(post)
        if not pps:
            raise ReviewError("This post has no platform versions to move.")
        posting_days.lock_posting_days(pp.social_account_id for pp in pps)
        posted = [pp for pp in pps if pp.status in POSTED_STATUSES]
        if len(posted) == len(pps):
            raise ReviewError("This post is already published, so it can't move.", status=409)
        for pp in pps:
            if pp.status in POSTED_STATUSES:
                continue
            fields = ["updated_at"]
            if pp.status == "scheduled" or pp.scheduled_at is not None:
                if pp.status == "scheduled" and at - now < MINIMUM_SCHEDULE_LEAD:
                    raise ReviewError(
                        "A scheduled post needs at least 10 minutes' notice. Pick a later time.", status=409
                    )
                pp.scheduled_at = at
                fields.append("scheduled_at")
                QueueEntry.objects.filter(post=post, queue__social_account=pp.social_account).update(
                    assigned_slot_datetime=at
                )
            pp.planned_at = at
            fields.append("planned_at")
            pp.save(update_fields=fields)
        _refresh_proposed(post)
    moved = f"Moved to {_local(workspace, at)}."
    if posted:
        moved += f" {', '.join(_name(pp) for pp in posted)} already published and stayed where it was."
    return moved


def _close_open_revisions(post, reason):
    RevisionRequest.objects.filter(post=post, status__in=RevisionRequest.OPEN_STATUSES).update(
        status=RevisionRequest.Status.FAILED, failure_reason=reason, completed_at=timezone.now()
    )


def _step(pp, status):
    pp.transition_to(status)
    if status == "draft":
        pp.scheduled_at = None
    pp.save(update_fields=[*PlatformPost.TRANSITION_FIELDS, "scheduled_at", "updated_at"])


# The shortest path from each status to Ready for review.
_TO_REVIEW = {
    "scheduled": ["draft", "pending_review"],
    "failed": ["draft", "pending_review"],
    "approved": ["pending_review"],
    "draft": ["pending_review"],
    "rejected": ["pending_review"],
    "changes_requested": ["pending_review"],
    "on_hold": ["changes_requested", "pending_review"],
}


def _back_to_review(pp):
    """Move *pp* to Ready for review. A scheduled time becomes the time set for it, which approval uses."""
    if pp.status in ("pending_review", "pending_client"):
        return
    if pp.scheduled_at and not pp.planned_at:
        pp.planned_at = pp.scheduled_at
        pp.save(update_fields=["planned_at", "updated_at"])
    for status in _TO_REVIEW.get(pp.status, []):
        _step(pp, status)


def remove_post(post, *, user, reason: str) -> str:
    """Take *post* off the calendar: unschedule it and move it to Rejected. It isn't deleted."""
    reason = (reason or "").strip() or "Removed from the workspace chat."
    with transaction.atomic():
        post = _lock_post(post)
        pps = _platform_posts(post)
        posted = [pp for pp in pps if pp.status in POSTED_STATUSES]
        if len(posted) == len(pps):
            raise ReviewError("This post is already published, so it can't be removed here.", status=409)
        _close_open_revisions(post, "The post was removed from the calendar.")
        for pp in pps:
            if pp.status in POSTED_STATUSES or pp.status == "rejected":
                continue
            _back_to_review(pp)
            approvals.reject_post(pp, user, post.workspace, reason)
        sync_post_scheduled_at(post)
        post.refresh_from_db()
        if post.proposed_publish_at is not None:
            post.proposed_publish_at = None
            post.save(update_fields=["proposed_publish_at", "updated_at"])
    return "Removed from the calendar. It's in the Rejected column if you want it back."


def revise_post(post, *, user, body: str):
    """Send a change to the post's own review chat. Returns ``(revision, note)``.

    The agent that made the post on the Mac makes the change, as if the owner
    typed it on the post's page. A scheduled or approved post goes back to
    review first, so it publishes only after the owner approves the new text.
    """
    if not ReviewItem.objects.filter(post=post).exists():
        raise ReviewError(
            "This post wasn't made by an agent on the Mac, so the chat can't rewrite it. Edit its text on the post's page.",
            status=409,
        )
    note = ""
    with transaction.atomic():
        post = _lock_post(post)
        pps = _platform_posts(post)
        if all(pp.status in POSTED_STATUSES for pp in pps):
            raise ReviewError("This post is already published, so it can't change.", status=409)
        reopened = []
        for pp in pps:
            if pp.status in POSTED_STATUSES:
                continue
            if pp.status in ("scheduled", "approved", "failed", "draft", "rejected", "on_hold"):
                if pp.status in ("scheduled", "approved"):
                    reopened.append(pp)
                _back_to_review(pp)
        if reopened:
            sync_post_scheduled_at(post)
            _refresh_proposed(post)
            note = "It was scheduled, so it's back in review. Schedule it again when the change is done."
        revision = services.queue_revision(post, user, body)
    return revision, note


def approve_post(post, *, user, perms) -> list[str]:
    """Schedule the versions waiting for review at the default: their set time, or the next open slot."""
    return services.approve_and_schedule(post, user, can_schedule=perms.get("publish_directly", False))


def schedule_post(post, *, user, perms, at: dt.datetime | None = None) -> list[str]:
    """Schedule *post* as the Schedule button does: at the default, or at *at*.

    The chat confirms a day another post holds: the owner named the time. The
    outcome lines say which other post is on that day.
    """
    return services.schedule_post(
        post, user, at=at, confirm_taken=True, can_schedule=perms.get("publish_directly", False)
    )


def unschedule_post(post, *, user) -> str:
    """Take *post* off the schedule and back to review, as the Unschedule button does."""
    return services.unschedule_post(post, user)


# ---------------------------------------------------------------------------
# The calendar the agent reads
# ---------------------------------------------------------------------------


def _iso(value):
    return value.isoformat() if value else None


def calendar(workspace, *, allowed_account_ids, start: dt.datetime, end: dt.datetime) -> dict:
    """Every post with a time between *start* and *end*, every post waiting in review, and the posting slots.

    ``next_open_slots`` gives, for each LinkedIn account the key can act on, the
    slot a post with no set time goes into if it is approved now. It holds nothing.
    """
    from django.urls import reverse

    from apps.social_accounts.models import SocialAccount

    open_states = {"pending_review", "pending_client", "changes_requested", "approved", "on_hold"}
    in_range = (
        Q(platform_posts__scheduled_at__gte=start, platform_posts__scheduled_at__lt=end)
        | Q(platform_posts__planned_at__gte=start, platform_posts__planned_at__lt=end)
        | Q(platform_posts__published_at__gte=start, platform_posts__published_at__lt=end)
        | Q(platform_posts__status__in=open_states)
        | Q(platform_posts__status="draft", review_item__isnull=False)
    )
    posts = (
        services.annotate_board(Post.objects.filter(workspace=workspace).filter(in_range).distinct())
        .select_related("review_item")
        .prefetch_related("platform_posts__social_account")
        .order_by("created_at")
    )
    allowed = {str(i) for i in allowed_account_ids}
    tz = ZoneInfo(workspace.effective_timezone or "UTC")
    out = []
    for post in posts:
        pps = sorted(post.platform_posts.all(), key=lambda pp: pp.created_at)
        item = getattr(post, "review_item", None)
        slot = services.slot_for(post)
        out.append(
            {
                "id": str(post.id),
                "title": post.title or post.caption_snippet or "Untitled",
                "caption": (post.caption or "")[:600],
                "column": services.BOARD_LABELS[
                    services.board_column([pp.status for pp in pps], post.open_revision_count)
                ],
                "slot": _iso(slot),
                "slot_local": slot.astimezone(tz).strftime("%a %-d %b %Y %H:%M %Z") if slot else None,
                "producer": item.producer if item else None,
                "source_id": item.source_id if item else None,
                "made_by_agent": item is not None,
                "can_act": bool(pps) and all(str(pp.social_account_id) in allowed for pp in pps),
                "open_revisions": post.open_revision_count,
                "url": reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": post.id}),
                "platform_versions": [
                    {
                        "id": str(pp.id),
                        "platform": pp.social_account.platform,
                        "account_name": pp.social_account.account_name,
                        "status": pp.status,
                        "planned_at": _iso(pp.planned_at),
                        "scheduled_at": _iso(pp.scheduled_at),
                        "published_at": _iso(pp.published_at),
                    }
                    for pp in pps
                ],
            }
        )
    out.sort(key=lambda p: (p["slot"] is None, p["slot"] or ""))
    slots = [
        {
            "account_name": s.social_account.account_name,
            "platform": s.social_account.platform,
            "day": s.get_day_of_week_display(),
            "time": s.time.strftime("%H:%M"),
        }
        for s in PostingSlot.objects.filter(social_account__workspace=workspace, is_active=True)
        .select_related("social_account")
        .order_by("day_of_week", "time")
    ]
    now = timezone.now()
    days = []
    for slot_at in posting_days.coming_days(now=now):
        day = slot_at.astimezone(posting_days.POSTING_ZONE).date()
        same_day = [
            p
            for p in out
            if p["slot"]
            and p["column"] != services.BOARD_LABELS["rejected"]
            and dt.datetime.fromisoformat(p["slot"]).astimezone(posting_days.POSTING_ZONE).date() == day
        ]
        days.append(
            {
                "date": day.isoformat(),
                "slot": _iso(slot_at),
                "slot_local": posting_days.when_label(slot_at),
                "in_slot": [
                    {"id": p["id"], "title": p["title"], "column": p["column"]}
                    for p in same_day
                    if dt.datetime.fromisoformat(p["slot"]) == slot_at
                ],
                "other_posts_that_day": [
                    {"id": p["id"], "title": p["title"], "slot_local": p["slot_local"]}
                    for p in same_day
                    if dt.datetime.fromisoformat(p["slot"]) != slot_at
                ],
            }
        )
    next_open = []
    for account in SocialAccount.objects.filter(
        workspace=workspace, id__in=list(allowed_account_ids), platform__in=posting_days.SLOTTED_PLATFORMS
    ).order_by("platform", "account_name"):
        slot = posting_days.next_open_slot(account, now=now)
        next_open.append(
            {
                "account_id": str(account.id),
                "account_name": account.account_name,
                "platform": account.platform,
                "at": _iso(slot.at) if slot else None,
                "late": bool(slot and slot.late),
                "label": posting_days.slot_label(slot, workspace.effective_timezone) if slot else None,
            }
        )
    return {
        "timezone": workspace.effective_timezone or "UTC",
        "now": _iso(timezone.now()),
        "now_local": timezone.now().astimezone(tz).strftime("%a %-d %b %Y %H:%M %Z"),
        "from": _iso(start),
        "to": _iso(end),
        "posts": out,
        "posting_slots": slots,
        # The coming posting days, Monday to Friday at 12:15 p.m. New York time with federal holidays left out,
        # and the posts on each. The hub is the only place that computes them.
        "posting_days": days,
        "next_open_slots": next_open,
    }
