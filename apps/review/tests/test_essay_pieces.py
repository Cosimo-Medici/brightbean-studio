# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""An essay whose introduction post or tweet the Mac couldn't write (EXE-282, 8 December 2026).

The essay is written all the same. The hub records the missing piece with its reason, the essay page and the
Ideas board's Written card show "Tweet: not written. <reason>" with Try again, and Try again queues the job kind
``piece``, which writes only that piece. The essay schedules and publishes with a piece missing.
"""

from __future__ import annotations

import html as html_lib

import pytest
from django.urls import reverse

from apps.review import essays, services
from apps.review.models import Essay, EssayPieceJob, IdeaOutput, Tweet, WorkspaceChatMessage

from .test_essays import PH, _essay_idea, _essay_url, _intro_post, _page, _release, _write_essay
from .test_idea_formats import _board, _chat_request, _claim
from .test_review import (  # noqa: F401 - pytest fixtures are found by name
    _post_json,
    api,
    bluesky,
    linkedin,
    owner,
    owner_client,
    workspace,
)

REASON = "No tweet was shown: 3 drafts failed the voice check (it reads like a press release)."


def _no_tweet(api_client, client, ws, account):
    """An essay written with its tweet missing, as the Mac sends it when the tweet writer fails."""
    idea_id = _essay_idea(api_client, client, ws)
    essay, post, cartoon = _write_essay(api_client, account, ws, idea_id, missing={"tweet": REASON})
    return idea_id, essay, post, cartoon


def _piece_job(api_client):
    job = _claim(api_client, kinds=["piece"])
    assert job is not None and job["kind"] == "piece"
    return job


@pytest.mark.django_db
class TestTheEssayArrivesWithAPieceMissing:
    def test_a_missing_tweet_leaves_the_essay_written_with_the_reason(self, api, owner_client, workspace, linkedin):
        idea_id, essay, post, cartoon = _no_tweet(api, owner_client, workspace, linkedin)
        out = IdeaOutput.objects.get(essay=essay)
        assert out.status == "written"
        assert essay.intro_tweet_id is None and essay.intro_post_id == post.id and essay.cartoon_id == cartoon.id
        assert essay.missing_pieces == {"tweet": REASON}
        assert not Tweet.objects.filter(workspace=workspace).exists()
        chat_line = WorkspaceChatMessage.objects.get(body__contains="is ready to review").body
        assert "with the LinkedIn post that introduces it." in chat_line
        assert f"The tweet wasn't written: {REASON}" in chat_line and "Press Try again" in chat_line
        # The essay page: "Tweet: not written. <reason>" and Try again, and the post as usual.
        page = _page(owner_client, _essay_url(workspace, essay))
        row = page.split("data-intro-missing")[1].split("</li>")[0]
        assert "Tweet:" in row and f"not written. {REASON}" in row and "data-piece-retry" in row
        assert "Open the LinkedIn post" in page
        # The tweet board shows the same line with Try again, and says the idea comes from the essay.
        board = html_lib.unescape(_board(owner_client, workspace, "tweet"))
        assert "From the essay" in board
        card = board.split('data-format="tweet"')[1].split("</li>")[0]
        assert "Tweet:" in card and f"Not written: {REASON}" in card and "data-piece-retry" in card
        # The chat's essay list names the missing piece.
        listed = api.get("/api/v1/review/essays").json()["essays"]
        assert [e["missing_pieces"] for e in listed if e["id"] == str(essay.id)] == [{"tweet": REASON}]

    def test_a_missing_post_and_both_missing(self, api, owner_client, workspace, linkedin):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, post, _ = _write_essay(api, linkedin, workspace, idea_id, missing={"post": "GPT stopped."})
        assert post is None and essay.intro_post_id is None and essay.intro_tweet_id is not None
        assert essay.missing_pieces == {"post": "GPT stopped."}
        page = _page(owner_client, _essay_url(workspace, essay))
        assert "LinkedIn post:" in page and "not written. GPT stopped." in page and "Open the tweet" in page
        idea2 = _essay_idea(api, owner_client, workspace, n=2)
        both, _, _ = _write_essay(
            api, linkedin, workspace, idea2, title="Second essay", missing={"post": "A.", "tweet": "B."}
        )
        assert (both.intro_post_id, both.intro_tweet_id) == (None, None)
        assert both.missing_pieces == {"post": "A.", "tweet": "B."}
        assert WorkspaceChatMessage.objects.filter(
            body__contains='"Second essay" is ready to review on the Essays page.'
        ).exists()

    def test_a_piece_listed_as_missing_and_sent_is_refused(self, api, owner_client, workspace, linkedin):
        idea_id = _essay_idea(api, owner_client, workspace)
        _release(idea_id)
        job = _claim(api, kinds=["write"], shared_argument=True, essays=True)
        body = {
            "claim_token": job["output"]["claim_token"],
            "essay": {"title": "T", "subtitle": "S", "body": "B"},
            "tweet": {"text": f"Read it. {PH}"},
            "missing": [{"piece": "tweet", "reason": "x"}],
        }
        r = _post_json(api, f"/api/v1/review/outputs/{job['output']['id']}/essay", body)
        assert r.status_code == 422 and "Send one or the other" in r.content.decode()
        body.pop("tweet")
        body["missing"] = [{"piece": "cartoon", "reason": "x"}]
        r = _post_json(api, f"/api/v1/review/outputs/{job['output']['id']}/essay", body)
        assert r.status_code == 422 and '"post" or "tweet"' in r.json()["detail"]
        # Without the missing field, a tweet that isn't sent was never requested: the essay is accepted (EXE-328).
        body.pop("missing")
        r = _post_json(api, f"/api/v1/review/outputs/{job['output']['id']}/essay", body)
        assert r.status_code == 200, r.content
        essay = Essay.objects.get()
        assert (essay.intro_post_id, essay.intro_tweet_id, essay.missing_pieces) == (None, None, None)


@pytest.mark.django_db
class TestTryAgain:
    def test_try_again_writes_only_the_tweet(self, api, owner, owner_client, workspace, linkedin):
        _, essay, _, cartoon = _no_tweet(api, owner_client, workspace, linkedin)
        # An older Mac that doesn't ask for the kind "piece" never gets the job.
        r = owner_client.post(_essay_url(workspace, essay, "piece"), {"piece": "tweet"}, follow=True)
        assert "Your Mac writes the tweet again" in html_lib.unescape(r.content.decode())
        owner_client.post(_essay_url(workspace, essay, "piece"), {"piece": "tweet"})
        assert EssayPieceJob.objects.filter(essay=essay, status="queued").count() == 1
        assert _claim(api, kinds=["write", "essay", "publish"]) is None
        page = _page(owner_client, _essay_url(workspace, essay))
        row = page.split("data-intro-missing")[1].split("</li>")[0]
        assert "Your Mac is writing it again" in row and "data-piece-retry" not in row
        # The Mac claims it with the essay, its cartoon, and the idea.
        job = _piece_job(api)
        assert job["job"]["piece"] == "tweet" and job["essay"]["id"] == str(essay.id)
        assert job["essay"]["cartoon_media_id"] == str(cartoon.id) and job["essay"]["body"] == essay.body
        assert job["idea"]["id"] == str(essay.idea_id)
        assert _claim(api, kinds=["piece"]) is None  # one claim at a time
        # The tweet goes in for review; nothing is scheduled.
        url = f"/api/v1/review/essays/{essay.id}/pieces/{job['job']['id']}/written"
        bad = _post_json(api, url, {"claim_token": job["job"]["claim_token"], "tweet": {"text": "No link"}})
        assert bad.status_code == 422 and PH in bad.content.decode()
        r = _post_json(
            api,
            url,
            {"claim_token": job["job"]["claim_token"], "tweet": {"text": f"The floor protects Amazon. {PH}"}},
        )
        assert r.status_code == 200, r.content
        essay.refresh_from_db()
        tweet = Tweet.objects.get(id=essay.intro_tweet_id)
        assert tweet.status == "review" and tweet.source_id == f"idea:{essay.idea_id}:essay-tweet"
        assert essay.missing_pieces is None and essay.cartoon_id == cartoon.id
        assert EssayPieceJob.objects.get(id=job["job"]["id"]).status == "done"
        assert r.json()["essay"]["missing_pieces"] == {}
        page = _page(owner_client, _essay_url(workspace, essay))
        assert "data-intro-missing" not in page and "Open the tweet" in page
        assert WorkspaceChatMessage.objects.filter(body__contains="is written. It's on the Tweets page").exists()
        # A second Try again is refused now that the tweet is written.
        r = owner_client.post(_essay_url(workspace, essay, "piece"), {"piece": "tweet"}, follow=True)
        assert "The tweet that introduces this essay is written." in html_lib.unescape(r.content.decode())

    def test_a_failed_try_again_shows_the_new_reason(self, api, owner_client, workspace, linkedin):
        _, essay, _, _ = _no_tweet(api, owner_client, workspace, linkedin)
        essays.retry_piece(essay, "tweet")
        job = _piece_job(api)
        url = f"/api/v1/review/essays/{essay.id}/pieces/{job['job']['id']}/failed"
        r = _post_json(api, url, {"claim_token": job["job"]["claim_token"], "reason": "GPT stopped again."})
        assert r.status_code == 200, r.content
        essay.refresh_from_db()
        assert essay.missing_pieces == {"tweet": "GPT stopped again."}
        page = _page(owner_client, _essay_url(workspace, essay))
        row = page.split("data-intro-missing")[1].split("</li>")[0]
        assert "not written. GPT stopped again." in row and "data-piece-retry" in row
        # A stale claim is refused.
        again = _post_json(api, url, {"claim_token": job["job"]["claim_token"], "reason": "x"})
        assert again.status_code == 409

    def test_the_post_written_again_after_the_essay_is_published_gets_the_address(
        self, api, owner, owner_client, workspace, linkedin
    ):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, _, cartoon = _write_essay(api, linkedin, workspace, idea_id, missing={"post": "GPT stopped."})
        essays.schedule(essay, owner)
        url = "https://eliot.substack.com/p/floor"
        _, outcomes = essays.published(Essay.objects.get(id=essay.id), owner, substack_url=url)
        assert len(outcomes) == 1  # only the tweet, which stays in review
        # The board card's Try again queues the post.
        r = owner_client.post(
            reverse(
                "composer:idea_piece_retry", kwargs={"workspace_id": workspace.id, "idea_id": idea_id, "piece": "post"}
            ),
            HTTP_HX_REQUEST="true",
        )
        assert r.status_code == 200
        job = _piece_job(api)
        assert job["job"]["piece"] == "post"
        post = _intro_post(api, linkedin, idea_id, cartoon.id)
        r = _post_json(
            api,
            f"/api/v1/review/essays/{essay.id}/pieces/{job['job']['id']}/written",
            {"claim_token": job["job"]["claim_token"], "intro_post_id": str(post.id)},
        )
        assert r.status_code == 200, r.content
        essay.refresh_from_db()
        assert essay.intro_post_id == post.id and essay.missing_pieces is None
        post.refresh_from_db()
        pp = post.platform_posts.get()
        assert url in pp.effective_caption and PH not in pp.effective_caption
        assert pp.status == "pending_review"  # written, not scheduled


@pytest.mark.django_db
class TestScheduleAndPublishWithAPieceMissing:
    def test_the_essay_schedules_and_publishes_without_its_tweet(self, api, owner, owner_client, workspace, linkedin):
        _, essay, post, _ = _no_tweet(api, owner_client, workspace, linkedin)
        essay = essays.schedule(essay, owner)
        assert essay.status == "scheduled"
        services.schedule_post(post, owner)
        url = "https://eliot.substack.com/p/floor"
        r = owner_client.post(_essay_url(workspace, essay, "published"), {"substack_url": url}, follow=True)
        assert r.status_code == 200
        essay.refresh_from_db()
        assert (essay.status, essay.substack_url) == ("published", url)
        post.refresh_from_db()
        pp = post.platform_posts.get()
        assert pp.status == "scheduled" and url in pp.effective_caption
        assert essay.missing_pieces == {"tweet": REASON}
        page = _page(owner_client, _essay_url(workspace, essay))
        assert f"not written. {REASON}" in page and "data-piece-retry" in page


@pytest.mark.django_db
class TestTheChat:
    def test_write_the_essays_tweet_again(self, api, owner_client, workspace, linkedin):
        _, essay, _, _ = _no_tweet(api, owner_client, workspace, linkedin)
        rid = _chat_request(owner_client, api, workspace, "write the essay's tweet again")
        r = _post_json(api, f"/api/v1/review/chat/essays/{essay.id}/piece", {"request_id": rid, "piece": "tweet"})
        assert r.status_code == 200, r.content
        assert "Your Mac writes the tweet" in r.json()["outcome"] and "reuses the essay" in r.json()["outcome"]
        assert EssayPieceJob.objects.filter(essay=essay, piece="tweet", status="queued").exists()
        bad = _post_json(api, f"/api/v1/review/chat/essays/{essay.id}/piece", {"request_id": rid, "piece": "post"})
        assert bad.status_code == 409 and "is written" in bad.content.decode()
