"""Review and rework business logic.

The flow for every item: production → review and rework → approval (which
schedules) → posting. Editorial state stays on ``PlatformPost.status`` and the
approval services in ``apps.approvals.services``; this module adds the producer
submit, the revision queue, and the approve-then-schedule step.
"""

from __future__ import annotations

import datetime as dt
import difflib
import hashlib
import re
import uuid
from dataclasses import dataclass, field

from django.db import connection, transaction
from django.db.models import Count, Exists, Max, OuterRef, Q
from django.utils import timezone

from apps.approvals import services as approvals
from apps.approvals.comments import create_comment
from apps.approvals.models import PostComment
from apps.composer.models import PlatformPost, Post, PostMedia
from apps.composer.services import (
    require_publishable,
    save_post_version,
    sync_post_scheduled_at,
    transition_platform_post,
)
from apps.media_library.models import MediaAsset

from .models import FeedbackRule, ReviewItem, RevisionRequest

# Approval leaves a version as a draft when its planned slot is closer than
# this. Same rule as the weekly handoff (``cosimo/content-handoff.mjs``): a
# post scheduled a few minutes out can publish before anyone sees the result.
MINIMUM_SCHEDULE_LEAD = dt.timedelta(minutes=10)

DEFAULT_CLAIM_SECONDS = 30 * 60
MAX_CLAIM_SECONDS = 4 * 60 * 60

# A repeat submit or a revision can't change a version in these states: it is
# committed to the publisher, posted, or waiting on a client decision.
LOCKED_STATUSES = frozenset({"scheduled", "publishing", "published", "failed", "pending_client", "on_hold"})

PRODUCER_EMAIL_DOMAIN = "producers.cosimo.invalid"

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class ReviewError(Exception):
    """A request the review flow refuses. ``status`` maps to an HTTP status code."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------------------
# Producers
# ---------------------------------------------------------------------------


def validate_slug(value: str, what: str) -> str:
    value = (value or "").strip().lower()
    if not _SLUG_RE.match(value):
        raise ReviewError(f"{what} must be 1 to 64 lowercase letters, digits, hyphens, or underscores.")
    return value


def producer_user(workspace, slug: str):
    """Return the hub user that represents producer *slug* in *workspace*, creating it once.

    The user can't sign in (inactive, no usable password) and receives no
    notifications. It exists so threads and version history show the producer
    by name. ``bulk_create`` skips the post-save signal that would otherwise
    provision a personal organization for it.
    """
    from django.db import IntegrityError

    from apps.accounts.models import User

    email = f"{slug}.{workspace.id.hex[:12]}@{PRODUCER_EMAIL_DOMAIN}"
    existing = User.objects.filter(email=email).first()
    if existing:
        return existing
    user = User(email=email, name=slug.replace("-", " ").replace("_", " ").capitalize(), is_active=False)
    user.set_unusable_password()
    try:
        with transaction.atomic():
            User.objects.bulk_create([user])
    except IntegrityError:
        pass
    return User.objects.get(email=email)


def is_producer_user(user) -> bool:
    return bool(user and user.email.endswith("@" + PRODUCER_EMAIL_DOMAIN))


# ---------------------------------------------------------------------------
# Item content
# ---------------------------------------------------------------------------


@dataclass
class PlatformVersionInput:
    account: object  # SocialAccount, already checked against the caller's scope
    caption: str | None = None
    title: str | None = None
    media_ids: list[uuid.UUID] | None = None
    alt_texts: list[str] | None = None
    planned_at: dt.datetime | None = None


@dataclass
class ItemContent:
    title: str | None = None
    platform_versions: list[PlatformVersionInput] = field(default_factory=list)
    sources: list[dict] | None = None
    run_folder: str | None = None
    captions_vtt: str | None = None
    thumbnail_media_id: uuid.UUID | None = None


def _advisory_lock(*parts: str) -> None:
    """Serialize concurrent writers on the same key for the rest of the transaction."""
    digest = hashlib.sha256(":".join(parts).encode()).digest()
    key = int.from_bytes(digest[:8], "big", signed=True)
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [key])


def _resolve_media(workspace, content: ItemContent):
    """Validate media across platform versions. Returns ``(ordered_ids | None, alt_by_id, assets)``.

    The publisher posts one media set per item, so every platform version that
    lists media must list the same assets in the same order.
    """
    lists = [v.media_ids for v in content.platform_versions if v.media_ids is not None]
    ordered = None
    if lists:
        ordered = list(lists[0])
        for other in lists[1:]:
            if list(other) != ordered:
                raise ReviewError(
                    "Every platform version must list the same media in the same order. "
                    "The publisher posts one media set per item."
                )
        if len(set(ordered)) != len(ordered):
            raise ReviewError("A media ID appears twice in one platform version.")
    alt_by_id: dict = {}
    for version in content.platform_versions:
        if version.media_ids is None or not version.alt_texts:
            continue
        if len(version.alt_texts) != len(version.media_ids):
            raise ReviewError("alt_texts must have one entry for each media ID.")
        for media_id, alt in zip(version.media_ids, version.alt_texts, strict=True):
            if alt and not alt_by_id.get(media_id):
                alt_by_id[media_id] = alt
    wanted = set(ordered or [])
    if content.thumbnail_media_id:
        wanted.add(content.thumbnail_media_id)
    assets = {a.id: a for a in MediaAsset.objects.filter(id__in=wanted, workspace=workspace)}
    missing = sorted(str(i) for i in wanted if i not in assets)
    if missing:
        raise ReviewError(f"These media IDs aren't in this workspace: {', '.join(missing)}.")
    return ordered, alt_by_id, assets


def _apply_content(post, item, content: ItemContent, *, allow_new_platforms: bool):
    """Write *content* onto *post* and *item*. The caller holds the transaction and lock."""
    ordered, alt_by_id, assets = _resolve_media(post.workspace, content)
    existing = {pp.social_account_id: pp for pp in post.platform_posts.select_related("social_account")}

    for version in content.platform_versions:
        pp = existing.get(version.account.id)
        if pp is None and not allow_new_platforms:
            raise ReviewError(f"Account {version.account.id} has no platform version on this item.")
        if pp is not None and pp.status in LOCKED_STATUSES:
            raise ReviewError(
                f"The version for {pp.social_account.account_name} is {pp.get_status_display().lower()}, "
                "so it can't be changed.",
                status=409,
            )

    first = content.platform_versions[0] if content.platform_versions else None
    post_fields = []
    if first is not None and first.caption is not None and post.caption != first.caption:
        # The first platform version sets the base caption. A version left out
        # of this payload keeps the caption it shows today.
        sent = {v.account.id for v in content.platform_versions}
        for account_id, pp in existing.items():
            if account_id not in sent and pp.platform_specific_caption is None:
                pp.platform_specific_caption = post.caption
                pp.save(update_fields=["platform_specific_caption", "updated_at"])
        post.caption = first.caption
        post_fields.append("caption")
    if content.title is not None:
        post.title = content.title
        post_fields.append("title")
    elif first is not None and first.title is not None and not post.title:
        post.title = first.title
        post_fields.append("title")

    for version in content.platform_versions:
        pp = existing.get(version.account.id)
        if pp is None:
            pp = PlatformPost(post=post, social_account=version.account, status="draft")
        if version.caption is not None:
            pp.platform_specific_caption = None if version.caption == post.caption else version.caption
        if version.title is not None:
            pp.platform_specific_title = None if version.title == post.title else version.title
        if version.media_ids is not None:
            pp.platform_specific_media = [str(m) for m in version.media_ids]
        if version.planned_at is not None:
            pp.planned_at = version.planned_at
        pp.save()
        existing[version.account.id] = pp

    if ordered is not None:
        post.media_attachments.all().delete()
        PostMedia.objects.bulk_create(
            [
                PostMedia(post=post, media_asset=assets[mid], position=i, alt_text=alt_by_id.get(mid, ""))
                for i, mid in enumerate(ordered)
            ]
        )

    planned = [pp.planned_at for pp in existing.values() if pp.planned_at]
    if planned and post.scheduled_at is None:
        post.proposed_publish_at = min(planned)
        post_fields.append("proposed_publish_at")
    if post_fields:
        post.save(update_fields=[*set(post_fields), "updated_at"])

    item_fields = []
    if content.sources is not None:
        item.sources = content.sources
        item_fields.append("sources")
    if content.run_folder is not None:
        item.run_folder = content.run_folder
        item_fields.append("run_folder")
    if content.captions_vtt is not None:
        item.captions_vtt = content.captions_vtt
        item_fields.append("captions_vtt")
    if content.thumbnail_media_id is not None:
        item.thumbnail = assets[content.thumbnail_media_id]
        item_fields.append("thumbnail")
    if item_fields and not item._state.adding:
        item.save(update_fields=[*item_fields, "updated_at"])


def open_revisions(post):
    return RevisionRequest.objects.filter(post=post, status__in=RevisionRequest.OPEN_STATUSES)


def submit_item(*, workspace, content_type: str, producer: str, source_id: str, content: ItemContent, ready=True):
    """Create or update the item with *source_id* and save a version. Returns ``(post, created, version)``.

    A repeat submit with the same source ID updates the same item; it never
    creates a second copy. With ``ready`` the item moves to Ready for review.
    """
    content_type = validate_slug(content_type, "type")
    producer = validate_slug(producer, "producer")
    source_id = (source_id or "").strip()
    if not source_id or len(source_id) > 255:
        raise ReviewError("source_id is required and must be at most 255 characters.")
    if not content.platform_versions:
        raise ReviewError("Send at least one platform version.")
    for version in content.platform_versions:
        if version.account.workspace_id != workspace.id:
            raise ReviewError("Every account must belong to this workspace.", status=403)

    author = producer_user(workspace, producer)
    with transaction.atomic():
        _advisory_lock("review-item", str(workspace.id), source_id)
        item = ReviewItem.objects.select_related("post").filter(workspace=workspace, source_id=source_id).first()
        created = item is None
        if created:
            post = Post.objects.create(workspace=workspace, author=author)
            item = ReviewItem(workspace=workspace, post=post, source_id=source_id)
        else:
            post = Post.objects.select_for_update().get(id=item.post_id)
        item.content_type = content_type
        item.producer = producer
        item.producer_user = author
        _apply_content(post, item, content, allow_new_platforms=True)
        if created:
            item.save()
        else:
            item.save(update_fields=["content_type", "producer", "producer_user", "updated_at"])
        version = save_post_version(post, author, extra={"source": "producer", "note": "Submitted by the producer."})
        if ready:
            states = (
                {"draft", "rejected"} if open_revisions(post).exists() else {"draft", "rejected", "changes_requested"}
            )
            approvals.submit_for_review(post, author, workspace, from_states=states)
            approvals.resubmit_post(post, author, workspace, from_states={"approved"})
    post.refresh_from_db()
    return post, created, version


# ---------------------------------------------------------------------------
# Feedback and the revision queue
# ---------------------------------------------------------------------------


FEEDBACK_STATES = frozenset({"pending_review", "pending_client", "changes_requested"})


def normalize_target(post, target: dict | None):
    """Validate a target dict. Returns ``(target, platform_post or None)``."""
    target = dict(target or {})
    kind = target.get("kind") or "whole"
    if kind not in RevisionRequest.TargetKind.values:
        raise ReviewError(f"Unknown target kind: {kind}.")
    clean: dict = {"kind": kind}
    platform_post = None
    pp_id = target.get("platform_post_id")
    if pp_id:
        platform_post = post.platform_posts.filter(id=pp_id).select_related("social_account").first()
        if platform_post is None:
            raise ReviewError("That platform version isn't part of this item.")
        clean["platform_post_id"] = str(platform_post.id)
    if kind == "platform" and platform_post is None:
        raise ReviewError("Pick the platform version this feedback is about.")
    if kind == "text":
        excerpt = (target.get("excerpt") or "").strip()
        if not excerpt:
            raise ReviewError("Select the text this feedback is about.")
        clean["excerpt"] = excerpt[:2000]
    if kind in ("image", "page", "video_range") and target.get("media_id"):
        media_id = str(target["media_id"])
        if not post.media_attachments.filter(media_asset_id=media_id).exists():
            raise ReviewError("That media isn't attached to this item.")
        clean["media_id"] = media_id
    if kind == "image" and "media_id" not in clean:
        raise ReviewError("Pick the image this feedback is about.")
    if kind == "page":
        try:
            page = int(target.get("page"))
        except (TypeError, ValueError):
            raise ReviewError("Enter the page number this feedback is about.") from None
        if page < 1:
            raise ReviewError("Page numbers start at 1.")
        clean["page"] = page
    if kind == "video_range":
        try:
            start = float(target.get("start_seconds"))
            end = float(target.get("end_seconds"))
        except (TypeError, ValueError):
            raise ReviewError("Enter the start and end of the video range in seconds.") from None
        if start < 0 or end <= start:
            raise ReviewError("The video range must start at 0 or later and end after it starts.")
        clean["start_seconds"] = start
        clean["end_seconds"] = end
    return clean, platform_post


def queue_revision(post, user, body: str, target: dict | None = None, *, save_as_rule=False):
    """Send targeted feedback: post it in the thread, queue a revision, and move the item to Reworking."""
    body = (body or "").strip()
    if not body:
        raise ReviewError("Write the feedback before sending it.")
    target, platform_post = normalize_target(post, target)
    scope = [platform_post] if platform_post else list(post.platform_posts.all())
    if not any(pp.status in FEEDBACK_STATES for pp in scope):
        raise ReviewError("Feedback can go only to an item that is ready for review or being reworked.", status=409)

    with transaction.atomic():
        comment = create_comment(post, user, body, PostComment.Visibility.INTERNAL)
        revision = RevisionRequest.objects.create(
            post=post,
            platform_post=platform_post,
            target=target,
            body=body,
            comment=comment,
            created_by=user,
        )
        approvals.request_changes(platform_post or post, user, post.workspace, body)
        if save_as_rule:
            item = getattr(post, "review_item", None)
            FeedbackRule.objects.create(
                workspace=post.workspace,
                content_type=item.content_type if item else "",
                producer=item.producer if item else "",
                text=body,
                source_revision=revision,
                created_by=user,
            )
    return revision


def claim_next(*, workspace, allowed_account_ids, producer=None, content_type=None, claim_seconds=None):
    """Claim the oldest queued request, or an expired claim. Returns the request or ``None``.

    ``SKIP LOCKED`` lets two claimers run at once: each gets a different row,
    and neither waits on the other.
    """
    seconds = int(claim_seconds or DEFAULT_CLAIM_SECONDS)
    seconds = max(60, min(seconds, MAX_CLAIM_SECONDS))
    now = timezone.now()
    foreign = PlatformPost.objects.filter(post=OuterRef("post")).exclude(
        social_account_id__in=list(allowed_account_ids)
    )
    qs = (
        RevisionRequest.objects.filter(post__workspace=workspace)
        .filter(
            Q(status=RevisionRequest.Status.QUEUED) | Q(status=RevisionRequest.Status.CLAIMED, claim_expires_at__lt=now)
        )
        .filter(~Exists(foreign))
    )
    if producer:
        qs = qs.filter(post__review_item__producer=producer)
    if content_type:
        qs = qs.filter(post__review_item__content_type=content_type)
    with transaction.atomic():
        revision = qs.select_for_update(skip_locked=True, of=("self",)).order_by("created_at", "id").first()
        if revision is None:
            return None
        revision.status = RevisionRequest.Status.CLAIMED
        revision.claim_token = uuid.uuid4()
        revision.claimed_at = now
        revision.claim_expires_at = now + dt.timedelta(seconds=seconds)
        revision.claim_count += 1
        revision.save(
            update_fields=["status", "claim_token", "claimed_at", "claim_expires_at", "claim_count", "updated_at"]
        )
    return revision


def active_rules(workspace, content_type: str | None, producer: str | None):
    qs = FeedbackRule.objects.filter(workspace=workspace, active=True)
    if content_type is not None:
        qs = qs.filter(Q(content_type="") | Q(content_type=content_type))
    if producer is not None:
        qs = qs.filter(Q(producer="") | Q(producer=producer))
    return qs.order_by("created_at")


def _locked_claim(workspace, revision_id, claim_token, finished_status):
    """Lock the request and check the caller still holds its claim. Returns ``(revision, replay)``."""
    revision = (
        RevisionRequest.objects.select_for_update(of=("self",))
        .select_related("post")
        .filter(id=revision_id, post__workspace=workspace)
        .first()
    )
    if revision is None:
        raise ReviewError("Revision request not found.", status=404)
    if revision.claim_token is not None and str(revision.claim_token) == str(claim_token):
        if revision.status == finished_status:
            return revision, True
        if revision.status == RevisionRequest.Status.CLAIMED:
            return revision, False
    raise ReviewError("This claim is no longer yours. Claim the next request again.", status=409)


def _return_to_review(post, user):
    """Move reworked versions back to Ready for review once no other revision is open."""
    if open_revisions(post).exists():
        return
    approvals.resubmit_post(post, user, post.workspace, from_states={"changes_requested"})


def complete_revision(*, workspace, revision_id, claim_token, reply: str, content: ItemContent):
    """Save the producer's revised content as a version, reply in the thread, and close the request."""
    reply = (reply or "").strip()
    if not reply:
        raise ReviewError("Send a reply that says what changed.")
    with transaction.atomic():
        revision, replay = _locked_claim(workspace, revision_id, claim_token, RevisionRequest.Status.DONE)
        if replay:
            return revision
        post = Post.objects.select_for_update().get(id=revision.post_id)
        item = ReviewItem.objects.filter(post=post).first()
        if item is None:
            raise ReviewError("This item wasn't submitted by a producer.", status=409)
        author = item.producer_user or producer_user(workspace, item.producer)
        _apply_content(post, item, content, allow_new_platforms=False)
        version = save_post_version(
            post,
            author,
            extra={"source": "producer", "revision_request_id": str(revision.id), "note": reply[:500]},
        )
        create_comment(post, author, reply, PostComment.Visibility.INTERNAL, parent_id=revision.comment_id)
        revision.status = RevisionRequest.Status.DONE
        revision.result_version = version
        revision.completed_at = timezone.now()
        revision.save(update_fields=["status", "result_version", "completed_at", "updated_at"])
        _return_to_review(post, author)
    return revision


def fail_revision(*, workspace, revision_id, claim_token, reason: str):
    """Record that the producer couldn't make the change. The previous version stays current."""
    reason = (reason or "").strip()
    if not reason:
        raise ReviewError("Say in plain English why the change couldn't be made.")
    with transaction.atomic():
        revision, replay = _locked_claim(workspace, revision_id, claim_token, RevisionRequest.Status.FAILED)
        if replay:
            return revision
        post = Post.objects.select_for_update().get(id=revision.post_id)
        item = ReviewItem.objects.filter(post=post).first()
        author = (item and item.producer_user) or revision.created_by
        create_comment(
            post,
            author,
            f"Couldn't make this change: {reason}",
            PostComment.Visibility.INTERNAL,
            parent_id=revision.comment_id,
        )
        revision.status = RevisionRequest.Status.FAILED
        revision.failure_reason = reason
        revision.completed_at = timezone.now()
        revision.save(update_fields=["status", "failure_reason", "completed_at", "updated_at"])
        _return_to_review(post, author)
    return revision


def post_reply(post, user, body: str, *, parent_id=None):
    body = (body or "").strip()
    if not body:
        raise ReviewError("Write a message before sending it.")
    return create_comment(post, user, body, PostComment.Visibility.INTERNAL, parent_id=parent_id)


def thread(post):
    return (
        PostComment.objects.filter(post=post, deleted_at__isnull=True)
        .select_related("author")
        .prefetch_related("revision_requests")
        .order_by("created_at")
    )


# ---------------------------------------------------------------------------
# Approval and rejection
# ---------------------------------------------------------------------------


APPROVABLE_STATES = frozenset({"pending_review", "pending_client"})


def _selected(post, platform_post_ids):
    pps = list(post.platform_posts.select_related("social_account").order_by("created_at"))
    if platform_post_ids:
        wanted = {str(i) for i in platform_post_ids}
        pps = [pp for pp in pps if str(pp.id) in wanted]
    return pps


def approve_and_schedule(post, user, *, platform_post_ids=None, can_schedule=True, now=None):
    """Approve the selected platform versions, then schedule each at its planned slot.

    Returns one plain-English line per platform version. A version whose slot
    is missing or less than ten minutes away stays a draft.
    """
    workspace = post.workspace
    targets = [pp for pp in _selected(post, platform_post_ids) if pp.status in APPROVABLE_STATES]
    if not targets:
        raise ReviewError("Nothing selected is waiting for approval.", status=409)
    if open_revisions(post).exists():
        raise ReviewError("A revision is still in progress. Approve the item after it finishes.", status=409)

    now = now or timezone.now()
    outcomes = []
    with transaction.atomic():
        for pp in targets:
            approvals.approve_post(pp, user, workspace)
            pp.refresh_from_db()
            name = pp.social_account.account_name or pp.social_account.platform
            if pp.status != "approved":
                outcomes.append(f"{name}: approved, waiting for the client.")
                continue
            if not can_schedule:
                outcomes.append(f"{name}: approved. You don't have permission to schedule it.")
                continue
            planned = pp.planned_at
            if planned is None or planned - now < MINIMUM_SCHEDULE_LEAD:
                transition_platform_post(pp, "draft")
                why = "has no planned slot" if planned is None else "has a planned slot less than 10 minutes away"
                outcomes.append(f"{name}: approved, but it {why}, so it stays a draft. Pick a time in the composer.")
                continue
            try:
                require_publishable(pp)
            except ValueError as exc:
                outcomes.append(f"{name}: approved, not scheduled. {exc}")
                continue
            pp.transition_to("scheduled")
            pp.scheduled_at = planned
            pp.save(update_fields=[*PlatformPost.TRANSITION_FIELDS, "scheduled_at", "updated_at"])
            local = timezone.localtime(planned)
            outcomes.append(f"{name}: scheduled for {local:%a %-d %b at %H:%M %Z}.")
        sync_post_scheduled_at(post)
    return outcomes


def reject_item(post, user, reason: str, *, platform_post_ids=None):
    reason = (reason or "").strip()
    if not reason:
        raise ReviewError("Give a reason for the rejection.")
    targets = [pp for pp in _selected(post, platform_post_ids) if pp.status in APPROVABLE_STATES]
    if not targets:
        raise ReviewError("Nothing selected is waiting for review.", status=409)
    with transaction.atomic():
        for pp in targets:
            approvals.reject_post(pp, user, post.workspace, reason)
        create_comment(post, user, f"Rejected: {reason}", PostComment.Visibility.INTERNAL)
    return targets


# ---------------------------------------------------------------------------
# Board and item page helpers
# ---------------------------------------------------------------------------


BOARD_COLUMNS = [
    ("production", "In production"),
    ("ready", "Ready for review"),
    ("reworking", "Reworking"),
    ("scheduled", "Scheduled"),
    ("posted", "Posted"),
    ("rejected", "Rejected"),
]
BOARD_LABELS = dict(BOARD_COLUMNS)


def board_column(statuses, open_count=0) -> str:
    statuses = set(statuses)
    if open_count or "changes_requested" in statuses:
        return "reworking"
    if statuses & {"pending_review", "pending_client", "approved", "on_hold"}:
        return "ready"
    if statuses & {"scheduled", "publishing", "failed"}:
        return "scheduled"
    if not statuses or "draft" in statuses:
        return "production"
    if "published" in statuses:
        return "posted"
    return "rejected"


def infer_content_type(post) -> str:
    item = getattr(post, "review_item", None)
    if item is not None:
        return item.content_type
    types = {pm.media_asset.media_type for pm in post.media_attachments.all()}
    if "video" in types:
        return "video"
    if "document" in types:
        return "document"
    if types & {"image", "gif"}:
        return "image_post"
    return "text_post"


def annotate_board(qs):
    return qs.annotate(
        open_revision_count=Count(
            "revision_requests",
            filter=Q(revision_requests__status__in=RevisionRequest.OPEN_STATUSES),
            distinct=True,
        )
    )


def slot_for(post):
    planned = [pp.planned_at for pp in post.platform_posts.all() if pp.planned_at]
    scheduled = [pp.scheduled_at for pp in post.platform_posts.all() if pp.scheduled_at]
    times = scheduled or planned
    if times:
        return min(times)
    return post.scheduled_at or post.proposed_publish_at


def week_start(value: dt.datetime | None) -> dt.date | None:
    if value is None:
        return None
    day = timezone.localtime(value).date()
    return day - dt.timedelta(days=day.weekday())


def state_token(post) -> str:
    """A short string that changes whenever the item page needs to reload."""
    latest = post.versions.aggregate(n=Max("version_number"))["n"] or 0
    statuses = ",".join(sorted(f"{pp.id}:{pp.status}" for pp in post.platform_posts.all()))
    open_count = open_revisions(post).count()
    comments = PostComment.objects.filter(post=post, deleted_at__isnull=True).count()
    raw = f"{latest}|{statuses}|{open_count}|{comments}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def word_diff(old: str, new: str):
    a = re.split(r"(\s+)", old or "")
    b = re.split(r"(\s+)", new or "")
    out = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes():
        if tag == "equal":
            out.append({"t": "".join(a[i1:i2]), "k": "same"})
            continue
        if i1 != i2:
            out.append({"t": "".join(a[i1:i2]), "k": "del"})
        if j1 != j2:
            out.append({"t": "".join(b[j1:j2]), "k": "add"})
    return out


def _effective(snapshot: dict, account_id: str, key: str, override_key: str):
    for pp in snapshot.get("platform_posts", []):
        if pp.get("social_account_id") == account_id and pp.get(override_key) is not None:
            return pp[override_key]
    return snapshot.get(key, "")


def compare_versions(old, new, workspace):
    """Side-by-side comparison of two ``PostVersion`` rows for the item page."""
    old_s, new_s = old.snapshot, new.snapshot
    from apps.social_accounts.models import SocialAccount

    names = {
        str(sa.id): f"{sa.account_name} ({sa.get_platform_display()})"
        for sa in SocialAccount.objects.filter(workspace=workspace)
    }
    accounts = []
    seen = set()
    for pp in new_s.get("platform_posts", []) + old_s.get("platform_posts", []):
        account_id = pp.get("social_account_id")
        if account_id in seen:
            continue
        seen.add(account_id)
        old_caption = _effective(old_s, account_id, "caption", "caption_override")
        new_caption = _effective(new_s, account_id, "caption", "caption_override")
        old_title = _effective(old_s, account_id, "title", "title_override")
        new_title = _effective(new_s, account_id, "title", "title_override")
        accounts.append(
            {
                "platform": names.get(account_id, pp.get("platform", "")),
                "caption_changed": old_caption != new_caption,
                "caption_diff": word_diff(old_caption, new_caption),
                "title_changed": old_title != new_title,
                "title_diff": word_diff(old_title, new_title),
            }
        )
    ids = {m["media_asset_id"] for m in old_s.get("media", []) + new_s.get("media", [])}
    assets = {str(a.id): a for a in MediaAsset.objects.filter(id__in=ids, workspace=workspace)}

    def media(snapshot):
        return [
            {"asset": assets.get(m["media_asset_id"]), "alt_text": m.get("alt_text", ""), "id": m["media_asset_id"]}
            for m in sorted(snapshot.get("media", []), key=lambda m: m.get("position", 0))
        ]

    old_media, new_media = media(old_s), media(new_s)
    return {
        "old": old,
        "new": new,
        "platforms": accounts,
        "media_old": old_media,
        "media_new": new_media,
        "media_changed": [(m["id"], m["alt_text"]) for m in old_media] != [(m["id"], m["alt_text"]) for m in new_media],
    }
