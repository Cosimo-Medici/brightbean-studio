"""What the Scheduled page shows: LinkedIn posts and tweets together, each linked to its review page (EXE-282).

The page is read-only. A post opens its item page. A tweet opens its card on
the Tweets page. A tweet the hub posts through the X API has a hub post, so it
shows as that post. A tweet the Mac posts through Chrome has no hub post, so
``chrome_tweets`` gives the page an entry for it.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from types import SimpleNamespace

from django.urls import reverse

from .models import Tweet

TITLE_CHARS = 60

# A tweet's status, as the calendar's post colors name it.
_STATUS = {
    Tweet.Status.SCHEDULED: "scheduled",
    Tweet.Status.APPROVED: "publishing",
    Tweet.Status.POSTING: "publishing",
    Tweet.Status.POSTED: "published",
    Tweet.Status.FAILED: "failed",
}


def _tweet_title(text: str) -> str:
    text = " ".join((text or "").split())
    return "Tweet: " + (text if len(text) <= TITLE_CHARS else text[: TITLE_CHARS - 3].rstrip() + "...")


def attach_review_urls(workspace, platform_posts) -> list:
    """Give each platform post a ``review_url`` and a ``calendar_title``. Returns them as a list."""
    pps = list(platform_posts)
    tweets = {
        t.platform_post_id: t
        for t in Tweet.objects.filter(workspace=workspace, platform_post_id__in=[pp.id for pp in pps])
    }
    tweets_url = reverse("review:tweets", kwargs={"workspace_id": workspace.id})
    for pp in pps:
        tweet = tweets.get(pp.id)
        if tweet is not None:
            pp.review_url = f"{tweets_url}#tweet-{tweet.id}"
            pp.calendar_title = _tweet_title(tweet.text)
        else:
            pp.review_url = reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": pp.post_id})
            pp.calendar_title = pp.post.title or pp.post.caption_snippet or "Untitled"
        pp.is_chrome_tweet = False
    return pps


@dataclass
class TweetEntry:
    """A tweet the Mac posts through Chrome, shaped like a platform post for the calendar's chips."""

    id: str
    status: str
    effective_at: dt.datetime
    review_url: str
    calendar_title: str
    social_account: SimpleNamespace = field(default_factory=lambda: SimpleNamespace(platform="x"))
    social_account_id: str | None = None
    is_chrome_tweet: bool = True


def chrome_tweets(workspace, start: dt.datetime, end: dt.datetime) -> list[TweetEntry]:
    """The tweets with no hub post that are scheduled, posting, posted, or failed between *start* and *end*."""
    tweets_url = reverse("review:tweets", kwargs={"workspace_id": workspace.id})
    rows = Tweet.objects.filter(workspace=workspace, platform_post__isnull=True, status__in=list(_STATUS))
    out = []
    for tweet in rows:
        if tweet.status == Tweet.Status.POSTED:
            at = tweet.posted_at
        elif tweet.status == Tweet.Status.FAILED:
            at = tweet.scheduled_at or tweet.failed_at or tweet.updated_at
        else:
            at = tweet.scheduled_at or tweet.updated_at
        if at is None or not (start <= at < end):
            continue
        out.append(
            TweetEntry(
                id=str(tweet.id),
                status=_STATUS[tweet.status],
                effective_at=at,
                review_url=f"{tweets_url}#tweet-{tweet.id}",
                calendar_title=_tweet_title(tweet.text),
            )
        )
    out.sort(key=lambda e: e.effective_at)
    return out


@dataclass
class EssayEntry:
    """A scheduled or published essay, shaped like a platform post for the calendar's chips (EXE-282 phase 7)."""

    id: str
    status: str
    effective_at: dt.datetime
    review_url: str
    calendar_title: str
    social_account: SimpleNamespace = field(default_factory=lambda: SimpleNamespace(platform="essay"))
    social_account_id: str | None = None
    is_chrome_tweet: bool = True
    entry_kind: str = "essay"


def essay_entries(workspace, start: dt.datetime, end: dt.datetime) -> list[EssayEntry]:
    """The essays scheduled or published between *start* and *end*. Each opens the essay's page."""
    from .models import Essay

    rows = Essay.objects.filter(workspace=workspace, status__in=(Essay.Status.SCHEDULED, Essay.Status.PUBLISHED))
    out = []
    for essay in rows:
        at = essay.scheduled_at or essay.published_at
        if at is None or not (start <= at < end):
            continue
        title = " ".join(essay.title.split())
        out.append(
            EssayEntry(
                id=str(essay.id),
                status="published" if essay.status == Essay.Status.PUBLISHED else "scheduled",
                effective_at=at,
                review_url=reverse("review:essay", kwargs={"workspace_id": workspace.id, "essay_id": essay.id}),
                calendar_title="Essay: " + (title if len(title) <= TITLE_CHARS else title[: TITLE_CHARS - 3] + "..."),
            )
        )
    out.sort(key=lambda e: e.effective_at)
    return out
