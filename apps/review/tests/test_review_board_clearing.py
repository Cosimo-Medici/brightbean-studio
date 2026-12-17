# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""The LinkedIn Review board clears itself, and a writer that stopped can't hold a card in Writing.

Runs against the real PostgreSQL test database and through the board page the owner opens.
"""

from __future__ import annotations

import datetime as dt

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import Idea, PlatformPost, Post
from apps.review import ideas, services, tasks
from apps.review.models import IdeaOutput, WorkspaceChatMessage
from apps.social_accounts.models import SocialAccount

from .test_review import linkedin, owner, owner_client, workspace  # noqa: F401 - pytest fixtures are found by name


@pytest.fixture
def x_account(workspace):
    return SocialAccount.objects.create(
        workspace=workspace,
        platform="x",
        account_platform_id="x-1",
        account_name="Eliot on X",
        connection_status="connected",
    )


def _post(workspace, owner, accounts, status, *, days=0, hours=0, published=True):
    at = timezone.now() - dt.timedelta(days=days, hours=hours)
    post = Post.objects.create(workspace=workspace, author=owner, caption=f"{status} {days}d {hours}h")
    for account in accounts:
        pp = PlatformPost.objects.create(post=post, social_account=account)
        sent = at if status == "published" and published else None
        PlatformPost.objects.filter(id=pp.id).update(status=status, published_at=sent)
    Post.objects.filter(id=post.id).update(created_at=at, updated_at=at)
    return post


def _shown(client, workspace) -> str:
    r = client.get(reverse("review:board", kwargs={"workspace_id": workspace.id}))
    assert r.status_code == 200
    return r.content.decode()


@pytest.mark.django_db
class TestBoard:
    def test_posted_cards_leave_after_five_days_and_keep_their_page(self, workspace, owner, owner_client, linkedin):
        kept = _post(workspace, owner, [linkedin], "published", days=5)
        old = _post(workspace, owner, [linkedin], "published", days=6)
        no_time = _post(workspace, owner, [linkedin], "published", days=20, published=False)
        html = _shown(owner_client, workspace)
        assert str(kept.id) in html
        assert str(old.id) not in html and str(no_time.id) not in html
        page = owner_client.get(reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": old.id}))
        assert page.status_code == 200 and Post.objects.filter(id=old.id).exists()

    def test_a_draft_nobody_writes_leaves_writing(self, workspace, owner, owner_client, linkedin):
        live = _post(workspace, owner, [linkedin], "draft", hours=23)
        dead = _post(workspace, owner, [linkedin], "draft", hours=25)
        html = _shown(owner_client, workspace)
        assert str(live.id) in html and str(dead.id) not in html

    def test_tweets_stay_off_the_linkedin_board(self, workspace, owner, owner_client, linkedin, x_account):
        tweet = _post(workspace, owner, [x_account], "published")
        both = _post(workspace, owner, [linkedin, x_account], "published")
        html = _shown(owner_client, workspace)
        assert str(tweet.id) not in html and str(both.id) in html

    def test_work_that_waits_for_the_owner_never_clears(self, workspace, owner, owner_client, linkedin):
        waiting = [_post(workspace, owner, [linkedin], s, days=90) for s in ("pending_review", "scheduled", "failed")]
        html = _shown(owner_client, workspace)
        assert all(str(p.id) in html for p in waiting)

    def test_the_five_days_are_new_york_days(self, workspace, owner, linkedin):
        post = _post(workspace, owner, [linkedin], "published")
        zone = services.posting_days.POSTING_ZONE
        # 11 p.m. on 10 December in New York is 11 December in UTC.
        post.platform_posts.update(published_at=dt.datetime(2026, 12, 10, 23, tzinfo=zone))
        pps = list(post.platform_posts.select_related("social_account"))
        assert services.on_review_board(post, pps, "posted", dt.datetime(2026, 12, 15, 23, 59, tzinfo=zone))
        assert not services.on_review_board(post, pps, "posted", dt.datetime(2026, 12, 16, 0, 1, tzinfo=zone))


@pytest.mark.django_db
class TestStoppedWriter:
    def _writing(self, workspace, owner, linkedin, hours, status="draft"):
        idea = Idea.objects.create(
            workspace=workspace, title="A story", group=ideas.ensure_columns(workspace)[ideas.WRITING]
        )
        ideas.ensure_row(idea, ideas.LINKEDIN)
        post = _post(workspace, owner, [linkedin], status, hours=hours)
        Idea.objects.filter(id=idea.id).update(post=post)
        out = IdeaOutput.objects.create(
            workspace=workspace, idea=idea, format=ideas.LINKEDIN, post=post, status=IdeaOutput.Status.WRITING
        )
        IdeaOutput.objects.filter(id=out.id).update(updated_at=timezone.now() - dt.timedelta(hours=hours))
        return idea, out

    def test_the_hourly_task_returns_the_card_with_try_again(self, workspace, owner, linkedin):
        idea, out = self._writing(workspace, owner, linkedin, 25)
        tasks.run_idea_expiry_cycle.now()
        out.refresh_from_db()
        assert out.status == "failed" and "stopped" in out.failure_reason
        assert Idea.objects.get(id=idea.id).group.name == ideas.WRITE
        assert WorkspaceChatMessage.objects.filter(workspace=workspace, body__contains="Try again").count() == 1
        assert ideas.fail_stopped_posts() == 0
        queued = ideas.retry(Idea.objects.get(id=idea.id), ideas.LINKEDIN, owner)
        assert [o.status for o in queued] == ["queued"]

    def test_a_running_writer_is_left_alone(self, workspace, owner, linkedin):
        _, out = self._writing(workspace, owner, linkedin, 20)
        assert ideas.fail_stopped_posts() == 0
        out.refresh_from_db()
        assert out.status == "writing"

    def test_a_finished_post_is_never_marked_failed(self, workspace, owner, linkedin):
        _, out = self._writing(workspace, owner, linkedin, 30, status="pending_review")
        assert ideas.fail_stopped_posts() == 0
