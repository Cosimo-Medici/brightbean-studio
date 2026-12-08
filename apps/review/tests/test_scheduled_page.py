# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""The Scheduled page: posts and tweets together, read-only, and the failed-post alert (EXE-282).

Eliot, 8 December 2026: "Add the alert on schedule page." Runs against the real
PostgreSQL test database through the real pages.
"""

from __future__ import annotations

import datetime as dt
import html as html_lib

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import PlatformPost
from apps.publisher.models import PublishLog
from apps.review import posting_days, services
from apps.review.models import DismissedFailure, Tweet
from apps.review.posting_days import POSTING_ZONE

from .test_review import (  # noqa: F401 - pytest fixtures are found by name
    _post_json,
    _submit,
    api,
    bluesky,
    linkedin,
    owner,
    owner_client,
    workspace,
)
from .test_tweets import _ny_pick, _row, _send, x_account  # noqa: F401


def _page(client, workspace, **params) -> str:
    url = reverse("calendar:calendar", kwargs={"workspace_id": workspace.id})
    return html_lib.unescape(client.get(url, {"mode": "calendar", **params}).content.decode())


def _act(client, workspace, tweet_id, action, **data):
    url = reverse("review:tweet_action", kwargs={"workspace_id": workspace.id, "tweet_id": tweet_id, "action": action})
    return client.post(url, data, HTTP_HX_REQUEST="true")


def _connect(account):
    account.connection_status = "connected"
    account.save(update_fields=["connection_status"])


@pytest.mark.django_db
class TestCalendar:
    def test_posts_and_tweets_show_together_and_open_their_review_pages(
        self, api, owner, owner_client, workspace, linkedin
    ):
        _connect(linkedin)
        post = _submit(api, linkedin, source_id="weekly:cal-1")
        services.schedule_post(post, owner)
        at = post.platform_posts.get().scheduled_at
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        data, _ = _ny_pick(
            days=(at.astimezone(POSTING_ZONE).date() - timezone.now().astimezone(POSTING_ZONE).date()).days
        )
        _act(owner_client, workspace, tweet_id, "schedule", **data)
        assert Tweet.objects.get(id=tweet_id).status == "scheduled"

        page = _page(
            owner_client,
            workspace,
            view="week",
            date=at.astimezone(POSTING_ZONE).date().isoformat(),
            tz="America/New_York",
        )
        item_url = reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": post.id})
        tweet_url = reverse("review:tweets", kwargs={"workspace_id": workspace.id}) + f"#tweet-{tweet_id}"
        assert f'href="{item_url}"' in page and 'data-entry="post"' in page
        assert f'href="{tweet_url}"' in page and 'data-entry="tweet"' in page
        assert "Tweet: Meta rents Google" in page

    def test_the_page_is_read_only(self, api, owner, owner_client, workspace, linkedin):
        _connect(linkedin)
        post = _submit(api, linkedin, source_id="weekly:cal-2")
        services.schedule_post(post, owner)
        at = post.platform_posts.get().scheduled_at.astimezone(POSTING_ZONE).date().isoformat()
        for view in ("month", "week", "day"):
            page = _page(owner_client, workspace, view=view, date=at)
            assert "/compose/" not in page, view
            assert 'class="cal-add-btn' not in page, view
            assert 'draggable="true"' not in page and "$store.sel.toggle" not in page, view
        queue = html_lib.unescape(
            owner_client.get(
                reverse("calendar:publish_tab_queue", kwargs={"workspace_id": workspace.id})
            ).content.decode()
        )
        assert reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": post.id}) in queue
        assert "/compose/" not in queue

    def test_a_tweet_posted_through_the_x_api_shows_once_and_opens_the_tweets_page(
        self, api, owner_client, workspace, x_account
    ):
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        data, at = _ny_pick(days=2)
        _act(owner_client, workspace, tweet_id, "schedule", **data)
        page = _page(owner_client, workspace, view="day", date=at.date().isoformat(), tz="America/New_York")
        tweet_url = reverse("review:tweets", kwargs={"workspace_id": workspace.id}) + f"#tweet-{tweet_id}"
        assert page.count(f'href="{tweet_url}"') == 1


def _fail(pp, reason="LinkedIn refused the access token.", when=None):
    PlatformPost.objects.filter(id=pp.id).update(status="failed", publish_error=reason)
    log = PublishLog.objects.create(platform_post=pp, attempt_number=1, error_message=reason)
    if when is not None:
        PublishLog.objects.filter(id=log.id).update(created_at=when)


@pytest.mark.django_db
class TestFailureAlert:
    def test_a_failed_post_shows_one_line_and_the_badge_until_dismissed(
        self, api, owner, owner_client, workspace, linkedin
    ):
        post = _submit(api, linkedin, source_id="weekly:fail-1", title="The Apple post")
        services.schedule_post(post, owner)
        pp = post.platform_posts.get()
        assert "data-failure-alert" not in _page(owner_client, workspace)
        _fail(pp)

        page = _page(owner_client, workspace)
        assert "One post failed to publish" in page
        line = page[page.index(f'data-failure="post:{pp.id}"') :]
        line = line[: line.index("</li>")]
        assert "The Apple post" in line and "LinkedIn refused the access token." in line
        assert reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": post.id}) in line
        assert posting_days.when_label(pp.scheduled_at) in line
        assert 'data-failed-count title="Posts that failed to publish">1<' in page

        r = owner_client.post(
            reverse("review:dismiss_failure", kwargs={"workspace_id": workspace.id}), {"kind": "post", "id": str(pp.id)}
        )
        assert r.status_code == 302
        page = _page(owner_client, workspace)
        assert "data-failure-alert" not in page and "data-failed-count" not in page
        assert DismissedFailure.objects.filter(platform_post=pp).count() == 1
        assert PlatformPost.objects.get(id=pp.id).status == "failed", "dismissing changes nothing on the post"

        # The same post fails again later: its line comes back.
        PlatformPost.objects.filter(id=pp.id).update(status="scheduled")
        _fail(pp, "LinkedIn was down.", when=timezone.now() + dt.timedelta(seconds=5))
        page = _page(owner_client, workspace)
        assert "LinkedIn was down." in page and "data-failed-count" in page

    def test_scheduling_again_or_unscheduling_clears_the_line(self, api, owner, owner_client, workspace, linkedin):
        first = _submit(api, linkedin, source_id="weekly:fail-2")
        second = _submit(api, linkedin, source_id="weekly:fail-3")
        for post in (first, second):
            services.schedule_post(post, owner)
            _fail(post.platform_posts.get())
        assert "2 posts failed to publish" in _page(owner_client, workspace)

        services.schedule_post(first, owner)
        services.unschedule_post(second, owner)
        page = _page(owner_client, workspace)
        assert "data-failure-alert" not in page and "data-failed-count" not in page

    def test_a_failed_tweet_shows_with_a_link_to_its_card(self, api, owner_client, workspace):
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        _act(owner_client, workspace, tweet_id, "schedule", when="now")
        job = _post_json(api, "/api/v1/review/tweets/claim", {}).json()["job"]
        _post_json(
            api,
            f"/api/v1/review/tweets/{tweet_id}/post-failed",
            {"claim_token": job["claim_token"], "reason": "Chrome isn't open on the Mac."},
        )
        page = _page(owner_client, workspace)
        line = page[page.index(f'data-failure="tweet:{tweet_id}"') :]
        line = line[: line.index("</li>")]
        assert "Tweet: Meta rents Google chips." in line and "Chrome isn't open on the Mac." in line
        assert reverse("review:tweets", kwargs={"workspace_id": workspace.id}) + f"#tweet-{tweet_id}" in line
        assert Tweet.objects.get(id=tweet_id).failed_at is not None

        # Scheduling it again clears the line.
        data, _ = _ny_pick()
        _act(owner_client, workspace, tweet_id, "schedule", **data)
        assert "data-failure-alert" not in _page(owner_client, workspace)

    def test_a_failed_x_api_tweet_shows_as_the_tweet_not_its_hub_post(self, api, owner_client, workspace, x_account):
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        data, _ = _ny_pick()
        _act(owner_client, workspace, tweet_id, "schedule", **data)
        pp = Tweet.objects.get(id=tweet_id).platform_post
        _fail(pp, "X has no credits left.")
        page = _page(owner_client, workspace)
        assert page.count("X has no credits left.") == 1
        assert f'data-failure="tweet:{tweet_id}"' in page and f'data-failure="post:{pp.id}"' not in page

    def test_a_dismissal_for_another_workspace_is_refused(self, api, owner, owner_client, workspace, linkedin):
        r = owner_client.post(
            reverse("review:dismiss_failure", kwargs={"workspace_id": workspace.id}),
            {"kind": "post", "id": "00000000-0000-0000-0000-000000000000"},
            follow=True,
        )
        assert "That post isn't in this workspace." in html_lib.unescape(r.content.decode())
        assert not DismissedFailure.objects.exists()
