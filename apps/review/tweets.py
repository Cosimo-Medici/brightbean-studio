"""Tweets: the owner's review space for posts on X.

The worker on the owner's Mac researches stories, writes a tweet for each, and
submits them here with their background. On the Tweets page the owner reads
each tweet beside the story, the fact and its source, and the checked facts.
The owner can edit the text, ask the agent for a change, approve, or discard.

An approved tweet posts through the X API when the workspace has a connected X
account: approval creates a hub post for that account, scheduled now, and the
publish engine sends it within 15 seconds. The tweet reads the hub post's
result. With no connected X account, the approved tweet waits for the Mac,
which claims it, posts it through the owner's own browser, and reports the
outcome.
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import re
import uuid

from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import Tweet
from .services import ReviewError

S = Tweet.Status
CLAIM_SECONDS = 15 * 60
MAX_BATCH = 10
MAX_IMAGE_BYTES = 3 * 1024 * 1024
PNG = b"\x89PNG\r\n\x1a\n"
LINK = re.compile(r"https?://\S+")
# The owner can edit, change, approve, and discard a tweet in these states.
EDITABLE = (S.REVIEW, S.FAILED)


def weighted_length(text: str) -> int:
    """A tweet's length as X counts it: every link is 23, and a character outside the Latin ranges is 2."""
    text = text or ""
    total = 23 * len(LINK.findall(text))
    for ch in LINK.sub("", text):
        c = ord(ch)
        latin = c <= 0x10FF or 0x2000 <= c <= 0x200D or 0x2010 <= c <= 0x201F or 0x2032 <= c <= 0x2037
        total += 1 if latin else 2
    return total


def _clean(text) -> str:
    return "\n".join(line.rstrip() for line in str(text or "").replace("\r\n", "\n").strip().split("\n"))


def _check_text(text: str, max_chars: int | None = None) -> str:
    """Drafts must be nonempty; only approval enforces X's character limit."""
    text = _clean(text)
    if not text:
        raise ReviewError("The tweet is empty.")
    length = weighted_length(text)
    if max_chars is not None and length > max_chars:
        raise ReviewError(f"The tweet is {length} characters, and X takes {max_chars}.")
    return text


def _image(encoded) -> bytes | None:
    """The picture sent with a tweet, from base64. Only a PNG up to 3 MB is kept."""
    if not encoded:
        return None
    try:
        data = base64.b64decode(str(encoded), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ReviewError("The tweet's picture isn't valid base64.") from exc
    if not data.startswith(PNG):
        raise ReviewError("The tweet's picture must be a PNG.")
    if len(data) > MAX_IMAGE_BYTES:
        raise ReviewError("The tweet's picture is over 3 MB.")
    return data


def submit(workspace, rows: list[dict]) -> dict:
    """Add tweets for review. Returns ``{"tweets": [...], "created": n}``.

    A repeat submit of a source ID updates the tweet only while the owner hasn't
    edited or decided it.
    """
    if not rows:
        raise ReviewError("Send at least one tweet.")
    if len(rows) > MAX_BATCH:
        raise ReviewError(f"One call adds at most {MAX_BATCH} tweets.")
    out, created = [], 0
    with transaction.atomic():
        for n, row in enumerate(rows, start=1):
            source_id = str(row.get("source_id") or "").strip()
            if not source_id:
                raise ReviewError(f"Tweet {n} has no source ID.")
            max_chars = int(row.get("max_chars") or 280)
            text = _check_text(row.get("text"))
            context = row.get("context") if isinstance(row.get("context"), dict) else {}
            image = _image(row.get("image_base64"))
            tweet = Tweet.objects.select_for_update().filter(workspace=workspace, source_id=source_id).first()
            if tweet is None:
                tweet = Tweet.objects.create(
                    workspace=workspace,
                    source_id=source_id,
                    batch=str(row.get("batch") or "")[:64],
                    number=int(row.get("number") or 0),
                    text=text,
                    written_text=text,
                    context=context,
                    max_chars=max_chars,
                    image=image,
                )
                created += 1
            elif tweet.status == S.REVIEW and tweet.text == tweet.written_text and not tweet.change_request:
                tweet.text = tweet.written_text = text
                tweet.context, tweet.max_chars, tweet.image = context, max_chars, image
                tweet.save(update_fields=["text", "written_text", "context", "max_chars", "image", "updated_at"])
            out.append(tweet)
    return {"tweets": out, "created": created}


def expire_stale(workspace) -> int:
    """Settle tweets the hub posted, then mark a tweet whose Mac claim ran out as not posted.

    The Mac reports every outcome. A claim that ran out means the Mac stopped
    mid-step, and the hub can't tell whether the tweet went out.
    """
    sync_from_hub(workspace)
    return Tweet.objects.filter(
        workspace=workspace, status=S.POSTING, platform_post__isnull=True, claim_expires_at__lt=timezone.now()
    ).update(
        status=S.FAILED,
        failure_reason=(
            "The Mac started posting this tweet and didn't report back. "
            "Look at your X profile before you try again, because it might have posted."
        ),
        claim_token=None,
        updated_at=timezone.now(),
    )


def claim_next(workspace) -> tuple[str, Tweet] | None:
    """The Mac's next job: ``("post", tweet)`` for an approved tweet, or ``("rewrite", tweet)`` for a requested change."""
    expire_stale(workspace)
    now = timezone.now()
    free = Q(claim_token__isnull=True) | Q(claim_expires_at__lt=now)
    with transaction.atomic():
        qs = Tweet.objects.select_for_update(skip_locked=True).filter(workspace=workspace)
        tweet = qs.filter(status=S.APPROVED).order_by("updated_at", "id").first()
        kind = "post"
        if tweet is None:
            tweet = qs.filter(free, status__in=EDITABLE).exclude(change_request="").order_by("updated_at", "id").first()
            kind = "rewrite"
        if tweet is None:
            return None
        tweet.claim_token = uuid.uuid4()
        tweet.claim_expires_at = now + dt.timedelta(seconds=CLAIM_SECONDS)
        if kind == "post":
            tweet.status = S.POSTING
        tweet.save(update_fields=["claim_token", "claim_expires_at", "status", "updated_at"])
    return kind, tweet


def _x_url(platform_post) -> str:
    post_id = platform_post.platform_post_id or ""
    if not post_id:
        return ""
    handle = (platform_post.social_account.account_handle or "").lstrip("@")
    return f"https://x.com/{handle}/status/{post_id}" if handle else f"https://x.com/i/web/status/{post_id}"


def sync_from_hub(workspace) -> int:
    """Copy the publish engine's result onto each tweet the hub is posting. Returns how many settled."""
    from apps.composer.models import PlatformPost

    pp_status = PlatformPost.Status
    settled = 0
    rows = Tweet.objects.filter(workspace=workspace, status=S.POSTING, platform_post__isnull=False).select_related(
        "platform_post__social_account"
    )
    for tweet in rows:
        pp = tweet.platform_post
        if pp.status == pp_status.PUBLISHED:
            fields = {"status": S.POSTED, "posted_at": pp.published_at or timezone.now(), "posted_url": _x_url(pp)}
            fields["failure_reason"] = ""
        elif pp.status == pp_status.FAILED:
            fields = {"status": S.FAILED, "failure_reason": pp.publish_error or "X didn't accept the tweet."}
        else:
            continue
        settled += Tweet.objects.filter(id=tweet.id, status=S.POSTING, platform_post=pp).update(
            **fields, updated_at=timezone.now()
        )
    return settled


def _claimed(workspace, tweet_id, claim_token) -> Tweet:
    tweet = Tweet.objects.select_for_update().filter(id=tweet_id, workspace=workspace).first()
    if tweet is None:
        raise ReviewError("Tweet not found.", status=404)
    if tweet.claim_token is None or str(tweet.claim_token) != str(claim_token):
        raise ReviewError("This claim is no longer held.", status=409)
    return tweet


@transaction.atomic
def posted(workspace, tweet_id, claim_token, url: str = "") -> Tweet:
    tweet = _claimed(workspace, tweet_id, claim_token)
    tweet.status, tweet.posted_at, tweet.posted_url = S.POSTED, timezone.now(), (url or "")[:1024]
    tweet.failure_reason, tweet.claim_token = "", None
    tweet.save(update_fields=["status", "posted_at", "posted_url", "failure_reason", "claim_token", "updated_at"])
    return tweet


@transaction.atomic
def post_failed(workspace, tweet_id, claim_token, reason: str) -> Tweet:
    tweet = _claimed(workspace, tweet_id, claim_token)
    tweet.status, tweet.failure_reason, tweet.claim_token = S.FAILED, (reason or "").strip(), None
    tweet.save(update_fields=["status", "failure_reason", "claim_token", "updated_at"])
    return tweet


@transaction.atomic
def rewritten(
    workspace, tweet_id, claim_token, text: str, context: dict | None = None, image_base64: str | None = None
) -> Tweet:
    """Store the rewrite. The rewrite's picture replaces the old one; a rewrite with no picture leaves the tweet with none."""
    tweet = _claimed(workspace, tweet_id, claim_token)
    tweet.text = tweet.written_text = _check_text(text)
    if isinstance(context, dict) and context:
        tweet.context = context
    tweet.image, tweet.image_on = _image(image_base64), True
    tweet.change_request, tweet.change_note, tweet.claim_token = "", "", None
    tweet.save(
        update_fields=[
            "text",
            "written_text",
            "context",
            "image",
            "image_on",
            "change_request",
            "change_note",
            "claim_token",
            "updated_at",
        ]
    )
    return tweet


@transaction.atomic
def rewrite_failed(workspace, tweet_id, claim_token, reason: str) -> Tweet:
    tweet = _claimed(workspace, tweet_id, claim_token)
    tweet.change_note = f"The change wasn't made: {(reason or '').strip()}"
    tweet.change_request, tweet.claim_token = "", None
    tweet.save(update_fields=["change_request", "change_note", "claim_token", "updated_at"])
    return tweet


# ---------------------------------------------------------------------------
# The owner's actions on the Tweets page
# ---------------------------------------------------------------------------


def _editable(tweet: Tweet) -> None:
    if tweet.status not in EDITABLE:
        raise ReviewError(f"This tweet is {tweet.get_status_display().lower()}, so it can't change.", status=409)
    if tweet.change_request:
        raise ReviewError(
            "The agent is rewriting this tweet. It can change again when the rewrite arrives.", status=409
        )


def _queue_check(tweet: Tweet, before: str, user=None) -> None:
    """Queue the Mac's checks of the owner's text when it changed (EXE-282). The checks warn; they never block."""
    if tweet.text != before:
        from . import edits

        edits.queue_tweet_check(tweet, user)


@transaction.atomic
def save_text(tweet: Tweet, text: str, user=None) -> Tweet:
    """Save the owner's direct edit and queue its checks on the Mac. A direct edit doesn't go to the agent."""
    tweet = Tweet.objects.select_for_update().get(id=tweet.id)
    _editable(tweet)
    before = tweet.text
    tweet.text = _check_text(text)
    tweet.save(update_fields=["text", "updated_at"])
    _queue_check(tweet, before, user)
    return tweet


@transaction.atomic
def approve(tweet: Tweet, user, text: str | None = None) -> Tweet:
    """Approve the tweet as it reads on the page.

    With a connected X account, the hub posts it through the X API within 15
    seconds. Otherwise the Mac posts it within a minute.
    """
    tweet = Tweet.objects.select_for_update().get(id=tweet.id)
    _editable(tweet)
    before = tweet.text
    tweet.text = _check_text(tweet.text if text is None else text, tweet.max_chars)
    tweet.status, tweet.decided_by, tweet.failure_reason, tweet.change_note = S.APPROVED, user, "", ""
    tweet.claim_token, tweet.claim_expires_at, tweet.platform_post = None, None, None
    account = x_account(tweet.workspace)
    if account is not None:
        tweet.platform_post = _schedule_on_hub(tweet, account, user)
        tweet.status = S.POSTING
    tweet.save(
        update_fields=[
            "text",
            "status",
            "decided_by",
            "failure_reason",
            "change_note",
            "claim_token",
            "claim_expires_at",
            "platform_post",
            "updated_at",
        ]
    )
    _queue_check(tweet, before, user)
    return tweet


def x_account(workspace):
    """The workspace's connected X account, or None when the Mac posts tweets."""
    from apps.social_accounts.models import SocialAccount

    status = SocialAccount.ConnectionStatus
    return (
        SocialAccount.objects.filter(workspace=workspace, platform="x")
        .exclude(connection_status__in=(status.DISCONNECTED, status.ERROR))
        .order_by("created_at")
        .first()
    )


def _schedule_on_hub(tweet: Tweet, account, user):
    """Create a hub post for the tweet on ``account``, scheduled now. Returns its platform post."""
    from apps.composer.models import PlatformPost, Post, PostMedia
    from apps.composer.services import require_publishable, sync_post_scheduled_at
    from apps.media_library.services import create_asset

    workspace, now = tweet.workspace, timezone.now()
    post = Post.objects.create(
        workspace=workspace,
        author=user,
        title=f"Tweet {tweet.batch} #{tweet.number}".strip()[:255],
        caption=tweet.text,
        scheduled_at=now,
    )
    if tweet.image and tweet.image_on:
        asset = create_asset(
            workspace.organization,
            workspace,
            ContentFile(bytes(tweet.image), name=f"tweet-{tweet.id}.png"),
            user,
            title=f"Tweet picture {tweet.batch} #{tweet.number}"[:255],
            source="tweets",
        )
        PostMedia.objects.create(post=post, media_asset=asset, position=0)
    pp = PlatformPost.objects.create(
        post=post, social_account=account, status=PlatformPost.Status.SCHEDULED, scheduled_at=now
    )
    try:
        require_publishable(pp)
    except ValueError as exc:
        raise ReviewError(f"X can't take this tweet: {exc}", status=409) from exc
    sync_post_scheduled_at(post)
    return pp


@transaction.atomic
def set_picture(tweet: Tweet, on: bool) -> Tweet:
    """Leave the picture out of the post, or put it back."""
    tweet = Tweet.objects.select_for_update().get(id=tweet.id)
    _editable(tweet)
    if not tweet.image:
        raise ReviewError("This tweet has no picture.", status=409)
    tweet.image_on = on
    tweet.save(update_fields=["image_on", "updated_at"])
    return tweet


@transaction.atomic
def discard(tweet: Tweet, user) -> Tweet:
    tweet = Tweet.objects.select_for_update().get(id=tweet.id)
    if tweet.status not in (*EDITABLE, S.APPROVED):
        raise ReviewError(f"This tweet is {tweet.get_status_display().lower()}, so it can't be discarded.", status=409)
    tweet.status, tweet.decided_by, tweet.change_request, tweet.claim_token = S.DISCARDED, user, "", None
    tweet.save(update_fields=["status", "decided_by", "change_request", "claim_token", "updated_at"])
    return tweet


@transaction.atomic
def restore(tweet: Tweet) -> Tweet:
    tweet = Tweet.objects.select_for_update().get(id=tweet.id)
    if tweet.status != S.DISCARDED:
        raise ReviewError("Only a discarded tweet can come back.", status=409)
    tweet.status = S.REVIEW
    tweet.save(update_fields=["status", "updated_at"])
    return tweet


@transaction.atomic
def request_change(tweet: Tweet, body: str, text: str | None = None, user=None) -> Tweet:
    """Ask the agent on the Mac to rewrite the tweet. The owner's own edits are saved first, so the agent starts from them."""
    tweet = Tweet.objects.select_for_update().get(id=tweet.id)
    _editable(tweet)
    body = (body or "").strip()
    if not body:
        raise ReviewError("Say what to change.")
    before = tweet.text
    if text is not None and _clean(text):
        tweet.text = _check_text(text)
    tweet.change_request, tweet.change_note, tweet.claim_token = body, "", None
    tweet.save(update_fields=["text", "change_request", "change_note", "claim_token", "updated_at"])
    _queue_check(tweet, before, user)
    return tweet


def has_picture(tweet: Tweet) -> bool:
    return bool(tweet.image) and tweet.image_on


def claim_payload(tweet: Tweet) -> dict:
    """The tweet as the Mac needs it for a job: the listing fields, plus the picture to post."""
    image = base64.b64encode(bytes(tweet.image)).decode("ascii") if has_picture(tweet) else ""
    return {**payload(tweet), "image_base64": image}


def payload(tweet: Tweet) -> dict:
    return {
        "id": str(tweet.id),
        "source_id": tweet.source_id,
        "batch": tweet.batch,
        "number": tweet.number,
        "text": tweet.text,
        "written_text": tweet.written_text,
        "edited_by_owner": tweet.text != tweet.written_text,
        "context": tweet.context,
        "has_picture": has_picture(tweet),
        "max_chars": tweet.max_chars,
        "status": tweet.status,
        "change_request": tweet.change_request,
        "failure_reason": tweet.failure_reason,
        "posted_at": tweet.posted_at.isoformat() if tweet.posted_at else None,
        "posted_url": tweet.posted_url,
        "created_at": tweet.created_at.isoformat(),
    }


def listing(workspace, days: int = 14) -> list[Tweet]:
    since = timezone.now() - dt.timedelta(days=days)
    rows = Tweet.objects.filter(workspace=workspace, created_at__gte=since)
    return list(rows.order_by("-created_at", "number"))
