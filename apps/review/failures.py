"""The failed-post alert on the Scheduled page, and its count beside Scheduled in the sidebar (EXE-282).

Each post or tweet whose publish failed shows one line: its title, its time,
the reason in plain words, and a link to its review page. A line stays until
the item is scheduled again, unscheduled, or dismissed. A dismissal covers the
failures up to the moment of dismissal, so a later failure of the same item
shows again.

A tweet the hub posts through the X API has a hub post too. That tweet shows
one line, for the tweet, and its hub post shows none.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from django.db.models import Max, Q
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import PlatformPost

from . import posting_days
from .models import DismissedFailure, Tweet
from .services import ReviewError

# A failure older than this shows no line. It keeps failures from before the alert existed off the page.
SHOWN_FOR = dt.timedelta(days=30)
TITLE_CHARS = 80


@dataclass
class Failure:
    kind: str  # "post" or "tweet"
    id: str
    title: str
    when: str
    reason: str
    url: str
    failed_at: dt.datetime


def _dismissed(workspace) -> tuple[dict, dict]:
    rows = DismissedFailure.objects.filter(workspace=workspace)
    posts = dict(
        rows.filter(platform_post__isnull=False)
        .values("platform_post_id")
        .annotate(at=Max("dismissed_at"))
        .values_list("platform_post_id", "at")
    )
    tweets = dict(
        rows.filter(tweet__isnull=False)
        .values("tweet_id")
        .annotate(at=Max("dismissed_at"))
        .values_list("tweet_id", "at")
    )
    return posts, tweets


def _short(text: str) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= TITLE_CHARS else text[: TITLE_CHARS - 3].rstrip() + "..."


def listing(workspace, *, now=None) -> list[Failure]:
    """The undismissed failures in *workspace*, newest first."""
    now = now or timezone.now()
    since = now - SHOWN_FOR
    dismissed_posts, dismissed_tweets = _dismissed(workspace)
    out = []

    tweet_hub_posts = Tweet.objects.filter(workspace=workspace, platform_post__isnull=False).values("platform_post_id")
    pps = (
        PlatformPost.objects.filter(post__workspace=workspace, status=PlatformPost.Status.FAILED)
        .exclude(id__in=tweet_hub_posts)
        .select_related("post", "social_account")
        .annotate(last_try=Max("publish_logs__created_at"))
    )
    for pp in pps:
        failed_at = pp.last_try or pp.updated_at
        if failed_at < since:
            continue
        seen = dismissed_posts.get(pp.id)
        if seen and seen >= failed_at:
            continue
        when = pp.scheduled_at or failed_at
        out.append(
            Failure(
                kind="post",
                id=str(pp.id),
                title=_short(pp.post.title or pp.post.caption_snippet or "Untitled post"),
                when=posting_days.when_label(when),
                reason=pp.publish_error or "The platform didn't accept the post.",
                url=reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": pp.post_id}),
                failed_at=failed_at,
            )
        )

    tweets = (
        Tweet.objects.filter(workspace=workspace)
        .filter(
            Q(status=Tweet.Status.FAILED)
            | Q(
                status__in=(Tweet.Status.POSTING, Tweet.Status.SCHEDULED),
                platform_post__status=PlatformPost.Status.FAILED,
            )
        )
        .select_related("platform_post")
    )
    tweets_url = reverse("review:tweets", kwargs={"workspace_id": workspace.id})
    for tweet in tweets:
        pp = tweet.platform_post
        if tweet.status == Tweet.Status.FAILED:
            failed_at = tweet.failed_at or tweet.updated_at
            reason = tweet.failure_reason
        else:
            failed_at = pp.updated_at
            reason = pp.publish_error
        if failed_at < since:
            continue
        seen = dismissed_tweets.get(tweet.id)
        if seen and seen >= failed_at:
            continue
        out.append(
            Failure(
                kind="tweet",
                id=str(tweet.id),
                title=_short(f"Tweet: {tweet.text}"),
                when=posting_days.when_label(tweet.scheduled_at or failed_at),
                reason=reason or "X didn't accept the tweet.",
                url=f"{tweets_url}#tweet-{tweet.id}",
                failed_at=failed_at,
            )
        )
    out.sort(key=lambda f: f.failed_at, reverse=True)
    return out


def count(workspace) -> int:
    return len(listing(workspace))


def dismiss(workspace, user, kind: str, item_id: str) -> None:
    """Hide the line for one failure. The line shows again if the item fails again later."""
    if kind == "post":
        pp = PlatformPost.objects.filter(id=item_id, post__workspace=workspace).first()
        if pp is None:
            raise ReviewError("That post isn't in this workspace.", status=404)
        DismissedFailure.objects.create(workspace=workspace, platform_post=pp, dismissed_by=user)
    elif kind == "tweet":
        tweet = Tweet.objects.filter(id=item_id, workspace=workspace).first()
        if tweet is None:
            raise ReviewError("That tweet isn't in this workspace.", status=404)
        DismissedFailure.objects.create(workspace=workspace, tweet=tweet, dismissed_by=user)
    else:
        raise ReviewError("Say which failure to dismiss.")
