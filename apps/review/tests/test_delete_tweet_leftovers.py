# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""The command that reports or deletes what the removed Tweets Ideas board left behind (18 December 2026).

Runs against the real PostgreSQL test database. Ideas arrive through the real API, and the daily clearing takes them.
"""

from __future__ import annotations

import datetime as dt
import json

import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone

from apps.composer.models import Idea
from apps.review import ideas
from apps.review.models import IdeaClearing, IdeaOutput, ReviewIdea, Tweet

from .test_idea_clearing import _submit
from .test_ideas import _move
from .test_review import (  # noqa: F401 - pytest fixtures are found by name
    api,
    bluesky,
    linkedin,
    owner,
    owner_client,
    workspace,
)


def _run(capsys, *args):
    call_command("delete_tweet_leftovers", *args)
    return next(iter(json.loads(capsys.readouterr().out)["workspaces"].values()), {})


def _old_tweet_idea(api, owner_client, workspace, batch, *, cleared_days_ago):
    """A daily tweet idea as the hub holds one from before 17 December 2026: discarded, then cleared."""
    idea_id = _submit(api, batch)["ideas"][0]["id"]
    _move(owner_client, workspace, idea_id, "Discarded")
    ReviewIdea.objects.filter(idea_id=idea_id).update(pipeline="tweet", formats=["tweet"])
    IdeaClearing.objects.filter(workspace=workspace).delete()
    assert [c["idea"] for c in ideas.clear_workspace(workspace).cleared] == [idea_id]
    ReviewIdea.objects.filter(idea_id=idea_id).update(cleared_at=timezone.now() - dt.timedelta(days=cleared_days_ago))
    return idea_id


def _tweet(workspace, n, status, days_ago, image=None):
    tweet = Tweet.objects.create(
        workspace=workspace,
        source_id=f"takes:old:{n}",
        batch="old",
        number=n,
        text=f"Tweet {n}",
        status=status,
        image=image,
    )
    Tweet.objects.filter(id=tweet.id).update(created_at=timezone.now() - dt.timedelta(days=days_ago))
    return tweet


@pytest.mark.django_db
class TestTheIdeas:
    def test_the_report_lists_only_tweet_ideas_cleared_long_ago_with_nothing_written_and_deletes_nothing(
        self, api, owner_client, workspace, capsys
    ):
        old = _old_tweet_idea(api, owner_client, workspace, "2026-11-01", cleared_days_ago=31)
        recent = _old_tweet_idea(api, owner_client, workspace, "2026-11-02", cleared_days_ago=29)
        written = _old_tweet_idea(api, owner_client, workspace, "2026-11-03", cleared_days_ago=40)
        IdeaOutput.objects.create(workspace=workspace, idea_id=written, format="tweet", status="written")
        # A LinkedIn idea cleared as long ago is never this command's.
        post_idea = _submit(api, "2026-11-04")["ideas"][0]["id"]
        _move(owner_client, workspace, post_idea, "Discarded")
        IdeaClearing.objects.filter(workspace=workspace).delete()
        ideas.clear_workspace(workspace)
        ReviewIdea.objects.filter(idea_id=post_idea).update(cleared_at=timezone.now() - dt.timedelta(days=60))

        report = _run(capsys, "--ideas")
        assert report["ideas"]["total"] == 1 and report["ideas"]["deleted"] == 0
        assert report["ideas"]["titles"] == ["2026-11-01 story 1"] and "tweets" not in report
        assert set(Idea.objects.values_list("id", flat=True)) >= {
            Idea.objects.get(id=i).id for i in (old, recent, written, post_idea)
        }

    def test_apply_deletes_those_ideas_with_their_rows_and_leaves_the_rest(self, api, owner_client, workspace, capsys):
        old = _old_tweet_idea(api, owner_client, workspace, "2026-11-01", cleared_days_ago=31)
        recent = _old_tweet_idea(api, owner_client, workspace, "2026-11-02", cleared_days_ago=29)
        written = _old_tweet_idea(api, owner_client, workspace, "2026-11-03", cleared_days_ago=40)
        IdeaOutput.objects.create(workspace=workspace, idea_id=written, format="tweet", status="written")
        report = _run(capsys, "--ideas", "--apply")
        assert report["ideas"]["deleted"] == 1
        assert not Idea.objects.filter(id=old).exists() and not ReviewIdea.objects.filter(idea_id=old).exists()
        assert Idea.objects.filter(id__in=[recent, written]).count() == 2
        assert IdeaOutput.objects.filter(idea_id=written).exists()
        # A second run finds nothing, and the research listing still answers.
        assert _run(capsys, "--ideas", "--apply") == {}
        listed = {i["id"] for i in api.get("/api/v1/review/ideas").json()["ideas"]}
        assert recent in listed and old not in listed


@pytest.mark.django_db
class TestTheTweets:
    def test_only_old_discarded_tweets_with_no_idea_and_no_essay_are_taken(self, api, owner_client, workspace, capsys):
        old = _tweet(workspace, 1, "discarded", 15, image=b"png-bytes")
        recent = _tweet(workspace, 2, "discarded", 13)
        posted = _tweet(workspace, 3, "posted", 40)
        waiting = _tweet(workspace, 4, "review", 40)
        from_idea = _tweet(workspace, 5, "discarded", 40)
        idea_id = _submit(api, "2026-11-05")["ideas"][0]["id"]
        IdeaOutput.objects.create(
            workspace=workspace, idea_id=idea_id, format="tweet", status="written", tweet=from_idea
        )

        report = _run(capsys)
        assert report["tweets"]["total"] == 1 and report["tweets"]["texts"] == ["Tweet 1"]
        assert (report["tweets"]["with_a_picture"], report["tweets"]["picture_bytes"]) == (1, 9)
        assert report["tweets"]["deleted"] == 0 and report["ideas"]["total"] == 0
        assert Tweet.objects.filter(workspace=workspace).count() == 5

        assert _run(capsys, "--tweets", "--apply")["tweets"]["deleted"] == 1
        left = set(Tweet.objects.filter(workspace=workspace).values_list("id", flat=True))
        assert left == {recent.id, posted.id, waiting.id, from_idea.id} and old.id not in left
        # A longer wait takes fewer: nothing is older than 60 days.
        assert _run(capsys, "--tweets", "--older-than", "60", "--apply") == {}

    def test_apply_needs_a_class_and_the_wait_is_never_under_the_writers_14_days(self, workspace):
        _tweet(workspace, 1, "discarded", 20)
        with pytest.raises(CommandError, match="Name what to delete"):
            call_command("delete_tweet_leftovers", "--apply")
        with pytest.raises(CommandError, match="14 or more"):
            call_command("delete_tweet_leftovers", "--tweets", "--older-than", "7", "--apply")
        assert Tweet.objects.filter(workspace=workspace).count() == 1
