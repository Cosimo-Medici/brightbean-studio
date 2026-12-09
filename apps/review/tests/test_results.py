"""Results for posted YouTube items (EXE-289). The Google calls are faked; the database is real."""
# ruff: noqa: F811

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import PlatformPost
from apps.review import results
from apps.social_accounts.models import SocialAccount

from .test_review import (  # noqa: F401 - pytest fixtures are found by name
    _asset,
    _issue,
    _post_json,
    _SecureClient,
    owner,
    owner_client,
    workspace,
)


class _Response:
    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


class _Stats:
    video_views, likes, comments = 900, 40, 7


class FakeYouTube:
    """Answers the Analytics calls, or refuses them when ``analytics`` is False."""

    def __init__(self, analytics=True):
        self.analytics = analytics
        self.calls = []

    def _request(self, method, url, access_token=None, params=None):
        self.calls.append(params)
        if not self.analytics:
            raise RuntimeError("403 insufficient scope")
        if "dimensions" in params:
            return _Response({"rows": [[0.01, 1.0], [0.5, 0.62], [0.99, 0.31]]})
        return _Response(
            {
                "columnHeaders": [
                    {"name": "views"},
                    {"name": "averageViewDuration"},
                    {"name": "averageViewPercentage"},
                ],
                "rows": [[1204, 252.4, 63.2]],
            }
        )

    def get_post_metrics_batch(self, token, ids):
        return {i: _Stats() for i in ids}


@pytest.fixture
def posted(workspace, owner):
    youtube = SocialAccount.objects.create(
        workspace=workspace,
        platform="youtube",
        account_platform_id="yt-1",
        account_name="Cosimo on YouTube",
        connection_status="connected",
    )
    issued = _issue(workspace, owner, [youtube], ["submit_content", "claim_revisions"])
    client = _SecureClient(HTTP_AUTHORIZATION=f"Bearer {issued.plaintext_token}")
    video = _asset(workspace, media_type="video", name="ep.mp4", mime="video/mp4")
    body = {
        "type": "video",
        "producer": "video-clips",
        "source_id": "ep-results",
        "title": "Episode one",
        "platform_versions": [
            {"account_id": str(youtube.id), "caption": "Notes", "title": "Episode one", "media_ids": [str(video.id)]}
        ],
    }
    r = _post_json(client, "/api/v1/review/items", body)
    assert r.status_code == 201, r.content
    pp = PlatformPost.objects.get(post_id=r.json()["item"]["id"])
    PlatformPost.objects.filter(id=pp.id).update(
        status="published", platform_post_id="abc123", published_at=timezone.now() - timedelta(days=3)
    )
    pp.refresh_from_db()
    return pp, client


def _run(fake):
    with patch("apps.analytics.tasks._analytics_provider_and_token", return_value=(fake, "tok")):
        return results.read_youtube_results()


@pytest.mark.django_db
class TestJob:
    def test_the_job_stores_views_duration_and_retention(self, posted):
        pp, _ = posted
        assert _run(FakeYouTube()) == 1
        pp.refresh_from_db()
        assert pp.results["source"] == "analytics"
        assert pp.results["views"] == 1204
        assert pp.results["average_view_duration_seconds"] == pytest.approx(252.4)
        assert pp.results["retention"][1] == [0.5, 0.62]
        assert pp.results["read_at"]
        assert "thumbnail" not in str(pp.results)

    def test_without_the_analytics_scope_the_job_stores_statistics_and_asks_for_a_reconnect(self, posted):
        pp, _ = posted
        _run(FakeYouTube(analytics=False))
        pp.refresh_from_db()
        assert pp.results["source"] == "statistics"
        assert pp.results["views"] == 900 and pp.results["likes"] == 40
        assert pp.results["reconnect_for_watch_numbers"] is True

    def test_an_item_older_than_90_days_is_left_alone(self, posted):
        pp, _ = posted
        PlatformPost.objects.filter(id=pp.id).update(published_at=timezone.now() - timedelta(days=120))
        assert _run(FakeYouTube()) == 0
        pp.refresh_from_db()
        assert pp.results is None

    def test_the_job_is_registered_every_six_hours(self, db):
        from background_task.models import Task

        from apps.review.apps import ReviewConfig
        from apps.review.tasks import RESULTS_INTERVAL_SECONDS

        ReviewConfig._register_tasks(sender=None)
        task = Task.objects.get(verbose_name="read_youtube_results")
        assert RESULTS_INTERVAL_SECONDS == 6 * 3600 and task.repeat == RESULTS_INTERVAL_SECONDS

    def test_the_youtube_connect_flow_requests_the_analytics_scope(self):
        from providers.youtube import YouTubeProvider

        provider = YouTubeProvider.__new__(YouTubeProvider)
        provider.include_analytics_scopes = False
        assert "https://www.googleapis.com/auth/yt-analytics.readonly" in provider.required_scopes


@pytest.mark.django_db
class TestPayloadAndPages:
    def test_the_item_payload_and_the_results_endpoint_carry_the_numbers(self, posted):
        pp, client = posted
        _run(FakeYouTube())
        thread = client.get(f"/api/v1/review/items/{pp.post_id}/thread").json()
        assert thread["item"]["platform_versions"][0]["results"]["views"] == 1204
        listing = client.get("/api/v1/review/results")
        assert listing.status_code == 200
        item = listing.json()["items"][0]
        assert item["title"] == "Episode one" and item["platform"] == "youtube"
        assert item["public_url"] == "https://www.youtube.com/watch?v=abc123"
        assert item["published_at"] and item["results"]["average_view_percentage"] == pytest.approx(63.2)

    def test_the_endpoint_needs_a_token(self, db):
        assert _SecureClient().get("/api/v1/review/results").status_code in (401, 403)

    def test_the_board_and_the_item_page_show_the_numbers_with_no_refresh_button(self, posted, owner_client, workspace):
        pp, _ = posted
        _run(FakeYouTube())
        board = owner_client.get(reverse("review:board", kwargs={"workspace_id": workspace.id})).content.decode()
        page = owner_client.get(
            reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": pp.post_id})
        ).content.decode()
        for html in (board, page):
            assert "1,204 views" in html and "average view 4:12 (63% of the video)" in html and "as of" in html
            assert "Refresh" not in html.split("1,204 views")[1][:300]

    def test_a_statistics_only_item_asks_for_one_reconnect(self, posted, owner_client, workspace):
        pp, _ = posted
        _run(FakeYouTube(analytics=False))
        page = owner_client.get(
            reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": pp.post_id})
        ).content.decode()
        assert "900 views" in page and "Reconnect YouTube once" in page
