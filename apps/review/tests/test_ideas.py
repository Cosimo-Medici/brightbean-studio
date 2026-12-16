# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""Post ideas: the weekly batch on the Ideas board, and the pick.

Runs against the real PostgreSQL test database, through the real API with a real key.
"""

from __future__ import annotations

import pytest
from django.urls import reverse

from apps.composer.models import Idea, IdeaGroup
from apps.review import ideas
from apps.review.models import ReviewIdea, WorkspaceChatMessage, WorkspaceChatRequest

from .test_review import (  # noqa: F401 - pytest fixtures are found by name
    _issue,
    _post_json,
    _SecureClient,
    _submit,
    api,
    bluesky,
    linkedin,
    owner,
    owner_client,
    workspace,
)


def _topic(n, kind="followed"):
    return {
        "headline": f"Anthropic story {n}, December 2026",
        "headliner": ["Anthropic", "Amazon"],
        "kind": kind,
        "why_it_matters": "Fund managers hold the debt.",
        "common_take": f"Everyone says thing {n}.",
        "common_take_examples": [],
        "surprise": f"The filing says the opposite, {n}.",
        "surprise_quote": "at least $110 billion",
        "surprise_url": f"https://example.com/filing-{n}",
        "angle": f"Amazon gains either way, {n}. Anthropic's investors pay.",
        "sources": [f"https://example.com/filing-{n}"],
    }


def _batch(api, batch="2026-12-07", count=3, **extra):
    r = _post_json(
        api, "/api/v1/review/ideas", {"batch": batch, "ideas": [_topic(n) for n in range(1, count + 1)], **extra}
    )
    assert r.status_code == 200, r.content
    return r.json()


def _move(owner_client, workspace, idea_id, column):
    group = IdeaGroup.objects.get(workspace=workspace, name=column)
    url = reverse("composer:idea_move", kwargs={"workspace_id": workspace.id, "idea_id": idea_id})
    return owner_client.post(url, {"group": str(group.id), "position": 0})


@pytest.mark.django_db
class TestBatch:
    def test_a_batch_lands_in_ideas_with_the_five_columns_and_a_chat_message(self, api, workspace):
        body = _batch(api)
        assert body["created"] == 3
        names = list(IdeaGroup.objects.filter(workspace=workspace).order_by("position").values_list("name", flat=True))
        assert names[:5] == list(ideas.COLUMNS)
        cards = Idea.objects.filter(workspace=workspace, group__name="Ideas").order_by("position")
        assert [c.title for c in cards] == [f"Anthropic story {n}, December 2026" for n in (1, 2, 3)]
        assert cards[0].description.startswith("Your take: Amazon gains either way, 1.")
        assert "What everyone says: Everyone says thing 1." in cards[0].description
        assert cards[0].tags == ["Followed", "Anthropic", "Amazon"]
        assert cards[0].review_idea.research["surprise_url"] == "https://example.com/filing-1"
        message = WorkspaceChatMessage.objects.get(workspace=workspace)
        assert message.role == "agent" and message.changed is True
        assert "3 ideas for the week of 2026-12-07" in message.body
        # An older Mac sends no formats: each idea is a Sunday idea in the LinkedIn pipeline, and the message says so.
        assert "1. Anthropic story 1, December 2026 (LinkedIn post)\n" in message.body
        row = cards[0].review_idea
        assert (row.origin, row.suggested_formats, row.formats, row.pipeline) == (
            "weekly",
            ["linkedin"],
            ["linkedin"],
            "linkedin",
        )
        assert "2. Anthropic story 2, December 2026 (LinkedIn post)" in message.body

    def test_a_repeat_submit_makes_no_second_card_and_keeps_a_card_the_owner_moved(self, api, owner_client, workspace):
        first = _batch(api)
        moved_id = first["ideas"][1]["id"]
        assert _move(owner_client, workspace, moved_id, "Discarded").status_code == 204
        again = _batch(api)
        assert again["created"] == 0
        assert Idea.objects.filter(workspace=workspace).count() == 3
        assert ReviewIdea.objects.filter(workspace=workspace).count() == 3
        assert Idea.objects.get(id=moved_id).group.name == "Discarded"
        assert WorkspaceChatMessage.objects.filter(workspace=workspace, role="agent").count() == 1

    def test_the_next_batch_goes_on_top_and_earlier_ideas_stay_in_ideas(self, api, owner_client, workspace):
        first = _batch(api)
        _move(owner_client, workspace, first["ideas"][0]["id"], "Discarded")
        second = _batch(api, batch="2026-12-14", count=2)
        by_column = {name: Idea.objects.filter(workspace=workspace, group__name=name).count() for name in ideas.COLUMNS}
        assert by_column == {"Ideas": 4, "Write these": 0, "Writing": 0, "Discarded": 1, "Written": 0}
        cards = Idea.objects.filter(workspace=workspace, group__name="Ideas").order_by("position")
        assert [str(c.id) for c in cards[:2]] == [i["id"] for i in second["ideas"]]

    def test_the_retired_columns_fold_into_ideas(self, workspace):
        this_week = IdeaGroup.objects.create(workspace=workspace, name="This week", position=0)
        maybe = IdeaGroup.objects.create(workspace=workspace, name="Maybe", position=1)
        burner = IdeaGroup.objects.create(workspace=workspace, name="Back burner", position=2)
        for group in (this_week, maybe, burner):
            Idea.objects.create(workspace=workspace, group=group, title=f"From {group.name}")
        columns = ideas.ensure_columns(workspace)
        names = list(IdeaGroup.objects.filter(workspace=workspace).order_by("position").values_list("name", flat=True))
        assert names == list(ideas.COLUMNS)
        assert columns["Ideas"].id == this_week.id
        assert Idea.objects.filter(workspace=workspace, group=columns["Ideas"]).count() == 3

    def test_the_list_carries_every_column_for_the_researcher(self, api, owner_client, workspace):
        first = _batch(api)
        _move(owner_client, workspace, first["ideas"][2]["id"], "Discarded")
        r = api.get("/api/v1/review/ideas")
        assert r.status_code == 200
        rows = {row["title"]: row["column"] for row in r.json()["ideas"]}
        assert rows["Anthropic story 3, December 2026"] == "Discarded"
        assert rows["Anthropic story 1, December 2026"] == "Ideas"

    def test_a_batch_without_a_headline_is_refused(self, api, workspace):
        r = _post_json(api, "/api/v1/review/ideas", {"batch": "2026-12-07", "ideas": [{"angle": "x"}]})
        assert r.status_code == 422
        assert not Idea.objects.filter(workspace=workspace).exists()


@pytest.mark.django_db
class TestPick:
    def test_moving_a_card_to_write_these_queues_the_writer_once(self, api, owner_client, workspace, owner):
        idea_id = _batch(api)["ideas"][0]["id"]
        assert _move(owner_client, workspace, idea_id, "Write these").status_code == 204
        request = WorkspaceChatRequest.objects.get(workspace=workspace)
        assert str(request.idea_id) == idea_id and request.status == "queued" and request.created_by == owner
        assert request.body == 'Write a post from the idea "Anthropic story 1, December 2026".'
        # A second drop into the same column, or a reorder inside it, queues nothing more.
        _move(owner_client, workspace, idea_id, "Write these")
        assert WorkspaceChatRequest.objects.filter(workspace=workspace).count() == 1

        claimed = _post_json(api, "/api/v1/review/chat/claim", {}).json()
        assert claimed["request"]["idea"]["id"] == idea_id
        assert claimed["request"]["idea"]["research"]["angle"].startswith("Amazon gains either way, 1.")
        # Once the Mac claims it, the card shows the post being written.
        assert claimed["request"]["idea"]["column"] == "Writing"
        assert claimed["request"]["output"]["format"] == "linkedin"
        assert claimed["request"]["output"]["status"] == "writing"

    def test_moving_to_discarded_and_back_to_ideas_queues_nothing(self, api, owner_client, workspace):
        idea_id = _batch(api)["ideas"][0]["id"]
        _move(owner_client, workspace, idea_id, "Discarded")
        _move(owner_client, workspace, idea_id, "Ideas")
        assert not WorkspaceChatRequest.objects.filter(workspace=workspace).exists()
        # Brought forward later, it starts the writer.
        _move(owner_client, workspace, idea_id, "Write these")
        assert WorkspaceChatRequest.objects.filter(workspace=workspace, idea_id=idea_id).count() == 1

    def test_the_idea_shows_writing_until_the_post_is_ready_then_written(self, api, owner_client, workspace, linkedin):
        idea_id = _batch(api)["ideas"][0]["id"]
        _move(owner_client, workspace, idea_id, "Write these")
        claimed = _post_json(api, "/api/v1/review/chat/claim", {}).json()
        post = _submit(api, linkedin, source_id=f"idea:{idea_id}", ready=False)
        r = _post_json(
            api,
            f"/api/v1/review/chat/ideas/{idea_id}/move",
            {"request_id": claimed["request"]["id"], "post_id": str(post.id)},
        )
        assert r.status_code == 200, r.content
        # The post is a placeholder in production, so the card says the Mac is writing it.
        assert r.json()["idea"]["column"] == "Writing" and r.json()["idea"]["post_id"] == str(post.id)
        idea = Idea.objects.get(id=idea_id)
        assert idea.post_id == post.id
        board_url = reverse("composer:idea_board", kwargs={"workspace_id": workspace.id})
        assert "Your Mac is writing this post" in owner_client.get(board_url).content.decode()
        # The writer submits the finished post: the idea moves to Written.
        _submit(api, linkedin, source_id=f"idea:{idea_id}", ready=True)
        assert Idea.objects.get(id=idea_id).group.name == "Written"
        assert "Your Mac is writing this post" not in owner_client.get(board_url).content.decode()
        # The card links to the post, and a later move back to Write these doesn't write it twice.
        board = owner_client.get(reverse("composer:idea_board", kwargs={"workspace_id": workspace.id}))
        assert (
            reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": post.id}) in board.content.decode()
        )
        _post_json(
            api,
            f"/api/v1/review/chat/{claimed['request']['id']}/complete",
            {"claim_token": claimed["request"]["claim_token"], "reply": "Writing it.", "changed": True},
        )
        _move(owner_client, workspace, idea_id, "Write these")
        assert WorkspaceChatRequest.objects.filter(workspace=workspace).count() == 1

    def test_the_chat_moves_an_idea_between_columns_and_shows_ideas_on_the_calendar(self, api, owner_client, workspace):
        idea_id = _batch(api)["ideas"][1]["id"]
        url = reverse("review:chat_send", kwargs={"workspace_id": workspace.id})
        owner_client.post(url, {"body": "Discard idea 2", "page": "/x/"}, HTTP_HX_REQUEST="true")
        claimed = _post_json(api, "/api/v1/review/chat/claim", {}).json()
        assert claimed["request"]["idea"] is None
        calendar = api.get("/api/v1/review/chat/calendar").json()
        assert {i["number"] for i in calendar["ideas"]} == {1, 2, 3}
        r = _post_json(
            api,
            f"/api/v1/review/chat/ideas/{idea_id}/move",
            {"request_id": claimed["request"]["id"], "column": "Discarded"},
        )
        assert r.status_code == 200 and r.json()["outcome"] == "Moved to Discarded."
        assert Idea.objects.get(id=idea_id).group.name == "Discarded"
        bad = _post_json(
            api,
            f"/api/v1/review/chat/ideas/{idea_id}/move",
            {"request_id": claimed["request"]["id"], "column": "Written"},
        )
        assert bad.status_code == 422

    def test_an_idea_written_by_hand_can_be_picked_too(self, api, owner_client, workspace):
        ideas.ensure_columns(workspace)
        group = IdeaGroup.objects.get(workspace=workspace, name="Ideas")
        idea = Idea.objects.create(
            workspace=workspace, group=group, title="Buffett's last letter", description="Why it matters."
        )
        _move(owner_client, workspace, idea.id, "Write these")
        claimed = _post_json(api, "/api/v1/review/chat/claim", {}).json()
        assert claimed["request"]["idea"]["title"] == "Buffett's last letter"
        assert claimed["request"]["idea"]["research"] is None


@pytest.mark.django_db
def test_an_agent_can_post_a_chat_message_that_no_request_started(api, workspace):
    r = _post_json(
        api, "/api/v1/review/chat/messages", {"body": "The Sunday research found no ideas: Codex was signed out."}
    )
    assert r.status_code == 201, r.content
    message = WorkspaceChatMessage.objects.get(workspace=workspace)
    assert message.role == "agent" and message.request_id is None


@pytest.mark.django_db
class TestNoUnassignedColumn:
    """EXE-282: the board shows only its five columns. Cards from the upstream "Unassigned" column show in Ideas."""

    def _columns(self, owner_client, workspace):
        html = owner_client.get(reverse("composer:idea_board", kwargs={"workspace_id": workspace.id})).content.decode()
        return html

    def test_an_unassigned_card_shows_in_ideas_and_keeps_its_data(self, api, owner_client, workspace):
        unassigned = IdeaGroup.objects.create(workspace=workspace, name="Unassigned", position=0)
        stray = Idea.objects.create(
            workspace=workspace, group=unassigned, title="Stripe tender offer", description="Notes."
        )
        loose = Idea.objects.create(workspace=workspace, group=None, title="Fed minutes", description="")
        _batch(api, count=1)

        r = owner_client.get(reverse("composer:idea_board", kwargs={"workspace_id": workspace.id}))
        assert r.status_code == 200
        columns = [(c["label"], [i.title for i in c["ideas"]]) for c in r.context["columns"]]
        assert [label for label, _ in columns] == list(ideas.COLUMNS)
        assert "Unassigned" not in [label for label, _ in columns]
        in_ideas = dict(columns)[ideas.IDEAS]
        assert "Stripe tender offer" in in_ideas and "Fed minutes" in in_ideas and len(in_ideas) == 3
        html = r.content.decode()
        assert "Stripe tender offer" in html and "Fed minutes" in html

        # Nothing was deleted or moved: the group and both rows are as they were.
        assert IdeaGroup.objects.filter(id=unassigned.id).exists()
        stray.refresh_from_db()
        loose.refresh_from_db()
        assert stray.group_id == unassigned.id and stray.description == "Notes." and loose.group_id is None

        # The card reads as an Ideas card to the chat, and moving it puts it in the column it is moved to.
        calendar = api.get("/api/v1/review/chat/calendar").json()
        assert {i["title"]: i["column"] for i in calendar["ideas"]}["Stripe tender offer"] == ideas.IDEAS
        _move(owner_client, workspace, stray.id, "Discarded")
        assert Idea.objects.get(id=stray.id).group.name == "Discarded"
