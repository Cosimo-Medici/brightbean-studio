# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""Every format of one idea from one shared research and argument file, and "Also write as" (EXE-282 phase 6).

A pick of more than one format marks each output as written from the idea's
shared argument. The Mac's post writer runs the argument step first and reports
the gate's result; the hub holds the tweet from a Mac that sends
``shared_argument`` until the gate passes. A failed gate fails every format with
its reason, and one Try again queues them all again. A written post or tweet
offers "Also write as" for the formats not yet written, and links the other
formats of its idea. Runs against the real PostgreSQL test database, through the
real API with a real key and the real pages.
"""

from __future__ import annotations

import datetime as dt
import re

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import Idea
from apps.review import ideas
from apps.review.models import IdeaOutput, ReviewIdea, Tweet, WorkspaceChatMessage, WorkspaceChatRequest

from .test_idea_formats import (
    _board,
    _chat_move,
    _chat_request,
    _claim,
    _column,
    _daily,
    _ideas,
    _move,
    _tweet_row,
    _weekly,
)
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

FOLDER = "/Users/owner/Library/Application Support/cosimo-content/ideas/the-idea"
GATE_REASON = "The sources and the argument didn't pass: the surprise quote isn't on https://example.com/filing-1."


def _report(api, idea_id, status, **body):
    r = _post_json(api, f"/api/v1/review/ideas/{idea_id}/argument", {"status": status, **body})
    assert r.status_code == 200, r.content
    return r.json()["idea"]


def _two_format_pick(api, owner_client, workspace):
    idea_id = _ideas(api, "2026-12-07", [_weekly(1, suggested_formats=["linkedin", "tweet"])])[0]["id"]
    _chat_move(owner_client, api, workspace, idea_id, "write 1 as a post and a tweet", ["linkedin", "tweet"])
    return idea_id


def _write_tweet(api, job, written_from=None):
    body = {"claim_token": job["output"]["claim_token"], "tweet": _tweet_row()}
    if written_from:
        body["written_from"] = written_from
    r = _post_json(api, f"/api/v1/review/outputs/{job['output']['id']}/tweet", body)
    assert r.status_code == 200, r.content
    return r.json()


def _item_page(owner_client, workspace, post):
    url = reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": post.id})
    return owner_client.get(url).content.decode()


def _tweets_page(owner_client, workspace):
    return owner_client.get(reverse("review:tweets", kwargs={"workspace_id": workspace.id})).content.decode()


def _also_url(workspace, idea_id, fmt):
    return reverse("composer:idea_also", kwargs={"workspace_id": workspace.id, "idea_id": idea_id, "fmt": fmt})


def _written_post(api, owner_client, workspace, linkedin, idea_id):
    """Write the idea's LinkedIn post as the Mac does: claim the request, link the placeholder, submit it ready."""
    chat_job = _claim(api, kinds=["chat"])
    request_id = chat_job["request"]["id"]
    post = _submit(api, linkedin, source_id=f"chat:{request_id}:1", ready=False)
    _post_json(api, f"/api/v1/review/chat/ideas/{idea_id}/move", {"request_id": request_id, "post_id": str(post.id)})
    _submit(api, linkedin, source_id=f"chat:{request_id}:1", ready=True, written_from="argument")
    return post


@pytest.mark.django_db
class TestOneArgumentForEveryFormat:
    def test_a_two_format_pick_holds_the_tweet_until_the_argument_passes(self, api, owner_client, workspace):
        idea_id = _two_format_pick(api, owner_client, workspace)
        outs = {o.format: o for o in IdeaOutput.objects.filter(idea_id=idea_id)}
        assert outs["linkedin"].uses_argument is True and outs["tweet"].uses_argument is True
        # The post writer claims its request and starts the argument step.
        _claim(api, kinds=["chat"])
        _report(api, idea_id, "running", folder=FOLDER)
        assert "Your Mac is checking the sources and the argument first." in _board(owner_client, workspace)
        # A Mac that writes from the shared file gets no tweet while the post writer builds the file.
        assert _claim(api, kinds=["write"], shared_argument=True) is None
        assert "Waits for the sources and the argument." in _board(owner_client, workspace)
        # The gate passes: the hub records the folder, and the tweet is the Mac's to write.
        reported = _report(api, idea_id, "passed", folder=FOLDER)
        assert (reported["argument_status"], reported["topic_folder"]) == ("passed", FOLDER)
        job = _claim(api, kinds=["write"], shared_argument=True)
        assert job["output"]["format"] == "tweet" and job["output"]["uses_argument"] is True
        assert (job["idea"]["argument_status"], job["idea"]["topic_folder"]) == ("passed", FOLDER)
        # The argument already exists, so the claim lasts the usual hour.
        out = IdeaOutput.objects.get(id=job["output"]["id"])
        assert out.claim_expires_at - out.claimed_at == dt.timedelta(hours=1)
        _write_tweet(api, job, written_from="argument")
        assert IdeaOutput.objects.get(id=out.id).written_from == "argument"

    def test_an_older_mac_still_gets_the_tweet_at_once(self, api, owner_client, workspace):
        idea_id = _two_format_pick(api, owner_client, workspace)
        _claim(api, kinds=["chat"])
        job = _claim(api, kinds=["write"])
        assert job["idea"]["id"] == idea_id
        # An unknown written_from, as no Mac sends, is not recorded.
        _write_tweet(api, job, written_from="memory")
        assert IdeaOutput.objects.get(id=job["output"]["id"]).written_from is None

    def test_a_one_format_pick_is_not_written_from_the_shared_argument(self, api, owner_client, workspace):
        idea_id = _ideas(api, "2026-12-08-am", [_daily(1)], "daily")[0]["id"]
        _move(owner_client, workspace, idea_id, "Write these")
        job = _claim(api, kinds=["write"], shared_argument=True)
        assert job["output"]["uses_argument"] is False
        _write_tweet(api, job, written_from="research")
        assert IdeaOutput.objects.get(idea_id=idea_id).written_from == "research"

    def test_a_post_records_that_it_was_written_from_the_argument(self, api, owner_client, workspace, linkedin):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        _move(owner_client, workspace, idea_id, "Write these")
        _written_post(api, owner_client, workspace, linkedin, idea_id)
        out = IdeaOutput.objects.get(idea_id=idea_id)
        assert (out.status, out.written_from) == ("written", "argument")


@pytest.mark.django_db
class TestTheGateFailsEveryFormat:
    def test_a_failed_gate_fails_both_formats_and_one_try_again_queues_both(self, api, owner_client, workspace):
        idea_id = _two_format_pick(api, owner_client, workspace)
        claimed = _claim(api, kinds=["chat"])["request"]
        first_request = claimed["id"]
        # The Mac answers the request once the post writer starts.
        done = _post_json(
            api,
            f"/api/v1/review/chat/{first_request}/complete",
            {"claim_token": claimed["claim_token"], "reply": "Writing it.", "changed": True},
        )
        assert done.status_code == 200, done.content
        _report(api, idea_id, "running", folder=FOLDER)
        _report(api, idea_id, "failed", folder=FOLDER, reason=GATE_REASON)
        outs = {o.format: o for o in IdeaOutput.objects.filter(idea_id=idea_id)}
        for out in outs.values():
            assert (out.status, out.failure_reason, out.failed_step) == ("failed", GATE_REASON, "argument")
        assert _column(idea_id) == "Write these"
        html = _board(owner_client, workspace)
        assert html.count(f"Not written: {GATE_REASON}".replace("'", "&#x27;")) == 2 and "Try again" in html
        message = WorkspaceChatMessage.objects.filter(body__contains=GATE_REASON).get()
        assert message.body.startswith('The LinkedIn post and the tweet from the idea "Anthropic story 1')
        assert message.body.endswith("Press Try again on the card to check the sources and the argument again.")
        # Nothing is claimable: the tweet failed with the post.
        assert _claim(api, kinds=["chat", "write"], shared_argument=True) is None

        # Try again on the tweet queues both formats, and clears the gate's result.
        retry_url = reverse(
            "composer:idea_output_retry", kwargs={"workspace_id": workspace.id, "idea_id": idea_id, "fmt": "tweet"}
        )
        assert owner_client.post(retry_url, HTTP_HX_REQUEST="true").status_code == 200
        outs = {o.format: o for o in IdeaOutput.objects.filter(idea_id=idea_id)}
        assert {o.status for o in outs.values()} == {"queued"}
        assert {o.failed_step for o in outs.values()} == {None}
        assert ReviewIdea.objects.get(idea_id=idea_id).argument_status is None
        # One new post request runs the argument step once; the tweet waits for it again.
        requests = WorkspaceChatRequest.objects.filter(idea_id=idea_id, status="queued")
        assert requests.count() == 1 and str(requests.get().id) != first_request
        assert _claim(api, kinds=["write"], shared_argument=True) is None
        assert _claim(api, kinds=["chat"])["request"]["idea"]["id"] == idea_id

    def test_a_report_needs_a_known_state_and_a_reason_for_a_failure(self, api, owner_client, workspace):
        idea_id = _two_format_pick(api, owner_client, workspace)
        bad = _post_json(api, f"/api/v1/review/ideas/{idea_id}/argument", {"status": "maybe"})
        assert bad.status_code == 422
        silent = _post_json(api, f"/api/v1/review/ideas/{idea_id}/argument", {"status": "failed"})
        assert silent.status_code == 422
        assert set(IdeaOutput.objects.filter(idea_id=idea_id).values_list("status", flat=True)) == {"queued"}


@pytest.mark.django_db
class TestAlsoWriteAs:
    def test_the_written_card_offers_the_formats_not_yet_written_with_the_essay(self, api, owner_client, workspace):
        idea_id = _ideas(api, "2026-12-08-am", [_daily(1)], "daily")[0]["id"]
        _move(owner_client, workspace, idea_id, "Write these")
        _write_tweet(api, _claim(api, kinds=["write"]), written_from="research")
        assert _column(idea_id) == "Written"
        html = _board(owner_client, workspace)
        assert "Produce LinkedIn post" in html and 'data-also-format="linkedin"' in html
        assert 'data-also-format="tweet"' not in html and "Produce tweet" not in html
        assert 'data-also-format="essay"' in html and "Also write as" not in html
        # A tweet-only idea has no shared file: the Mac runs the argument step first.
        assert "Your Mac checks the sources and the argument from the idea&#x27;s research first" in html

        r = owner_client.post(_also_url(workspace, idea_id, "linkedin"), HTTP_HX_REQUEST="true")
        assert r.status_code == 200 and r["HX-Trigger"] == "ideas-board-changed"
        out = IdeaOutput.objects.get(idea_id=idea_id, format="linkedin")
        assert (out.status, out.uses_argument) == ("queued", True)
        assert out.request_id and WorkspaceChatRequest.objects.get(id=out.request_id).idea_id == out.idea_id
        # The tweet stays Written on its own board, and the post is being written on its board.
        assert _column(idea_id) == "Written"
        assert ideas.payload(Idea.objects.prefetch_related("outputs", "essays__piece_jobs").get(id=idea_id))[
            "columns"
        ] == {"tweet": "Written", "linkedin": "Write these"}
        assert ReviewIdea.objects.get(idea_id=idea_id).pipeline == "tweet"
        # A second press is refused: the post is being written.
        again = owner_client.post(_also_url(workspace, idea_id, "linkedin"), HTTP_HX_REQUEST="true")
        assert again.status_code == 409
        # Essay queues one essay job (phase 7). The written tweet stays as it is.
        assert owner_client.post(_also_url(workspace, idea_id, "essay"), HTTP_HX_REQUEST="true").status_code == 200
        essay_out = IdeaOutput.objects.get(idea_id=idea_id, format="essay")
        assert (essay_out.status, essay_out.uses_argument) == ("queued", True) and essay_out.not_before is None
        assert IdeaOutput.objects.get(idea_id=idea_id, format="tweet").status == "written"

    def test_a_written_posts_page_offers_a_tweet_from_the_shared_argument(self, api, owner_client, workspace, linkedin):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        _move(owner_client, workspace, idea_id, "Write these")
        post = _written_post(api, owner_client, workspace, linkedin, idea_id)
        _report(api, idea_id, "passed", folder=FOLDER)
        html = _item_page(owner_client, workspace, post)
        assert "Produce tweet" in html and 'data-also-format="tweet"' in html
        assert 'data-also-format="essay"' in html and "Produce essay" in html and "data-also-written" not in html
        assert "from the research and argument behind this idea, so it states the same facts" in html

        page = reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": post.id})
        r = owner_client.post(_also_url(workspace, idea_id, "tweet"), {"next": page})
        assert r.status_code == 302 and r["Location"] == page
        out = IdeaOutput.objects.get(idea_id=idea_id, format="tweet")
        assert (out.status, out.uses_argument) == ("queued", True)
        # The post is written, so nothing builds the file for the tweet: the Mac claims it at once.
        job = _claim(api, kinds=["write"], shared_argument=True)
        assert job["output"]["id"] == str(out.id) and job["idea"]["topic_folder"] == FOLDER
        html = _item_page(owner_client, workspace, post)
        assert "The tweet is being written." in html and "Started the tweet." in html
        _write_tweet(api, job, written_from="argument")
        assert _column(idea_id) == "Written"

    def test_a_tweets_card_offers_a_post_and_the_two_link_to_each_other(self, api, owner_client, workspace, linkedin):
        idea_id = _ideas(api, "2026-12-08-am", [_daily(1)], "daily")[0]["id"]
        _move(owner_client, workspace, idea_id, "Write these")
        _write_tweet(api, _claim(api, kinds=["write"]), written_from="research")
        tweet = Tweet.objects.get(workspace=workspace)
        page = _tweets_page(owner_client, workspace)
        assert "Produce LinkedIn post" in page and 'data-also-format="linkedin"' in page
        back = reverse("review:tweets", kwargs={"workspace_id": workspace.id}) + f"#tweet-{tweet.id}"
        assert f'value="{back}"' in page

        # A page on another site is never the way back. This idea's own type is a tweet, which has no Ideas board,
        # so the answer goes to the Tweets page.
        r = owner_client.post(_also_url(workspace, idea_id, "linkedin"), {"next": "https://example.com/"})
        assert r.status_code == 302
        assert r["Location"] == reverse("review:tweets", kwargs={"workspace_id": workspace.id})
        post = _written_post(api, owner_client, workspace, linkedin, idea_id)
        assert _column(idea_id) == "Written"
        # The tweet's card links the post, and the post's page links the tweet.
        item_url = reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": post.id})
        page = _tweets_page(owner_client, workspace)
        assert "Also written as:" in page and f'href="{item_url}" data-sibling="linkedin"' in page
        html = _item_page(owner_client, workspace, post)
        assert f'href="{back}" data-sibling="tweet"' in html
        # Both formats exist: only the essay is left to offer.
        for where in (html, _board(owner_client, workspace)):
            assert 'data-also-format="essay"' in where
            assert 'data-also-format="linkedin"' not in where and 'data-also-format="tweet"' not in where

    def test_a_tweet_from_a_linkedin_idea_lands_on_the_tweets_page_and_links_the_ideas_own_board(
        self, api, owner_client, workspace
    ):
        """Tweets have no Ideas board (18 December 2026). Tweet is still a format: the chat writes a LinkedIn idea as
        a tweet, the idea keeps its place on the LinkedIn posts board, and the tweet's card links that board."""
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        res = _chat_move(owner_client, api, workspace, idea_id, "write 1 as a tweet", ["tweet"])
        assert [(o["format"], o["status"]) for o in res["outputs"]] == [("tweet", "queued")]
        assert res["idea"]["pipeline"] == "linkedin" and _column(idea_id) == "Ideas"
        job = _claim(api, kinds=["write"])
        assert job["output"]["format"] == "tweet" and job["idea"]["id"] == idea_id
        _write_tweet(api, job, written_from="research")

        tweet = Tweet.objects.get(workspace=workspace)
        assert IdeaOutput.objects.get(idea_id=idea_id, format="tweet").tweet_id == tweet.id
        page = _tweets_page(owner_client, workspace)
        assert f'id="tweet-{tweet.id}"' in page and "Two buyers took 39% of Nvidia" in page
        board = reverse("composer:ideas_linkedin", kwargs={"workspace_id": workspace.id})
        link = re.search(r'<a [^>]*data-tweet-idea href="([^"]+)">([^<]+)</a>', page)
        assert link and link.group(1) == board and "Anthropic story 1" in link.group(2)
        assert "/ideas/tweets/" not in page
        # The link works: it opens the LinkedIn posts board, where the idea's card still is.
        opened = owner_client.get(link.group(1))
        assert opened.status_code == 200 and 'id="kanban-board"' in opened.content.decode()
        assert "Anthropic story 1" in _board(owner_client, workspace, "linkedin")
        # The card offers the idea's own type, and the chat says where the tweet is.
        assert "Produce LinkedIn post" in page
        assert WorkspaceChatMessage.objects.filter(
            workspace=workspace, body__contains="is ready to review on the Tweets page"
        ).exists()

    def test_a_tweet_from_a_tweet_idea_names_the_idea_without_a_link(self, api, owner_client, workspace):
        """An idea whose own type is a tweet shows on no board, so its tweet names the idea in plain text."""
        idea_id = _ideas(api, "2026-12-08-am", [_daily(1)], "daily")[0]["id"]
        _move(owner_client, workspace, idea_id, "Write these")
        _write_tweet(api, _claim(api, kinds=["write"]), written_from="research")
        page = _tweets_page(owner_client, workspace)
        assert re.search(r"<span [^>]*data-tweet-idea>From the idea [^<]*Nvidia story 1[^<]*</span>", page)
        assert not re.search(r"<a [^>]*data-tweet-idea", page) and "/ideas/tweets/" not in page

    def test_items_with_no_idea_behind_them_show_no_action(self, api, owner_client, workspace, linkedin):
        post = _submit(api, linkedin, source_id="old-post")
        html = _item_page(owner_client, workspace, post)
        assert "data-also-format" not in html and "data-idea-related" not in html
        r = _post_json(api, "/api/v1/review/tweets", {"tweets": [{"source_id": "tweets:old:1", **_tweet_row()}]})
        assert r.status_code == 200, r.content
        page = _tweets_page(owner_client, workspace)
        assert "data-also-format" not in page and "data-idea-related" not in page

    def test_a_post_still_being_written_offers_nothing(self, api, owner_client, workspace, linkedin):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        _move(owner_client, workspace, idea_id, "Write these")
        request_id = _claim(api, kinds=["chat"])["request"]["id"]
        post = _submit(api, linkedin, source_id=f"chat:{request_id}:1", ready=False)
        _post_json(
            api, f"/api/v1/review/chat/ideas/{idea_id}/move", {"request_id": request_id, "post_id": str(post.id)}
        )
        html = _item_page(owner_client, workspace, post)
        assert "data-idea-related" in html and "data-also-format" not in html

    def test_an_older_post_whose_folder_is_gone_builds_the_argument_in_the_tweets_own_job(
        self, api, owner_client, workspace, linkedin
    ):
        # A post written before outputs existed: the idea links it, and the hub has no report of a folder.
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        post = _submit(api, linkedin, source_id="old-written")
        IdeaOutput.objects.filter(idea_id=idea_id).delete()
        Idea.objects.filter(id=idea_id).update(post=post, group=ideas.ensure_columns(workspace)["Written"])
        html = _item_page(owner_client, workspace, post)
        assert "Your Mac checks the sources and the argument from the idea&#x27;s research first" in html
        page = reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": post.id})
        owner_client.post(_also_url(workspace, idea_id, "tweet"), {"next": page})
        # The older post now has its output, so the card counts it written, and the tweet is queued.
        assert IdeaOutput.objects.get(idea_id=idea_id, format="linkedin").status == "written"
        assert _column(idea_id) == "Written"
        assert ideas.board_column(Idea.objects.prefetch_related("outputs", "essays").get(id=idea_id), "tweet") == (
            "Write these"
        )
        job = _claim(api, kinds=["write"], shared_argument=True)
        out = IdeaOutput.objects.get(id=job["output"]["id"])
        # The tweet's own job runs the argument step, which takes hours: the claim lasts four.
        assert out.claim_expires_at - out.claimed_at == dt.timedelta(hours=4)
        assert job["idea"]["argument_status"] is None
        # The Mac reports that the folder it recorded is gone, then builds it again.
        assert _report(api, idea_id, "missing")["argument_status"] == "missing"


@pytest.mark.django_db
class TestTheChat:
    def test_the_chat_writes_a_written_idea_in_another_format(self, api, owner_client, workspace, linkedin):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        _move(owner_client, workspace, idea_id, "Write these")
        _written_post(api, owner_client, workspace, linkedin, idea_id)
        request_id = _chat_request(owner_client, api, workspace, "also write the Anthropic post as a tweet")
        r = _post_json(api, f"/api/v1/review/chat/ideas/{idea_id}/also", {"request_id": request_id, "format": "tweet"})
        assert r.status_code == 200, r.content
        body = r.json()
        assert body["outcome"].startswith("Queued the tweet.")
        assert [o["format"] for o in body["outputs"] if o["status"] == "queued"] == ["tweet"]
        # A repeat is refused.
        again = _post_json(
            api, f"/api/v1/review/chat/ideas/{idea_id}/also", {"request_id": request_id, "format": "tweet"}
        )
        assert again.status_code == 409
        essay = _post_json(
            api, f"/api/v1/review/chat/ideas/{idea_id}/also", {"request_id": request_id, "format": "essay"}
        )
        assert essay.status_code == 200, essay.content
        assert [o["format"] for o in essay.json()["outputs"] if o["status"] == "queued"] == ["essay", "tweet"]

    def test_the_calendar_numbers_the_tweets_so_tweet_3_names_one(self, api, owner_client, workspace):
        rows = _ideas(api, "2026-12-08-am", [_daily(n) for n in (1, 2, 3)], "daily")
        for row in rows:
            _move(owner_client, workspace, row["id"], "Write these")
        for _ in rows:
            _write_tweet(api, _claim(api, kinds=["write"]))
        cal = api.get("/api/v1/review/chat/calendar")
        assert cal.status_code == 200, cal.content
        listed = cal.json()["tweets"]
        assert [t["n"] for t in listed] == [1, 2, 3]
        assert {t["idea_id"] for t in listed} == {r["id"] for r in rows}
        # "Tweet 3" is the third on the Tweets page; its idea is the one the chat writes as a post.
        third = Tweet.objects.get(id=listed[2]["id"])
        assert IdeaOutput.objects.get(tweet=third).idea_id == Idea.objects.get(id=listed[2]["idea_id"]).id
        request_id = _chat_request(owner_client, api, workspace, "turn tweet 3 into a post")
        r = _post_json(
            api,
            f"/api/v1/review/chat/ideas/{listed[2]['idea_id']}/also",
            {"request_id": request_id, "format": "linkedin"},
        )
        assert r.status_code == 200, r.content
        out = IdeaOutput.objects.get(idea_id=listed[2]["idea_id"], format="linkedin")
        assert out.uses_argument is True and out.request_id is not None
        assert timezone.now() - out.created_at < dt.timedelta(minutes=1)
