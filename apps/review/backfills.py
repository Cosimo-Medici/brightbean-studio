"""Clear the posting times the writer gave posts before approval set them (7 December 2026).

Until then, the writer on the Mac gave every finished post the first empty
12:15 slot as ``planned_at``, and the weekly batch gave each post a weekday.
Approval scheduled the post there. Approval now picks the next open slot
itself, so an automatic time on a post waiting for approval holds a day for
no reason. This clears it, and keeps every time Eliot set.

Each version waiting for approval with a ``planned_at`` falls in one of three groups:

* ``clear``: the time came from the writer or the batch, and nobody changed it.
* ``keep``: someone set the time: Eliot named it in the chat request that
  created the post, moved the post in the chat, or the time differs from the
  one the producer last sent (a calendar drag or a chat move).
* ``unclassified``: the records can't tell. The version stays as it is.

``named`` and ``auto`` source IDs override the records, for the cases the
report lists as unclassified.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone

from apps.composer.models import PlatformPost, Post

from .models import ReviewItem, WorkspaceChatRequest
from .posting_days import WAITING_STATUSES, takes_open_slot

CANDIDATE_STATUSES = WAITING_STATUSES | {"rejected"}


@dataclass
class Row:
    action: str  # clear, keep, or unclassified
    reason: str
    platform_post: PlatformPost
    source_id: str = ""
    chat_message: str = ""


def _snapshot_time(version, account_id):
    if version is None:
        return None, False
    for entry in version.snapshot.get("platform_posts", []):
        if entry.get("social_account_id") == str(account_id):
            return entry.get("planned_at"), True
    return None, False


def _same_time(iso, value) -> bool:
    return iso is not None and dt.datetime.fromisoformat(iso) == value


def _chat_request(item):
    parts = item.source_id.split(":")
    try:
        request_id = uuid.UUID(parts[1])
    except (IndexError, ValueError):
        return None
    return WorkspaceChatRequest.objects.filter(id=request_id, workspace_id=item.workspace_id).first()


def classify(pp, *, named=frozenset(), auto=frozenset()) -> Row:
    from apps.api_keys.models import ApiKeyAuditLog

    item = ReviewItem.objects.filter(post_id=pp.post_id).first()
    if item is None:
        return Row("unclassified", "not made by a producer, so the time came from the composer or the calendar", pp)
    row = Row("unclassified", "", pp, source_id=item.source_id)
    if not takes_open_slot(pp.social_account):
        row.reason = f"on {pp.social_account.platform}, where approval leaves a version with no time as a draft"
        return row
    if item.source_id in named:
        row.action, row.reason = "keep", "listed as a time Eliot named"
        return row
    if item.source_id in auto:
        row.action, row.reason = "clear", "listed as an automatic time"
        return row
    if ApiKeyAuditLog.objects.filter(action="review.chat.move", target_id=pp.post_id, status_code=200).exists():
        row.action, row.reason = "keep", "moved in the chat"
        return row
    versions = list(pp.post.versions.order_by("version_number"))
    latest_time, latest_has = _snapshot_time(versions[-1] if versions else None, pp.social_account_id)
    if latest_has and not _same_time(latest_time, pp.planned_at):
        row.action, row.reason = "keep", "the time differs from the one the producer sent, so someone moved it"
        return row
    if item.producer != "weekly-posts":
        row.reason = f"made by the {item.producer} producer, which sends only times it is given"
        return row
    if item.source_id.startswith("weekly:"):
        row.action, row.reason = "clear", "the weekly batch gave it a weekday"
        return row
    if item.source_id.startswith("chat:"):
        first_time, first_has = _snapshot_time(versions[0] if versions else None, pp.social_account_id)
        if not first_has:
            row.reason = "its first version has no record for this account"
            return row
        if first_time is None:
            row.action, row.reason = "clear", "the writer gave it the first empty slot when the post was finished"
            return row
        request = _chat_request(item)
        row.chat_message = request.body if request else ""
        row.reason = "the chat request gave it a time, which Eliot named or the chat filled in"
        return row
    row.reason = "a weekly-posts item with an unknown kind of source ID"
    return row


def candidates(workspace_id=None):
    qs = PlatformPost.objects.filter(
        planned_at__isnull=False, scheduled_at__isnull=True, status__in=CANDIDATE_STATUSES
    ).select_related("post", "social_account")
    if workspace_id:
        qs = qs.filter(post__workspace_id=workspace_id)
    return qs.order_by("planned_at", "id")


def clear_automatic_times(*, workspace_id=None, apply=False, named=(), auto=()) -> tuple[list[Row], int]:
    """Classify every candidate version, and with *apply* clear the automatic times.

    Returns every row, and the number of review posts that showed a proposed
    time with no planned time behind it (cleared with *apply*).
    """
    named, auto = frozenset(named), frozenset(auto)
    rows = [classify(pp, named=named, auto=auto) for pp in candidates(workspace_id)]
    if apply:
        with transaction.atomic():
            cleared_posts = set()
            for row in rows:
                if row.action != "clear":
                    continue
                PlatformPost.objects.filter(id=row.platform_post.id).update(planned_at=None)
                cleared_posts.add(row.platform_post.post_id)
            for post in Post.objects.filter(id__in=cleared_posts).select_for_update():
                if post.scheduled_at is not None:
                    continue
                left = [t for t in post.platform_posts.values_list("planned_at", flat=True) if t]
                proposed = min(left) if left else None
                if post.proposed_publish_at != proposed:
                    post.proposed_publish_at = proposed
                    post.save(update_fields=["proposed_publish_at", "updated_at"])
    # Review items that show a proposed time with no planned time behind it.
    stale = Post.objects.filter(
        review_item__isnull=False, scheduled_at__isnull=True, proposed_publish_at__isnull=False
    ).exclude(platform_posts__planned_at__isnull=False)
    if workspace_id:
        stale = stale.filter(workspace_id=workspace_id)
    stale_count = stale.count()
    if apply and stale_count:
        Post.objects.filter(id__in=list(stale.values_list("id", flat=True))).update(
            proposed_publish_at=None, updated_at=timezone.now()
        )
    return rows, stale_count
