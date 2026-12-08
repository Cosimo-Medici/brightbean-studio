"""Tweets: the owner's review space for posts on X.

The worker on the owner's Mac researches stories, writes a tweet for each, and
submits them here with their background. On the Tweets page the owner reads
each tweet beside the story, the fact and its source, and the checked facts.
The owner can edit the text, ask the agent for a change, schedule, or discard.

Schedule posts a tweet immediately by default, or at a day and time the owner
picks (EXE-282). With a connected X account, the hub creates a hub post for
that account, scheduled at that time, and the publish engine sends it. The
tweet reads the hub post's result. With no connected X account, the tweet
waits for the Mac, which claims it at its time, posts it through the owner's
own browser, and reports the outcome. A scheduled tweet stays editable until
it posts.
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

from .models import ESSAY_LINK_PLACEHOLDER, Tweet
from .services import ReviewError

S = Tweet.Status
CLAIM_SECONDS = 15 * 60
MAX_BATCH = 10
MAX_IMAGE_BYTES = 3 * 1024 * 1024
PNG = b"\x89PNG\r\n\x1a\n"
LINK = re.compile(r"https?://\S+")
# The owner can edit, change, schedule, and discard a tweet in these states.
EDITABLE = (S.REVIEW, S.FAILED, S.SCHEDULED)
# Schedule or Unschedule leave a tweet in one of these states.
SCHEDULABLE = (S.REVIEW, S.FAILED, S.SCHEDULED)
# A picked time must be at least this far ahead, as for LinkedIn posts.
MINIMUM_SCHEDULE_LEAD = dt.timedelta(minutes=10)


def weighted_length(text: str) -> int:
    """A tweet's length as X counts it: every link is 23, and a character outside the Latin ranges is 2.

    The placeholder for an essay's address counts as the link it becomes (EXE-282 phase 7).
    """
    text = text or ""
    total = 23 * text.count(ESSAY_LINK_PLACEHOLDER)
    text = text.replace(ESSAY_LINK_PLACEHOLDER, "")
    total += 23 * len(LINK.findall(text))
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
    now = timezone.now()
    return Tweet.objects.filter(
        workspace=workspace, status=S.POSTING, platform_post__isnull=True, claim_expires_at__lt=now
    ).update(
        status=S.FAILED,
        failed_at=now,
        failure_reason=(
            "The Mac started posting this tweet and didn't report back. "
            "Look at your X profile before you try again, because it might have posted."
        ),
        claim_token=None,
        updated_at=now,
    )


def claim_next(workspace) -> tuple[str, Tweet] | None:
    """The Mac's next job: ``("post", tweet)`` or ``("rewrite", tweet)``.

    A post job is an approved tweet, or a scheduled tweet with no hub post whose
    time has come. The Mac never receives a scheduled tweet before its time.
    """
    expire_stale(workspace)
    now = timezone.now()
    free = Q(claim_token__isnull=True) | Q(claim_expires_at__lt=now)
    with transaction.atomic():
        qs = Tweet.objects.select_for_update(skip_locked=True).filter(workspace=workspace)
        due = Q(status=S.APPROVED) | Q(status=S.SCHEDULED, platform_post__isnull=True, scheduled_at__lte=now)
        tweet = qs.filter(due).order_by("updated_at", "id").first()
        kind = "post"
        if tweet is None:
            tweet = (
                qs.filter(free, status__in=(S.REVIEW, S.FAILED))
                .exclude(change_request="")
                .order_by("updated_at", "id")
                .first()
            )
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
    """Copy the publish engine's result onto each tweet the hub posts or has scheduled. Returns how many changed."""
    from apps.composer.models import PlatformPost

    pp_status = PlatformPost.Status
    settled = 0
    rows = Tweet.objects.filter(
        workspace=workspace, status__in=(S.POSTING, S.SCHEDULED), platform_post__isnull=False
    ).select_related("platform_post__social_account")
    for tweet in rows:
        pp = tweet.platform_post
        if pp.status == pp_status.PUBLISHED:
            fields = {"status": S.POSTED, "posted_at": pp.published_at or timezone.now(), "posted_url": _x_url(pp)}
            fields["failure_reason"] = ""
        elif pp.status == pp_status.FAILED:
            fields = {
                "status": S.FAILED,
                "failure_reason": pp.publish_error or "X didn't accept the tweet.",
                "failed_at": pp.updated_at or timezone.now(),
            }
        elif pp.status == pp_status.PUBLISHING and tweet.status == S.SCHEDULED:
            fields = {"status": S.POSTING}
        else:
            continue
        settled += Tweet.objects.filter(id=tweet.id, status=tweet.status, platform_post=pp).update(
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
    tweet.failed_at = timezone.now()
    tweet.save(update_fields=["status", "failure_reason", "claim_token", "failed_at", "updated_at"])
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
    if tweet.status == S.SCHEDULED and tweet.platform_post_id and tweet.platform_post.status not in _HUB_CHANGEABLE:
        raise ReviewError("This tweet is posting, so it can't change.", status=409)
    if tweet.change_request:
        raise ReviewError(
            "The agent is rewriting this tweet. It can change again when the rewrite arrives.", status=409
        )


def _queue_check(tweet: Tweet, before: str, user=None) -> None:
    """Queue the Mac's checks of the owner's text when it changed (EXE-282). The checks warn; they never block."""
    if tweet.text != before:
        from . import edits

        edits.queue_tweet_check(tweet, user)


# A scheduled tweet's hub post can still change in these states. Once it is publishing, it can't.
_HUB_CHANGEABLE = ("draft", "scheduled", "failed")


def _locked(tweet: Tweet) -> Tweet:
    return Tweet.objects.select_for_update(of=("self",)).select_related("platform_post").get(id=tweet.id)


@transaction.atomic
def save_text(tweet: Tweet, text: str, user=None) -> Tweet:
    """Save the owner's direct edit and queue its checks on the Mac. A direct edit doesn't go to the agent.

    A scheduled tweet stays scheduled with the edited text.
    """
    tweet = _locked(tweet)
    _editable(tweet)
    before = tweet.text
    tweet.text = _check_text(text)
    tweet.save(update_fields=["text", "updated_at"])
    _sync_hub_post(tweet, tweet.decided_by)
    _queue_check(tweet, before, user)
    return tweet


@transaction.atomic
def approve(tweet: Tweet, user, text: str | None = None) -> Tweet:
    """Schedule the tweet to post immediately, as it reads on the page."""
    return schedule(tweet, user, at=None, text=text)


def schedule(tweet: Tweet, user, *, at: dt.datetime | None = None, text: str | None = None) -> Tweet:
    """Schedule the tweet as it reads on the page: immediately when *at* is None, otherwise at *at*.

    With a connected X account, the hub post for the tweet is scheduled at that
    time, and the X API posts it (within 15 seconds of the time). Otherwise the
    Mac posts it within a minute of the time. A scheduled tweet moves to the
    time; a failed one reuses its hub post.
    """
    from . import essays

    with transaction.atomic():
        tweet = _locked(tweet)
        _editable(tweet)
        now = timezone.now()
        if at is not None:
            if at.tzinfo is None:
                raise ReviewError("Give the time with its time zone.")
            if at - now < MINIMUM_SCHEDULE_LEAD:
                raise ReviewError("Pick a time at least 10 minutes from now.")
        before = tweet.text
        tweet.text = _check_text(tweet.text if text is None else text, tweet.max_chars)
        # A tweet that introduces an essay with no address yet (EXE-282 phase 7): Schedule records the owner's
        # press on the essay. The tweet stays in review, holds no time, and posts once the essay has its address.
        if essays.hold_tweet(tweet, user, at=at):
            if tweet.text != before:
                tweet.save(update_fields=["text", "updated_at"])
                _queue_check(tweet, before, user)
            return tweet
        address = essays.address_of_tweet(tweet)
        if address:
            tweet.text = essays.fill_address(tweet.text, address)
        tweet.decided_by, tweet.failure_reason, tweet.change_note = user, "", ""
        tweet.claim_token, tweet.claim_expires_at, tweet.scheduled_at = None, None, at
        tweet.status = S.APPROVED if at is None else S.SCHEDULED
        account = x_account(tweet.workspace)
        if account is not None:
            tweet.platform_post = _put_on_hub(tweet, account, user, at or now)
            if at is None:
                tweet.status = S.POSTING
        elif tweet.platform_post_id:
            _drop_hub_post(tweet)
        tweet.save(
            update_fields=[
                "text",
                "status",
                "decided_by",
                "failure_reason",
                "change_note",
                "claim_token",
                "claim_expires_at",
                "scheduled_at",
                "platform_post",
                "updated_at",
            ]
        )
        _queue_check(tweet, before, user)
    return tweet


@transaction.atomic
def unschedule(tweet: Tweet) -> Tweet:
    """Take a scheduled tweet, or an approved one the Mac hasn't claimed, back to review.

    A tweet that introduces an essay with no address yet, scheduled by the owner, goes back to not scheduled.
    """
    from . import essays

    tweet = _locked(tweet)
    if essays.unhold_tweet(tweet):
        return tweet
    if tweet.status not in (S.SCHEDULED, S.APPROVED, S.FAILED):
        raise ReviewError(
            f"This tweet is {tweet.get_status_display().lower()}, so it can't be unscheduled.", status=409
        )
    if tweet.platform_post_id and tweet.platform_post.status not in _HUB_CHANGEABLE:
        raise ReviewError("This tweet is posting, so it can't be unscheduled.", status=409)
    _drop_hub_post(tweet)
    tweet.status, tweet.scheduled_at, tweet.claim_token = S.REVIEW, None, None
    tweet.save(update_fields=["status", "scheduled_at", "claim_token", "platform_post", "updated_at"])
    return tweet


def _drop_hub_post(tweet: Tweet) -> None:
    """Delete the tweet's hub post when it hasn't published. A published hub post stays."""
    pp = tweet.platform_post
    if pp is not None and pp.status in _HUB_CHANGEABLE:
        post = pp.post
        tweet.platform_post = None
        post.delete()
    elif pp is not None:
        tweet.platform_post = None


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


def _schedule_on_hub(tweet: Tweet, account, user, at: dt.datetime | None = None):
    """Create a hub post for the tweet on ``account``, scheduled at *at* (default: now). Returns its platform post."""
    from apps.composer.models import PlatformPost, Post
    from apps.composer.services import require_publishable, sync_post_scheduled_at

    workspace, at = tweet.workspace, at or timezone.now()
    post = Post.objects.create(
        workspace=workspace,
        author=user,
        title=f"Tweet {tweet.batch} #{tweet.number}".strip()[:255],
        caption=tweet.text,
        scheduled_at=at,
    )
    _set_hub_picture(tweet, post, user)
    pp = PlatformPost.objects.create(
        post=post, social_account=account, status=PlatformPost.Status.SCHEDULED, scheduled_at=at
    )
    try:
        require_publishable(pp)
    except ValueError as exc:
        raise ReviewError(f"X can't take this tweet: {exc}", status=409) from exc
    sync_post_scheduled_at(post)
    return pp


def _set_hub_picture(tweet: Tweet, post, user) -> None:
    """Make the hub post's picture match the tweet's: its picture when it posts with one, otherwise none."""
    from apps.composer.models import PostMedia
    from apps.media_library.services import create_asset

    PostMedia.objects.filter(post=post).delete()
    if tweet.image and tweet.image_on:
        workspace = tweet.workspace
        asset = create_asset(
            workspace.organization,
            workspace,
            ContentFile(bytes(tweet.image), name=f"tweet-{tweet.id}.png"),
            user,
            title=f"Tweet picture {tweet.batch} #{tweet.number}"[:255],
            source="tweets",
        )
        PostMedia.objects.create(post=post, media_asset=asset, position=0)


def _sync_hub_post(tweet: Tweet, user) -> None:
    """Copy a scheduled tweet's text and picture onto its unpublished hub post."""
    pp = tweet.platform_post
    if pp is None or pp.status not in _HUB_CHANGEABLE:
        return
    post = pp.post
    if post.caption != tweet.text:
        post.caption = tweet.text
        post.save(update_fields=["caption", "updated_at"])
    _set_hub_picture(tweet, post, user)


def _put_on_hub(tweet: Tweet, account, user, at: dt.datetime):
    """Schedule the tweet's hub post at *at*, reusing its unpublished hub post. Returns the platform post."""
    from apps.composer.models import PlatformPost
    from apps.composer.services import require_publishable, sync_post_scheduled_at

    pp = tweet.platform_post
    if pp is None or pp.status not in _HUB_CHANGEABLE or pp.social_account_id != account.id:
        return _schedule_on_hub(tweet, account, user, at)
    _sync_hub_post(tweet, user)
    try:
        require_publishable(pp)
    except ValueError as exc:
        raise ReviewError(f"X can't take this tweet: {exc}", status=409) from exc
    if pp.status != PlatformPost.Status.SCHEDULED:
        pp.transition_to("scheduled")
    pp.scheduled_at = at
    pp.save(update_fields=[*PlatformPost.TRANSITION_FIELDS, "scheduled_at", "updated_at"])
    sync_post_scheduled_at(pp.post)
    return pp


@transaction.atomic
def set_picture(tweet: Tweet, on: bool) -> Tweet:
    """Leave the picture out of the post, or put it back."""
    tweet = _locked(tweet)
    _editable(tweet)
    if not tweet.image:
        raise ReviewError("This tweet has no picture.", status=409)
    tweet.image_on = on
    tweet.save(update_fields=["image_on", "updated_at"])
    _sync_hub_post(tweet, tweet.decided_by)
    return tweet


@transaction.atomic
def discard(tweet: Tweet, user) -> Tweet:
    tweet = _locked(tweet)
    if tweet.status not in (*EDITABLE, S.APPROVED):
        raise ReviewError(f"This tweet is {tweet.get_status_display().lower()}, so it can't be discarded.", status=409)
    if tweet.platform_post_id and tweet.platform_post.status not in _HUB_CHANGEABLE and tweet.status != S.FAILED:
        raise ReviewError("This tweet is posting, so it can't be discarded.", status=409)
    _drop_hub_post(tweet)
    tweet.status, tweet.decided_by, tweet.change_request, tweet.claim_token = S.DISCARDED, user, "", None
    tweet.scheduled_at = None
    tweet.save(
        update_fields=[
            "status",
            "decided_by",
            "change_request",
            "claim_token",
            "scheduled_at",
            "platform_post",
            "updated_at",
        ]
    )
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
    """Ask the agent on the Mac to rewrite the tweet. The owner's own edits are saved first, so the agent starts from them.

    A scheduled tweet goes back to review first: a change the agent makes needs his review.
    """
    tweet = _locked(tweet)
    _editable(tweet)
    body = (body or "").strip()
    if not body:
        raise ReviewError("Say what to change.")
    if tweet.status == S.SCHEDULED:
        _drop_hub_post(tweet)
        tweet.status, tweet.scheduled_at = S.REVIEW, None
        tweet.save(update_fields=["status", "scheduled_at", "platform_post", "updated_at"])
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
        "scheduled_at": tweet.scheduled_at.isoformat() if tweet.scheduled_at else None,
        "posted_at": tweet.posted_at.isoformat() if tweet.posted_at else None,
        "posted_url": tweet.posted_url,
        "created_at": tweet.created_at.isoformat(),
    }


def listing(workspace, days: int = 14) -> list[Tweet]:
    since = timezone.now() - dt.timedelta(days=days)
    rows = Tweet.objects.filter(workspace=workspace, created_at__gte=since)
    return list(rows.order_by("-created_at", "number"))


# The statuses the Tweets page lists at the top, in its order: the newest research batch first.
OPEN_STATUSES = (
    Tweet.Status.REVIEW,
    Tweet.Status.FAILED,
    Tweet.Status.SCHEDULED,
    Tweet.Status.APPROVED,
    Tweet.Status.POSTING,
)


def newest_batch_first(rows) -> list[Tweet]:
    """The newest research batch first, and inside a batch the researcher's order."""
    in_order = sorted(rows, key=lambda t: (t.number, t.created_at))
    return sorted(in_order, key=lambda t: t.batch or t.created_at.isoformat(), reverse=True)


def chat_listing(workspace, posted: int = 30) -> list[dict]:
    """The tweets as the Tweets page lists them, numbered from 1, for the workspace chat (EXE-282 phase 6).

    "Tweet 3" in the chat is the third tweet on the page: the open tweets first, then the posted ones. Each
    names the idea it was written from, if any, so "turn tweet 3 into a post" can write that idea as a post.
    """
    from .models import IdeaOutput

    rows = Tweet.objects.filter(workspace=workspace)
    shown = newest_batch_first(rows.filter(status__in=OPEN_STATUSES)) + list(
        rows.filter(status=Tweet.Status.POSTED).order_by("-posted_at")[:posted]
    )
    ideas = dict(
        IdeaOutput.objects.filter(tweet_id__in=[t.id for t in shown]).values_list("tweet_id", "idea_id")
    )
    return [
        {
            "n": n,
            "id": str(t.id),
            "text": t.text,
            "status": t.status,
            "idea_id": str(ideas[t.id]) if t.id in ideas else None,
        }
        for n, t in enumerate(shown, start=1)
    ]
