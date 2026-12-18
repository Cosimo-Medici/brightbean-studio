# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""One ideas queue for every format (EXE-282 phase 5).

Ideas from the research land in the Ideas column of their own board, each with
its origin and the formats the research suggests. A move to Write these queues
the board's type, and the chat queues the types it names. Tweets have no Ideas
board (18 December 2026): a tweet is written from an idea on another board,
and its progress shows on that idea's card and on the Tweets page. Runs against the real PostgreSQL test database, through the real
API with a real key and the real board views.
"""

from __future__ import annotations

import datetime as dt
import importlib

import pytest
from django.apps import apps as django_apps
from django.http import HttpResponse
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
    """Give the idea the pipeline of the one type named, through the editor's Type select (EXE-328)."""
    assert len(formats) == 1, "A drag on a board picks one type. Name more through the chat."
    url = reverse("composer:idea_edit", kwargs={"workspace_id": workspace.id, "idea_id": idea_id})
    idea = Idea.objects.get(id=idea_id)
    response = owner_client.post(url, {"title": idea.title, "type": formats[0]}, HTTP_HX_REQUEST="true")
    assert response.status_code == 204, response.content
    return HttpResponse(status=200)


def _chat_move(owner_client, api, workspace, idea_id, message, formats=None, column="Write these"):
    """The chat's pick: "write 3 as a tweet and a post" names the types (EXE-328)."""
    request_id = _chat_request(owner_client, api, workspace, message)
    body = {"request_id": request_id, "column": column, **({"formats": formats} if formats else {})}
    r = _post_json(api, f"/api/v1/review/chat/ideas/{idea_id}/move", body)
    assert r.status_code == 200, r.content
    return r.json()


def _column(idea_id):
    return Idea.objects.select_related("group").get(id=idea_id).group.name


def _board(owner_client, workspace, pipeline=None):
    """One type's board, or all three boards one after another when no type is named (EXE-328)."""
    pipelines = [pipeline] if pipeline else list(ideas.BOARD_PIPELINES)
    url = reverse("composer:idea_board", kwargs={"workspace_id": workspace.id})
    return "\n".join(owner_client.get(url, {"pipeline": p}).content.decode() for p in pipelines)


def _tweet_pick(api, owner_client, workspace, row=None):
    """Queue a tweet from an idea the way the product does: the idea is on the LinkedIn posts board, and the chat
    names the tweet. Returns the idea's id."""
    idea_id = _ideas(api, "2026-12-08", [row or _daily(1)], "daily")[0]["id"]
    _chat_move(owner_client, api, workspace, idea_id, "write 1 as a tweet only", ["tweet"])
    return idea_id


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
        daily = _ideas(api, "2026-12-08", [_daily(1), _daily(2, suggested_formats=["linkedin", "tweet"])], "daily")
        cards = list(Idea.objects.filter(workspace=workspace, group__name="Ideas").order_by("position"))
        # The daily ideas go on top of the Sunday ones, in the one Ideas column.
        assert [c.title for c in cards] == [
            "Nvidia story 1",
            "Nvidia story 2",
            *(f"Anthropic story {n}, December 2026" for n in (1, 2)),
        ]
        first = ReviewIdea.objects.get(idea_id=daily[0]["id"])
        # The suggestion is stored as the research gave it. A tweet has no Ideas board, so the idea's own type is a
        # LinkedIn post.
        assert (first.origin, first.suggested_formats, first.formats) == ("daily", ["tweet"], ["linkedin"])
        assert first.pipeline == "linkedin"
        assert first.formats_reason == "One sharp fact and a short take."
        assert first.expires_on == dt.date(2026, 12, 10)
        # The record keeps what both writers need.
        assert first.research["reasoning"].startswith("Two buyers") and first.research["surprise_url"].endswith("10q")
        # Two suggested formats and no named pipeline: a LinkedIn post.
        assert daily[1]["formats"] == ["linkedin"] and daily[1]["pipeline"] == "linkedin"
        assert daily[1]["origin"] == "daily"
        # A daily idea with no kind gets no kind line or tag.
        assert "Kind:" not in cards[0].description and cards[0].tags == ["Nvidia"]

    def test_the_daily_message_is_one_line_per_idea_with_its_type(self, api, workspace):
        _ideas(
            api,
            "2026-12-08",
            [_daily(1), _daily(2, suggested_formats=["linkedin"]), _daily(3, pipeline="essay")],
            "daily",
        )
        body = WorkspaceChatMessage.objects.get(workspace=workspace).body
        lines = body.split("\n")
        assert lines[0] == "3 ideas from the research on 8 December, at the top of their Ideas boards:"
        assert lines[1] == "1. Nvidia story 1 (LinkedIn post)"
        assert lines[2] == "2. Nvidia story 2 (LinkedIn post)"
        assert lines[3] == "3. Nvidia story 3 (Essay)"
        assert "write 2" in lines[4] and "Write these on its board" in lines[4]
        assert "write 2 as a tweet and a post" in lines[4] and "no Ideas board" not in body
        assert len(lines) == 5

    def test_the_message_for_one_idea_names_its_board(self, api, workspace):
        _ideas(api, "2026-12-17", [_daily(1, pipeline="essay")], "daily")
        lines = WorkspaceChatMessage.objects.get(workspace=workspace).body.split("\n")
        assert lines[0] == "1 idea from the research on 17 December, at the top of its Ideas board:"

    def test_research_that_names_a_tweet_as_an_ideas_own_type_is_refused(self, api, workspace):
        """Tweets have no Ideas board (18 December 2026), so no page could show the card."""
        r = _post_json(
            api,
            "/api/v1/review/ideas",
            {"batch": "2026-12-17", "origin": "daily", "ideas": [_daily(1, pipeline="tweet")]},
        )
        assert r.status_code == 422
        assert "Idea 1's pipeline must be one of: thought, essay, linkedin." in r.content.decode()
        assert not ReviewIdea.objects.filter(workspace=workspace).exists()
        assert not WorkspaceChatMessage.objects.filter(workspace=workspace).exists()

    def test_the_sunday_message_names_each_ideas_type_and_numbers_them(self, api, workspace):
        _ideas(
            api,
            "2026-12-07",
            [_weekly(1, suggested_formats=["essay"]), _weekly(2, suggested_formats=["essay", "linkedin", "tweet"])],
            "weekly",
        )
        body = WorkspaceChatMessage.objects.get(workspace=workspace).body
        assert body.startswith("2 ideas for the week of 2026-12-07 are at the top of their Ideas boards.")
        assert "1. Anthropic story 1, December 2026 (Essay)" in body
        assert "2. Anthropic story 2, December 2026 (LinkedIn post)" in body
        assert "Fits" not in body and "tick" not in body.lower()
        rows = {r.number: r for r in ReviewIdea.objects.filter(workspace=workspace)}
        # The suggestion is stored as the research gave it. It no longer decides what a pick writes.
        assert rows[2].suggested_formats == ["essay", "linkedin", "tweet"] and rows[2].pipeline == "linkedin"
        assert rows[1].pipeline == "essay"

    def test_an_older_mac_with_no_formats_gets_a_sunday_linkedin_idea_and_an_unknown_format_is_refused(
        self, api, workspace
    ):
        old = _ideas(api, "2026-12-07", [_weekly(1)])
        assert (old[0]["origin"], old[0]["suggested_formats"], old[0]["formats"], old[0]["pipeline"]) == (
            "weekly",
            ["linkedin"],
            ["linkedin"],
            "linkedin",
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
        _ideas(api, "2026-12-08", [_daily(1)], "daily")
        listed = api.get("/api/v1/review/ideas").json()
        assert [f["key"] for f in listed["formats"]] == ["essay", "linkedin", "tweet"]
        # Essays arrived in phase 7: every format is enabled, so the Mac can tell this hub writes them.
        assert [f["enabled"] for f in listed["formats"]] == [True, True, True]
        assert listed["ideas"][0]["formats_reason"] == "One sharp fact and a short take."
        calendar = api.get("/api/v1/review/chat/calendar").json()
        assert calendar["idea_formats"] == listed["formats"]
        assert calendar["ideas"][0]["outputs"] == []


@pytest.mark.django_db
class TestTheCardAndItsType:
    def test_a_card_has_no_format_toggles_suggestion_or_lock_note(self, api, owner_client, workspace):
        _ideas(api, "2026-12-08", [_daily(1, suggested_formats=["linkedin", "tweet"])], "daily")
        html = _board(owner_client, workspace, "linkedin")
        assert "Daily research" in html and "Nvidia story 1" in html
        for gone in (
            "Write as",
            "Research suggests",
            "idea-formats",
            'name="formats"',
            "introduce the essay",
            "Tick a format",
        ):
            assert gone not in html

    def test_the_type_select_moves_an_unwritten_idea_to_another_board(self, api, owner_client, workspace):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        assert "Anthropic story 1" in _board(owner_client, workspace, "linkedin")
        assert "Anthropic story 1" not in _board(owner_client, workspace, "essay")
        url = reverse("composer:idea_edit", kwargs={"workspace_id": workspace.id, "idea_id": idea_id})
        r = owner_client.post(
            url, {"title": "Anthropic story 1", "type": "essay", "pipeline": "linkedin"}, HTTP_ACCEPT="application/json"
        )
        assert r.status_code == 200 and r.json()["removed"] is True and r.json()["group_id"] == ""
        assert ideas.pipeline_of(Idea.objects.get(id=idea_id)) == "essay"
        assert "Anthropic story 1" in _board(owner_client, workspace, "essay")
        assert "Anthropic story 1" not in _board(owner_client, workspace, "linkedin")

    def test_the_type_select_offers_no_tweet_and_refuses_one(self, api, owner_client, workspace):
        """Tweets have no Ideas board (18 December 2026): an idea whose type is a tweet would show on no page."""
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        card = ideas.card_view(Idea.objects.get(id=idea_id))
        assert [t["key"] for t in card["types"]] == ["thought", "essay", "linkedin"]
        url = reverse("composer:idea_edit", kwargs={"workspace_id": workspace.id, "idea_id": idea_id})
        r = owner_client.post(url, {"title": "Anthropic story 1", "type": "tweet"}, HTTP_HX_REQUEST="true")
        assert r.status_code == 422 and "The type must be one of: thought, essay, linkedin." in r.content.decode()
        assert ideas.pipeline_of(Idea.objects.get(id=idea_id)) == "linkedin"
        assert "Anthropic story 1" in _board(owner_client, workspace, "linkedin")

    def test_the_editor_offers_the_type_only_for_an_idea_with_no_work(self, api, owner_client, workspace):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        assert 'data-home="linkedin"' in _board(owner_client, workspace, "linkedin")
        _move(owner_client, workspace, idea_id, "Write these")
        url = reverse("composer:idea_edit", kwargs={"workspace_id": workspace.id, "idea_id": idea_id})
        r = owner_client.post(url, {"title": "x", "type": "essay"}, HTTP_HX_REQUEST="true")
        assert r.status_code == 409 and "keeps its type" in r.content.decode()
        assert ideas.pipeline_of(Idea.objects.get(id=idea_id)) == "linkedin"

    def test_a_card_the_owner_typed_belongs_to_the_board_it_was_made_on(self, owner_client, workspace):
        url = reverse("composer:idea_create", kwargs={"workspace_id": workspace.id})
        group = ideas.ensure_columns(workspace)["Ideas"]
        r = owner_client.post(
            url,
            {"title": "Buffett's last letter", "group": str(group.id), "pipeline": "essay"},
            HTTP_ACCEPT="application/json",
        )
        assert r.status_code == 200 and r.json()["group_id"] == str(group.id)
        idea = Idea.objects.get(title="Buffett's last letter")
        row = ReviewIdea.objects.get(idea=idea)
        assert (row.origin, row.pipeline, row.formats) == ("owner", "essay", ["essay"])
        assert "Buffett" in _board(owner_client, workspace, "essay")
        assert "Buffett" not in _board(owner_client, workspace, "linkedin")

    def test_a_card_typed_with_no_board_named_or_a_tweet_named_goes_on_the_linkedin_board(
        self, owner_client, workspace
    ):
        url = reverse("composer:idea_create", kwargs={"workspace_id": workspace.id})
        group = ideas.ensure_columns(workspace)["Ideas"]
        for title, extra in (("No board named", {}), ("A tweet named", {"pipeline": "tweet"})):
            r = owner_client.post(
                url, {"title": title, "group": str(group.id), **extra}, HTTP_ACCEPT="application/json"
            )
            assert r.status_code == 200
            assert ideas.pipeline_of(Idea.objects.get(title=title)) == "linkedin"
            assert title in _board(owner_client, workspace, "linkedin")

    def test_a_card_the_owner_typed_gets_a_row_the_first_time_its_type_changes(self, owner_client, workspace):
        group = ideas.ensure_columns(workspace)["Ideas"]
        idea = Idea.objects.create(workspace=workspace, group=group, title="Buffett's last letter")
        assert ideas.pipeline_of(idea) == "linkedin"
        assert _formats(owner_client, workspace, idea.id, ["essay"]).status_code == 200
        row = ReviewIdea.objects.get(idea=idea)
        assert (row.origin, row.formats, row.pipeline, row.source_id) == (
            "owner",
            ["essay"],
            "essay",
            f"card:{idea.id}",
        )


@pytest.mark.django_db
class TestADragWritesTheBoardsType:
    def test_a_drag_queues_only_the_boards_type_and_a_second_drop_queues_nothing(self, api, owner_client, workspace):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1, suggested_formats=["linkedin", "tweet"])])[0]["id"]
        assert _move(owner_client, workspace, idea_id, "Write these").json()["blocked"] == ""
        assert [o.format for o in IdeaOutput.objects.filter(idea_id=idea_id)] == ["linkedin"]
        _move(owner_client, workspace, idea_id, "Write these")
        assert IdeaOutput.objects.filter(idea_id=idea_id).count() == 1
        assert WorkspaceChatRequest.objects.filter(workspace=workspace).count() == 1

    def test_a_tweet_named_in_the_chat_queues_a_tweet_job_the_older_mac_cant_miss(self, api, owner_client, workspace):
        idea_id = _tweet_pick(api, owner_client, workspace)
        assert [(o.format, o.status) for o in IdeaOutput.objects.filter(idea_id=idea_id)] == [("tweet", "queued")]
        # A tweet is a job of its own kind, never a chat request for the post writer.
        assert not WorkspaceChatRequest.objects.filter(idea_id=idea_id).exists()
        assert _claim(api, kinds=["tweet", "revision", "check"]) is None
        job = _claim(api, kinds=["write"])
        assert job["kind"] == "write" and job["output"]["format"] == "tweet" and job["output"]["claim_token"]
        assert job["idea"]["id"] == idea_id and job["idea"]["pipeline"] == "linkedin"


@pytest.mark.django_db
class TestOneJobPerFormat:
    def test_a_chat_pick_of_two_types_queues_a_post_request_and_a_tweet_job(self, api, owner_client, workspace):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        res = _chat_move(owner_client, api, workspace, idea_id, "write 1 as a tweet and a post", ["tweet", "linkedin"])
        assert sorted(o["format"] for o in res["outputs"]) == ["linkedin", "tweet"]
        outputs = {o.format: o for o in IdeaOutput.objects.filter(idea_id=idea_id)}
        assert outputs["linkedin"].status == outputs["tweet"].status == "queued"
        request = WorkspaceChatRequest.objects.get(workspace=workspace, idea_id=idea_id)
        assert outputs["linkedin"].request_id == request.id and outputs["tweet"].request_id is None
        # The idea's card on its own board, LinkedIn posts, shows both: tweets have no Ideas board.
        html = _board(owner_client, workspace, "linkedin")
        assert "Anthropic story 1" in html
        assert 'data-format="linkedin" data-status="queued"' in html
        assert 'data-format="tweet" data-status="queued"' in html
        assert html.count("Anthropic story 1") == _board(owner_client, workspace).count("Anthropic story 1")
        # An older Mac asks for its four kinds and never receives the tweet job.
        assert _claim(api, kinds=["tweet", "revision", "check"]) is None
        job = _claim(api, kinds=["write"])
        assert job["output"]["format"] == "tweet" and job["idea"]["research"]["angle"].startswith("Amazon gains")

    def test_the_chat_phrasings_queue_the_types_they_name(self, api, owner_client, workspace):
        rows = _ideas(api, "2026-12-07", [_weekly(n) for n in range(1, 8)])
        ids = {r["number"]: r["id"] for r in rows}

        # "write 1, 4, and 7": with no type named, each idea writes its own.
        for n in (1, 4, 7):
            res = _chat_move(owner_client, api, workspace, ids[n], "write 1, 4, and 7")
            assert [o["format"] for o in res["outputs"]] == ["linkedin"]
        # "write 3 as a tweet and a post"
        res = _chat_move(owner_client, api, workspace, ids[3], "write 3 as a tweet and a post", ["tweet", "linkedin"])
        assert sorted(o["format"] for o in res["outputs"]) == ["linkedin", "tweet"]
        # "write 5 as a tweet only": the tweet is queued and no post request is made. Tweets have no Ideas board, so
        # the idea keeps its own type and stays where it is on the LinkedIn posts board.
        res = _chat_move(owner_client, api, workspace, ids[5], "write 5 as a tweet only", ["tweet"])
        assert [o["format"] for o in res["outputs"]] == ["tweet"] and res["idea"]["pipeline"] == "linkedin"
        assert res["idea"]["columns"] == {"linkedin": "Ideas"}
        assert [(o["format"], o["status"]) for o in res["idea"]["outputs"]] == [("tweet", "queued")]
        assert _column(ids[5]) == "Ideas"
        assert "Anthropic story 5" in _board(owner_client, workspace, "linkedin")
        assert not WorkspaceChatRequest.objects.filter(idea_id=ids[5]).exists()
        # A chat pick queues the post's request with the sender as its author and no extra bubble.
        post_request = WorkspaceChatRequest.objects.get(idea_id=ids[3])
        assert post_request.created_by.email == "owner@example.com"
        assert not WorkspaceChatMessage.objects.filter(request=post_request).exists()
        # "write 6 as an essay" queues the essay only. Its post and tweet are produced from the essay later.
        res = _chat_move(owner_client, api, workspace, ids[6], "write 6 as an essay", ["essay"])
        assert [o["format"] for o in res["outputs"]] == ["essay"] and res["idea"]["pipeline"] == "essay"
        assert list(IdeaOutput.objects.filter(idea_id=ids[6]).values_list("format", flat=True)) == ["essay"]


@pytest.mark.django_db
class TestColumns:
    def test_a_tweet_named_in_the_chat_shows_on_the_ideas_card_queued_then_writing_then_written_with_a_link(
        self, api, owner_client, workspace
    ):
        idea_id = _tweet_pick(api, owner_client, workspace)
        # The idea keeps its place on its own board: only its tweet is being written.
        assert _column(idea_id) == "Ideas"
        html = _board(owner_client, workspace, "linkedin")
        assert 'data-format="tweet" data-status="queued"' in html and "Queued. Your Mac starts it" in html
        job = _claim(api, kinds=["write"])
        assert _column(idea_id) == "Ideas"
        assert "Your Mac is writing this tweet." in _board(owner_client, workspace, "linkedin")
        r = _post_json(
            api,
            f"/api/v1/review/outputs/{job['output']['id']}/tweet",
            {"claim_token": job["output"]["claim_token"], "tweet": _tweet_row()},
        )
        assert r.status_code == 200, r.content
        assert _column(idea_id) == "Ideas"
        tweet = Tweet.objects.get(workspace=workspace)
        assert (tweet.source_id, tweet.batch, tweet.number, tweet.status) == (
            f"idea:{idea_id}:tweet",
            "2026-12-08",
            1,
            "review",
        )
        assert IdeaOutput.objects.get(idea_id=idea_id).tweet_id == tweet.id
        html = _board(owner_client, workspace, "linkedin")
        assert "Open the tweet" in html and f"#tweet-{tweet.id}" in html
        assert "Open the tweet" not in _board(owner_client, workspace, "essay")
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

    def test_each_type_has_its_own_column_and_its_own_link(self, api, owner_client, workspace, linkedin):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        _chat_move(owner_client, api, workspace, idea_id, "write 1 as a post and a tweet", ["linkedin", "tweet"])

        def columns():
            idea = Idea.objects.prefetch_related("outputs", "essays__piece_jobs").get(id=idea_id)
            return {f: ideas.board_column(idea, f) for f in ideas.FORMATS}

        assert columns() == {"essay": None, "linkedin": "Write these", "tweet": "Write these"}
        chat_job = _claim(api, kinds=["chat"])
        assert chat_job["request"]["idea"]["id"] == idea_id and chat_job["request"]["output"]["format"] == "linkedin"
        assert columns()["linkedin"] == "Writing" and columns()["tweet"] == "Write these"
        post = _submit(api, linkedin, source_id=f"chat:{chat_job['request']['id']}:1", ready=False)
        moved = _post_json(
            api,
            f"/api/v1/review/chat/ideas/{idea_id}/move",
            {"request_id": chat_job["request"]["id"], "post_id": str(post.id)},
        )
        assert moved.status_code == 200 and moved.json()["idea"]["column"] == "Writing"
        tweet_job = _claim(api, kinds=["write"])
        assert columns() == {"essay": None, "linkedin": "Writing", "tweet": "Writing"}
        _post_json(
            api,
            f"/api/v1/review/outputs/{tweet_job['output']['id']}/tweet",
            {"claim_token": tweet_job["output"]["claim_token"], "tweet": _tweet_row()},
        )
        # The tweet is written and the post is still in production: each board says so, and the idea's own
        # column follows its own type, the post.
        assert columns() == {"essay": None, "linkedin": "Writing", "tweet": "Written"}
        assert _column(idea_id) == "Writing"
        # Tweets have no Ideas board: the card on the idea's own board links the tweet.
        assert "Open the tweet" in _board(owner_client, workspace, "linkedin")
        assert "Open the tweet" not in _board(owner_client, workspace, "essay")
        _submit(api, linkedin, source_id=f"chat:{chat_job['request']['id']}:1", ready=True)
        assert columns() == {"essay": None, "linkedin": "Written", "tweet": "Written"} and _column(idea_id) == "Written"
        assert Idea.objects.get(id=idea_id).post_id == post.id
        link = reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": post.id})
        assert "Open the post" in _board(owner_client, workspace, "linkedin")
        assert link in _board(owner_client, workspace, "linkedin")
        # A board names where the idea comes from only when it isn't the idea's own type.
        assert "From the LinkedIn post" not in _board(owner_client, workspace, "linkedin")


@pytest.mark.django_db
class TestFailureAndRetry:
    def test_a_failed_tweet_shows_its_reason_with_try_again_and_the_post_carries_on(
        self, api, owner_client, workspace, linkedin
    ):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        _chat_move(owner_client, api, workspace, idea_id, "write 1 as a post and a tweet", ["linkedin", "tweet"])
        job = _claim(api, kinds=["write"])
        reason = "No tweet was written. The filing gives a different figure."
        r = _post_json(
            api,
            f"/api/v1/review/outputs/{job['output']['id']}/fail",
            {"claim_token": job["output"]["claim_token"], "reason": reason},
        )
        assert r.status_code == 200 and r.json()["output"]["status"] == "failed"
        # Tweets have no Ideas board: the card on the idea's own board shows the reason and Try again.
        html = _board(owner_client, workspace, "linkedin")
        assert f"Not written: {reason}" in html and "Try again" in html
        assert 'data-format="tweet" data-status="failed"' in html
        assert f"Not written: {reason}" not in _board(owner_client, workspace, "essay")
        assert WorkspaceChatMessage.objects.filter(body__contains="wasn't written: No tweet was written").exists()
        # The LinkedIn post isn't stopped: its request is still queued, and the Mac claims it.
        chat_job = _claim(api, kinds=["chat"])
        assert chat_job["request"]["idea"]["id"] == idea_id
        # Try again queues the tweet again, and the Mac can claim it again.
        retry_url = reverse(
            "composer:idea_output_retry", kwargs={"workspace_id": workspace.id, "idea_id": idea_id, "fmt": "tweet"}
        )
        retried = owner_client.post(retry_url, {"pipeline": "linkedin"}, HTTP_HX_REQUEST="true")
        assert retried.status_code == 200 and retried["HX-Trigger"] == "ideas-board-changed"
        assert 'data-format="tweet" data-status="queued"' in retried.content.decode()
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
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        _move(owner_client, workspace, idea_id, "Write these")
        _move(owner_client, workspace, idea_id, "Discarded")
        assert not IdeaOutput.objects.filter(idea_id=idea_id).exists()
        request = WorkspaceChatRequest.objects.get(idea_id=idea_id)
        assert request.status == "failed"
        assert _claim(api, kinds=["chat", "write"]) is None
        assert not Tweet.objects.filter(workspace=workspace).exists()

    def test_an_expired_idea_is_never_written(self, api, owner_client, workspace):
        idea_id = _ideas(api, "2026-12-08", [_daily(1)], "daily")[0]["id"]
        _move(owner_client, workspace, idea_id, "Write these")
        # Moved back to Ideas before the Mac started: its job is cancelled.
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
