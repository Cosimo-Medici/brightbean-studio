# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""One ideas queue for every format (EXE-282 phase 5).

Ideas from the Sunday research and the two daily runs land in the same Ideas
column, each with its origin, the formats the research suggests, and the
formats the owner ticked. A move to Write these queues one writing job per
ticked format. Runs against the real PostgreSQL test database, through the real
API with a real key and the real board views.
"""

from __future__ import annotations

import datetime as dt
import importlib

import pytest
from django.apps import apps as django_apps
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import Idea, IdeaGroup
from apps.review import ideas
from apps.review.models import IdeaOutput, ReviewIdea, Tweet, WorkspaceChatMessage, WorkspaceChatRequest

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

backfill_module = importlib.import_module("apps.review.migrations.0010_idea_outputs_backfill")


def _weekly(n, **extra):
    return {
        "headline": f"Anthropic story {n}, December 2026",
        "headliner": ["Anthropic", "Amazon"],
        "kind": "followed",
        "why_it_matters": "Fund managers hold the debt.",
        "common_take": f"Everyone says thing {n}.",
        "common_take_examples": [],
        "surprise": f"The filing says the opposite, {n}.",
        "surprise_quote": "at least $110 billion",
        "surprise_url": f"https://example.com/filing-{n}",
        "angle": f"Amazon gains either way, {n}. Anthropic's investors pay.",
        "sources": [{"title": "Filing", "url": f"https://example.com/filing-{n}"}],
        **extra,
    }


def _daily(n, **extra):
    return {
        "headline": f"Nvidia story {n}",
        "headliner": ["Nvidia"],
        "story": f"Nvidia story {n}",
        "happened": "2026-12-08 9:00 a.m. EST",
        "kind": None,
        "why_it_matters": "Two buyers carry the demand.",
        "common_take": "Demand is broad.",
        "common_take_examples": [],
        "surprise": "Two customers made 39% of revenue.",
        "surprise_quote": "39%",
        "surprise_url": "https://example.com/10q",
        "angle": "The demand is two buyers.",
        "reasoning": "Two buyers, so a pause by either moves the stock.",
        "reader_payoff": "Concentration, not breadth.",
        "sources": [{"title": "10-Q", "url": "https://example.com/10q"}],
        "news_date": "2026-12-08",
        "expires_on": "2026-12-10",
        "expires_reason": "The quarter's numbers are old news by Thursday.",
        "suggested_formats": ["tweet"],
        "formats_reason": "One sharp fact and a short take.",
        **extra,
    }


def _ideas(api, batch, rows, origin=None):
    body = {"batch": batch, "ideas": rows, **({"origin": origin} if origin else {})}
    r = _post_json(api, "/api/v1/review/ideas", body)
    assert r.status_code == 200, r.content
    return r.json()["ideas"]


def _move(owner_client, workspace, idea_id, column):
    group = IdeaGroup.objects.get(workspace=workspace, name=column)
    url = reverse("composer:idea_move", kwargs={"workspace_id": workspace.id, "idea_id": idea_id})
    return owner_client.post(url, {"group": str(group.id), "position": 0}, HTTP_ACCEPT="application/json")


def _formats(owner_client, workspace, idea_id, formats):
    url = reverse("composer:idea_formats", kwargs={"workspace_id": workspace.id, "idea_id": idea_id})
    return owner_client.post(url, {"formats": formats}, HTTP_HX_REQUEST="true")


def _column(idea_id):
    return Idea.objects.select_related("group").get(id=idea_id).group.name


def _board(owner_client, workspace):
    return owner_client.get(reverse("composer:idea_board", kwargs={"workspace_id": workspace.id})).content.decode()


def _claim(api, **body):
    r = _post_json(api, "/api/v1/review/jobs/claim", body)
    assert r.status_code == 200, r.content
    return r.json()["job"]


def _tweet_row(text="Two buyers took 39% of Nvidia's revenue. That is the demand story."):
    return {"text": text, "max_chars": 280, "context": {"story": "Nvidia story", "fact": "39%"}}


def _chat_request(owner_client, api, workspace, body):
    url = reverse("review:chat_send", kwargs={"workspace_id": workspace.id})
    owner_client.post(url, {"body": body, "page": "/x/"}, HTTP_HX_REQUEST="true")
    claimed = _post_json(api, "/api/v1/review/chat/claim", {}).json()
    return claimed["request"]["id"]


@pytest.mark.django_db
class TestOneRecordShape:
    def test_a_daily_batch_lands_in_the_same_ideas_column_with_its_origin_and_suggestion(self, api, workspace):
        _ideas(api, "2026-12-07", [_weekly(1), _weekly(2)])
        daily = _ideas(api, "2026-12-08-am", [_daily(1), _daily(2, suggested_formats=["linkedin", "tweet"])], "daily")
        cards = list(Idea.objects.filter(workspace=workspace, group__name="Ideas").order_by("position"))
        # The daily ideas go on top of the Sunday ones, in the one Ideas column.
        assert [c.title for c in cards] == [
            "Nvidia story 1",
            "Nvidia story 2",
            *(f"Anthropic story {n}, December 2026" for n in (1, 2)),
        ]
        first = ReviewIdea.objects.get(idea_id=daily[0]["id"])
        assert (first.origin, first.suggested_formats, first.formats) == ("daily", ["tweet"], ["tweet"])
        assert first.formats_reason == "One sharp fact and a short take."
        assert first.expires_on == dt.date(2026, 12, 10)
        # The record keeps what both writers need.
        assert first.research["reasoning"].startswith("Two buyers") and first.research["surprise_url"].endswith("10q")
        assert daily[1]["formats"] == ["linkedin", "tweet"] and daily[1]["origin"] == "daily"
        # A daily idea with no kind gets no kind line or tag.
        assert "Kind:" not in cards[0].description and cards[0].tags == ["Nvidia"]

    def test_the_daily_message_is_one_line_per_idea_with_the_formats_in_words(self, api, workspace):
        _ideas(api, "2026-12-08-am", [_daily(1), _daily(2, suggested_formats=["linkedin", "tweet"])], "daily")
        body = WorkspaceChatMessage.objects.get(workspace=workspace).body
        lines = body.split("\n")
        assert lines[0] == "2 ideas from the morning research on 8 December, at the top of Ideas:"
        assert lines[1] == "1. Nvidia story 1 (fits a tweet)"
        assert lines[2] == "2. Nvidia story 2 (fits a post and a tweet)"
        assert len(lines) == 4

    def test_the_sunday_message_says_the_suggested_formats_in_words(self, api, workspace):
        _ideas(
            api,
            "2026-12-07",
            [_weekly(1, suggested_formats=["essay", "linkedin", "tweet"], formats_reason="Several linked parts.")],
            "weekly",
        )
        body = WorkspaceChatMessage.objects.get(workspace=workspace).body
        assert "\nFits an essay, a post, and a tweet.\n" in body or body.split("\n\n")[1].endswith(
            "Fits an essay, a post, and a tweet."
        )
        row = ReviewIdea.objects.get(workspace=workspace)
        # An essay suggestion is stored, and not selected until essays arrive.
        assert row.suggested_formats == ["essay", "linkedin", "tweet"] and row.formats == ["linkedin", "tweet"]

    def test_an_older_mac_with_no_formats_gets_a_sunday_linkedin_idea_and_an_unknown_format_is_refused(
        self, api, workspace
    ):
        old = _ideas(api, "2026-12-07", [_weekly(1)])
        assert (old[0]["origin"], old[0]["suggested_formats"], old[0]["formats"]) == (
            "weekly",
            ["linkedin"],
            ["linkedin"],
        )
        bad = _post_json(
            api, "/api/v1/review/ideas", {"batch": "2026-12-14", "ideas": [_weekly(2, suggested_formats=["video"])]}
        )
        assert bad.status_code == 422 and "unknown format: video" in bad.content.decode()
        wrong_origin = _post_json(
            api, "/api/v1/review/ideas", {"batch": "2026-12-14", "ideas": [_weekly(2)], "origin": "monthly"}
        )
        assert wrong_origin.status_code == 422
        assert ReviewIdea.objects.filter(workspace=workspace).count() == 1

    def test_the_list_and_the_calendar_name_the_formats_so_the_mac_can_tell_this_hub(self, api, workspace):
        _ideas(api, "2026-12-08-pm", [_daily(1)], "daily")
        listed = api.get("/api/v1/review/ideas").json()
        assert [f["key"] for f in listed["formats"]] == ["essay", "linkedin", "tweet"]
        assert [f["enabled"] for f in listed["formats"]] == [False, True, True]
        assert listed["ideas"][0]["formats_reason"] == "One sharp fact and a short take."
        calendar = api.get("/api/v1/review/chat/calendar").json()
        assert calendar["idea_formats"] == listed["formats"]
        assert calendar["ideas"][0]["outputs"] == []


@pytest.mark.django_db
class TestToggles:
    def test_a_toggle_saves_without_a_reload_and_the_card_shows_it(self, api, owner_client, workspace):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        r = _formats(owner_client, workspace, idea_id, ["linkedin", "tweet"])
        assert r.status_code == 200
        html = r.content.decode()
        assert html.startswith('<div class="idea-card') and 'value="tweet"' in html
        assert ReviewIdea.objects.get(idea_id=idea_id).formats == ["linkedin", "tweet"]
        # The essay toggle is there, disabled, with its note.
        assert 'value="essay"' in html and "Essays arrive in a later update" in html
        essay_input = html.split('value="essay"')[1].split(">")[0]
        assert "disabled" in essay_input and "checked" not in essay_input
        refused = _formats(owner_client, workspace, idea_id, ["essay"])
        assert refused.status_code == 409 and "Essays arrive in a later update" in refused.content.decode()
        assert ReviewIdea.objects.get(idea_id=idea_id).formats == ["linkedin", "tweet"]

    def test_the_suggestion_and_its_reason_show_on_the_card(self, api, owner_client, workspace):
        _ideas(api, "2026-12-08-am", [_daily(1, suggested_formats=["linkedin", "tweet"])], "daily")
        html = _board(owner_client, workspace)
        assert "Research suggests a post and a tweet." in html and "One sharp fact and a short take." in html
        assert "Daily research" in html

    def test_a_card_the_owner_typed_gets_formats_the_first_time_they_change(self, owner_client, workspace):
        group = ideas.ensure_columns(workspace)["Ideas"]
        idea = Idea.objects.create(workspace=workspace, group=group, title="Buffett's last letter")
        assert _formats(owner_client, workspace, idea.id, ["tweet"]).status_code == 200
        row = ReviewIdea.objects.get(idea=idea)
        assert (row.origin, row.formats, row.source_id) == ("owner", ["tweet"], f"card:{idea.id}")


@pytest.mark.django_db
class TestNoFormatBlock:
    def test_a_card_with_no_format_stays_in_ideas_and_says_why(self, api, owner_client, workspace):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        _formats(owner_client, workspace, idea_id, [])
        r = _move(owner_client, workspace, idea_id, "Write these")
        assert r.status_code == 200
        body = r.json()
        assert body["blocked"] == ideas.NO_FORMAT
        assert _column(idea_id) == "Ideas"
        assert body["group_id"] == str(IdeaGroup.objects.get(workspace=workspace, name="Ideas").id)
        assert ideas.NO_FORMAT in body["card_html"] and 'data-no-format="true"' in body["card_html"]
        assert not WorkspaceChatRequest.objects.filter(workspace=workspace).exists()
        assert not IdeaOutput.objects.filter(workspace=workspace).exists()

    def test_the_chat_cant_write_a_card_with_no_format(self, api, owner_client, workspace):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        _formats(owner_client, workspace, idea_id, [])
        request_id = _chat_request(owner_client, api, workspace, "write 1")
        r = _post_json(
            api, f"/api/v1/review/chat/ideas/{idea_id}/move", {"request_id": request_id, "column": "Write these"}
        )
        assert r.status_code == 409 and ideas.NO_FORMAT in r.content.decode()
        assert _column(idea_id) == "Ideas"


@pytest.mark.django_db
class TestOneJobPerFormat:
    def test_a_drag_with_two_formats_queues_a_post_request_and_a_tweet_job(self, api, owner_client, workspace):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1, suggested_formats=["linkedin", "tweet"])])[0]["id"]
        assert _move(owner_client, workspace, idea_id, "Write these").json()["blocked"] == ""
        outputs = {o.format: o for o in IdeaOutput.objects.filter(idea_id=idea_id)}
        assert set(outputs) == {"linkedin", "tweet"}
        assert outputs["linkedin"].status == outputs["tweet"].status == "queued"
        request = WorkspaceChatRequest.objects.get(workspace=workspace)
        assert outputs["linkedin"].request_id == request.id and outputs["tweet"].request_id is None
        # A second drop queues nothing more.
        _move(owner_client, workspace, idea_id, "Write these")
        assert IdeaOutput.objects.filter(idea_id=idea_id).count() == 2
        assert WorkspaceChatRequest.objects.filter(workspace=workspace).count() == 1
        # An older Mac asks for its four kinds and never receives the tweet job.
        assert _claim(api, kinds=["tweet", "revision", "check"]) is None
        job = _claim(api, kinds=["write"])
        assert job["kind"] == "write" and job["output"]["format"] == "tweet" and job["output"]["claim_token"]
        assert job["idea"]["id"] == idea_id and job["idea"]["research"]["angle"].startswith("Amazon gains")

    def test_the_chat_phrasings_queue_the_formats_they_name(self, api, owner_client, workspace):
        rows = _ideas(
            api,
            "2026-12-07",
            [_weekly(n, suggested_formats=["linkedin", "tweet"] if n == 4 else ["linkedin"]) for n in range(1, 8)],
        )
        ids = {r["number"]: r["id"] for r in rows}

        def chat_move(message, number, formats=None):
            request_id = _chat_request(owner_client, api, workspace, message)
            body = {"request_id": request_id, "column": "Write these", **({"formats": formats} if formats else {})}
            r = _post_json(api, f"/api/v1/review/chat/ideas/{ids[number]}/move", body)
            assert r.status_code == 200, r.content
            return r.json()

        # "write 1, 4, and 7": each card writes the formats ticked on it.
        for n in (1, 4, 7):
            res = chat_move("write 1, 4, and 7", n)
            assert "outputs" in res
        assert sorted(IdeaOutput.objects.filter(idea_id=ids[4]).values_list("format", flat=True)) == [
            "linkedin",
            "tweet",
        ]
        assert list(IdeaOutput.objects.filter(idea_id=ids[1]).values_list("format", flat=True)) == ["linkedin"]
        # "write 3 as a tweet and a post"
        res = chat_move("write 3 as a tweet and a post", 3, ["tweet", "linkedin"])
        assert sorted(o["format"] for o in res["outputs"]) == ["linkedin", "tweet"]
        # "write 5 as a tweet only": no post request for it.
        res = chat_move("write 5 as a tweet only", 5, ["tweet"])
        assert [o["format"] for o in res["outputs"]] == ["tweet"]
        assert not WorkspaceChatRequest.objects.filter(idea_id=ids[5]).exists()
        assert ReviewIdea.objects.get(idea_id=ids[5]).formats == ["tweet"]
        # A chat pick queues the post's request with the sender as its author and no extra bubble.
        post_request = WorkspaceChatRequest.objects.get(idea_id=ids[3])
        assert post_request.created_by.email == "owner@example.com"
        assert not WorkspaceChatMessage.objects.filter(request=post_request).exists()
        # An essay can't be picked from the chat.
        request_id = _chat_request(owner_client, api, workspace, "write 6 as an essay")
        r = _post_json(
            api,
            f"/api/v1/review/chat/ideas/{ids[6]}/move",
            {"request_id": request_id, "column": "Write these", "formats": ["essay"]},
        )
        assert r.status_code == 409 and not IdeaOutput.objects.filter(idea_id=ids[6]).exists()


@pytest.mark.django_db
class TestColumns:
    def test_a_tweet_only_card_goes_write_these_then_writing_then_written_with_a_link(
        self, api, owner_client, workspace
    ):
        idea_id = _ideas(api, "2026-12-08-am", [_daily(1)], "daily")[0]["id"]
        _move(owner_client, workspace, idea_id, "Write these")
        assert _column(idea_id) == "Write these"
        job = _claim(api, kinds=["write"])
        assert _column(idea_id) == "Writing"
        assert "Your Mac is writing this tweet." in _board(owner_client, workspace)
        r = _post_json(
            api,
            f"/api/v1/review/outputs/{job['output']['id']}/tweet",
            {"claim_token": job["output"]["claim_token"], "tweet": _tweet_row()},
        )
        assert r.status_code == 200, r.content
        assert _column(idea_id) == "Written"
        tweet = Tweet.objects.get(workspace=workspace)
        assert (tweet.source_id, tweet.batch, tweet.number, tweet.status) == (
            f"idea:{idea_id}:tweet",
            "2026-12-08-am",
            1,
            "review",
        )
        assert IdeaOutput.objects.get(idea_id=idea_id).tweet_id == tweet.id
        html = _board(owner_client, workspace)
        assert "Open the tweet" in html and f"#tweet-{tweet.id}" in html
        # The tweet on the Tweets page links back to its idea.
        page = owner_client.get(reverse("review:tweets", kwargs={"workspace_id": workspace.id})).content.decode()
        assert 'From the idea "Nvidia story 1"' in page
        # The chat says the tweet is ready. A repeat of the same call adds no second tweet.
        assert WorkspaceChatMessage.objects.filter(body__contains="is ready to review on the Tweets page").exists()
        again = _post_json(
            api,
            f"/api/v1/review/outputs/{job['output']['id']}/tweet",
            {"claim_token": job["output"]["claim_token"], "tweet": _tweet_row()},
        )
        assert again.status_code == 200 and Tweet.objects.filter(workspace=workspace).count() == 1

    def test_a_two_format_card_stays_in_writing_until_both_exist_and_then_links_both(
        self, api, owner_client, workspace, linkedin
    ):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1, suggested_formats=["linkedin", "tweet"])])[0]["id"]
        _move(owner_client, workspace, idea_id, "Write these")
        chat_job = _claim(api, kinds=["chat"])
        assert chat_job["request"]["idea"]["id"] == idea_id and chat_job["request"]["output"]["format"] == "linkedin"
        assert _column(idea_id) == "Writing"
        post = _submit(api, linkedin, source_id=f"chat:{chat_job['request']['id']}:1", ready=False)
        moved = _post_json(
            api,
            f"/api/v1/review/chat/ideas/{idea_id}/move",
            {"request_id": chat_job["request"]["id"], "post_id": str(post.id)},
        )
        assert moved.status_code == 200 and moved.json()["idea"]["column"] == "Writing"
        tweet_job = _claim(api, kinds=["write"])
        _post_json(
            api,
            f"/api/v1/review/outputs/{tweet_job['output']['id']}/tweet",
            {"claim_token": tweet_job["output"]["claim_token"], "tweet": _tweet_row()},
        )
        # The tweet exists and the post is still in production: still Writing.
        assert _column(idea_id) == "Writing"
        _submit(api, linkedin, source_id=f"chat:{chat_job['request']['id']}:1", ready=True)
        assert _column(idea_id) == "Written"
        assert Idea.objects.get(id=idea_id).post_id == post.id
        html = _board(owner_client, workspace)
        assert "Open the post" in html and "Open the tweet" in html
        assert reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": post.id}) in html


@pytest.mark.django_db
class TestFailureAndRetry:
    def test_a_failed_tweet_shows_its_reason_with_try_again_and_the_post_carries_on(
        self, api, owner_client, workspace, linkedin
    ):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1, suggested_formats=["linkedin", "tweet"])])[0]["id"]
        _move(owner_client, workspace, idea_id, "Write these")
        job = _claim(api, kinds=["write"])
        reason = "No tweet was written. The filing gives a different figure."
        r = _post_json(
            api,
            f"/api/v1/review/outputs/{job['output']['id']}/fail",
            {"claim_token": job["output"]["claim_token"], "reason": reason},
        )
        assert r.status_code == 200 and r.json()["output"]["status"] == "failed"
        html = _board(owner_client, workspace)
        assert f"Not written: {reason}" in html and "Try again" in html
        assert WorkspaceChatMessage.objects.filter(body__contains="wasn't written: No tweet was written").exists()
        # The LinkedIn post isn't stopped: its request is still queued, and the Mac claims it.
        chat_job = _claim(api, kinds=["chat"])
        assert chat_job["request"]["idea"]["id"] == idea_id
        # Try again queues the tweet again, and the Mac can claim it again.
        retry_url = reverse(
            "composer:idea_output_retry", kwargs={"workspace_id": workspace.id, "idea_id": idea_id, "fmt": "tweet"}
        )
        retried = owner_client.post(retry_url, HTTP_HX_REQUEST="true")
        assert retried.status_code == 200 and retried["HX-Trigger"] == "ideas-board-changed"
        out = IdeaOutput.objects.get(idea_id=idea_id, format="tweet")
        assert (out.status, out.failure_reason, out.claim_token) == ("queued", "", None)
        again = _claim(api, kinds=["write"])
        assert (
            again["output"]["id"] == job["output"]["id"]
            and again["output"]["claim_token"] != job["output"]["claim_token"]
        )
        # A retry of a format that didn't fail is refused.
        assert owner_client.post(retry_url, HTTP_HX_REQUEST="true").status_code == 409

    def test_a_linkedin_writer_that_fails_marks_its_output_failed(self, api, owner_client, workspace):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        _move(owner_client, workspace, idea_id, "Write these")
        chat_job = _claim(api, kinds=["chat"])
        output_id = chat_job["request"]["output"]["id"]
        # The detached writer reports its failure against the chat request that started it.
        r = _post_json(
            api,
            f"/api/v1/review/outputs/{output_id}/fail",
            {"request_id": chat_job["request"]["id"], "reason": "The writer stopped: Codex is signed out."},
        )
        assert r.status_code == 200
        assert IdeaOutput.objects.get(id=output_id).failure_reason == "The writer stopped: Codex is signed out."
        assert _column(idea_id) == "Write these"
        assert "Not written: The writer stopped: Codex is signed out." in _board(owner_client, workspace)
        # A wrong request ID is refused.
        wrong = _post_json(
            api,
            f"/api/v1/review/outputs/{output_id}/fail",
            {"request_id": "00000000-0000-0000-0000-000000000000", "reason": "x"},
        )
        assert wrong.status_code == 409

    def test_a_chat_request_that_fails_marks_the_post_failed(self, api, owner_client, workspace):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        _move(owner_client, workspace, idea_id, "Write these")
        chat_job = _claim(api, kinds=["chat"])
        _post_json(
            api,
            f"/api/v1/review/chat/{chat_job['request']['id']}/fail",
            {"claim_token": chat_job["request"]["claim_token"], "reason": "the hub refused the placeholder."},
        )
        out = IdeaOutput.objects.get(idea_id=idea_id)
        assert (out.status, out.failure_reason) == ("failed", "the hub refused the placeholder.")


@pytest.mark.django_db
class TestDiscardAndExpiry:
    def test_a_discarded_idea_is_never_written(self, api, owner_client, workspace):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1, suggested_formats=["linkedin", "tweet"])])[0]["id"]
        _move(owner_client, workspace, idea_id, "Write these")
        _move(owner_client, workspace, idea_id, "Discarded")
        assert not IdeaOutput.objects.filter(idea_id=idea_id).exists()
        request = WorkspaceChatRequest.objects.get(idea_id=idea_id)
        assert request.status == "failed"
        assert _claim(api, kinds=["chat", "write"]) is None
        assert not Tweet.objects.filter(workspace=workspace).exists()

    def test_a_tweet_finished_after_its_idea_was_discarded_is_not_added(self, api, owner_client, workspace):
        idea_id = _ideas(api, "2026-12-08-am", [_daily(1)], "daily")[0]["id"]
        _move(owner_client, workspace, idea_id, "Write these")
        job = _claim(api, kinds=["write"])
        _move(owner_client, workspace, idea_id, "Discarded")
        r = _post_json(
            api,
            f"/api/v1/review/outputs/{job['output']['id']}/tweet",
            {"claim_token": job["output"]["claim_token"], "tweet": _tweet_row()},
        )
        assert r.status_code == 409 and "discarded" in r.content.decode()
        assert not Tweet.objects.filter(workspace=workspace).exists()

    def test_an_expired_idea_is_never_written(self, api, owner_client, workspace):
        idea_id = _ideas(api, "2026-12-08-am", [_daily(1)], "daily")[0]["id"]
        _move(owner_client, workspace, idea_id, "Write these")
        # Moved back to Ideas before the Mac started: its tweet job is cancelled.
        _move(owner_client, workspace, idea_id, "Ideas")
        assert not IdeaOutput.objects.filter(idea_id=idea_id).exists()
        moved = ideas.expire_due(now=timezone.make_aware(dt.datetime(2026, 12, 11, 12)))
        assert moved == 1 and _column(idea_id) == "Discarded"
        assert _claim(api, kinds=["write"]) is None


@pytest.mark.django_db
class TestBackfill:
    def test_existing_ideas_get_formats_and_written_ideas_get_an_output(self, api, owner_client, workspace, linkedin):
        rows = _ideas(api, "2026-12-07", [_weekly(1), _weekly(2), _weekly(3)])
        # Rows as the hub held them before the formats: no origin, no formats, no outputs.
        ReviewIdea.objects.filter(workspace=workspace).update(
            origin=None, suggested_formats=None, formats=None, formats_reason=None
        )
        columns = ideas.ensure_columns(workspace)
        written = _submit(api, linkedin, source_id="old-written", ready=True)
        writing = _submit(api, linkedin, source_id="old-writing", ready=False)
        Idea.objects.filter(id=rows[0]["id"]).update(post=written, group=columns["Written"])
        Idea.objects.filter(id=rows[1]["id"]).update(post=writing, group=columns["Writing"])
        open_request = WorkspaceChatRequest.objects.create(
            workspace=workspace, body="Write a post", idea_id=rows[2]["id"], status="claimed"
        )
        IdeaOutput.objects.filter(workspace=workspace).delete()

        backfill_module.backfill(django_apps, None)
        backfill_module.backfill(django_apps, None)

        for row in ReviewIdea.objects.filter(workspace=workspace):
            assert (row.origin, row.suggested_formats, row.formats) == ("weekly", ["linkedin"], ["linkedin"])
        outs = {str(o.idea_id): o for o in IdeaOutput.objects.filter(workspace=workspace)}
        assert len(outs) == 3
        assert (outs[rows[0]["id"]].status, outs[rows[0]["id"]].post_id) == ("written", written.id)
        assert (outs[rows[1]["id"]].status, outs[rows[1]["id"]].post_id) == ("writing", writing.id)
        assert (outs[rows[2]["id"]].status, outs[rows[2]["id"]].request_id) == ("writing", open_request.id)
        html = _board(owner_client, workspace)
        assert "Open the post" in html and "Your Mac is writing this post." in html
