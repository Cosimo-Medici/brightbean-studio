# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""The daily clearing of the Ideas boards, and the daily batches (EXE-330).

Once a New York day the hub clears every card in Discarded and every card that has been in Ideas for more than five
days, on every board. Runs against the real PostgreSQL test database, through the real API with a real key, and
through the board the owner sees.
"""

from __future__ import annotations

import datetime as dt

import pytest
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import Idea
from apps.review import ideas
from apps.review.models import IdeaClearing, IdeaOutput, ReviewIdea

from .test_idea_expiry import _board, _card, _ny
from .test_ideas import _move, _topic
from .test_review import (  # noqa: F401 - pytest fixtures are found by name
    _post_json,
    api,
    bluesky,
    linkedin,
    owner,
    owner_client,
    workspace,
)

UTC = dt.UTC


def _submit(api, batch, count=1, pipeline="linkedin", origin="daily"):
    topics = []
    for n in range(1, count + 1):
        topic = _topic(n)
        topic.update({"headline": f"{batch} story {n}", "pipeline": pipeline})
        topics.append(topic)
    r = _post_json(api, "/api/v1/review/ideas", {"batch": batch, "ideas": topics, "origin": origin})
    assert r.status_code == 200, r.content
    return r.json()


def _reached(idea_id, when):
    """Pretend the card reached the board at *when*."""
    Idea.objects.filter(id=idea_id).update(created_at=when)


def _typed(workspace, title, column="Ideas"):
    """A card the owner typed, with no research row, as cards typed before EXE-328 are."""
    return Idea.objects.create(workspace=workspace, title=title, group=ideas.ensure_columns(workspace)[column])


def _cleared(idea_id) -> bool:
    return ReviewIdea.objects.filter(idea_id=idea_id, cleared_at__isnull=False).exists()


@pytest.mark.django_db
class TestFiveDays:
    def test_a_card_is_cleared_after_more_than_five_new_york_days_in_ideas(self, api, workspace):
        idea_id = _submit(api, "2026-12-10")["ideas"][0]["id"]
        # 10 p.m. on 10 December in New York is 11 December in UTC. The card counts from 10 December.
        _reached(idea_id, _ny(2026, 12, 10, 22).astimezone(UTC))
        # 11:59 p.m. on 15 December: five days. It stays.
        assert ideas.clear_workspace(workspace, _ny(2026, 12, 15, 23, 59).astimezone(UTC)).cleared == []
        assert not _cleared(idea_id)
        # Half past midnight on 16 December: six days. It is cleared.
        at = _ny(2026, 12, 16, 0, 30).astimezone(UTC)
        clearing = ideas.clear_workspace(workspace, at)
        assert [c["idea"] for c in clearing.cleared] == [idea_id]
        row = ReviewIdea.objects.get(idea_id=idea_id)
        assert (row.cleared_at, row.cleared_from) == (at, "Ideas")
        # The card itself is untouched: it is still in Ideas, and only the board hides it.
        assert Idea.objects.get(id=idea_id).group.name == "Ideas"

    def test_the_age_label_and_the_clearing_count_the_same_days(self, api, owner_client, workspace):
        idea_id = _submit(api, "2026-12-10")["ideas"][0]["id"]
        _reached(idea_id, timezone.now() - dt.timedelta(days=5))
        assert "5 days old" in _card(_board(owner_client, workspace), "2026-12-10 story 1")
        assert ideas.clearing_preview(workspace) == []

    def test_a_card_moved_back_into_ideas_starts_its_five_days_again(self, api, owner_client, workspace):
        idea_id = _submit(api, "2026-12-01")["ideas"][0]["id"]
        _reached(idea_id, timezone.now() - dt.timedelta(days=20))
        _move(owner_client, workspace, idea_id, "Discarded")
        _move(owner_client, workspace, idea_id, "Ideas")
        row = ReviewIdea.objects.get(idea_id=idea_id)
        assert row.ideas_since is not None and timezone.now() - row.ideas_since < dt.timedelta(minutes=1)
        # Its age reads from the move, and the clearing leaves it for five more days.
        assert "Today" in _card(_board(owner_client, workspace), "2026-12-01 story 1")
        assert ideas.clearing_preview(workspace) == []
        assert ideas.clearing_preview(workspace, timezone.now() + dt.timedelta(days=5)) == []
        later = ideas.clearing_preview(workspace, timezone.now() + dt.timedelta(days=6))
        assert [c["idea"] for c in later] == [idea_id]

    def test_a_card_the_owner_typed_is_cleared_too(self, workspace):
        typed = _typed(workspace, "My own idea")
        Idea.objects.filter(id=typed.id).update(created_at=timezone.now() - dt.timedelta(days=9))
        discarded = _typed(workspace, "Thrown out", "Discarded")
        clearing = ideas.clear_workspace(workspace)
        assert {(c["title"], c["column"], c["origin"]) for c in clearing.cleared} == {
            ("My own idea", "Ideas", "owner"),
            ("Thrown out", "Discarded", "owner"),
        }
        assert _cleared(typed.id) and _cleared(discarded.id)


@pytest.mark.django_db
class TestWhatIsCleared:
    def test_discarded_is_emptied_and_write_these_writing_and_written_are_never_touched(
        self, api, owner_client, workspace
    ):
        ids = [i["id"] for i in _submit(api, "2026-12-16", count=5)["ideas"]]
        old = timezone.now() - dt.timedelta(days=30)
        for i in ids:
            _reached(i, old)
        _move(owner_client, workspace, ids[0], "Discarded")
        columns = ideas.ensure_columns(workspace)
        for i, name in ((ids[1], "Write these"), (ids[2], "Writing"), (ids[3], "Written")):
            Idea.objects.filter(id=i).update(group=columns[name])
        written = IdeaOutput.objects.create(
            workspace=workspace, idea_id=ids[3], format="linkedin", status=IdeaOutput.Status.WRITTEN
        )
        clearing = ideas.clear_workspace(workspace)
        assert {(c["idea"], c["column"]) for c in clearing.cleared} == {(ids[0], "Discarded"), (ids[4], "Ideas")}
        for i in ids[1:4]:
            assert not _cleared(i)
        assert {Idea.objects.get(id=i).group.name for i in ids[1:4]} == {"Write these", "Writing", "Written"}
        written.refresh_from_db()
        assert written.status == IdeaOutput.Status.WRITTEN

    def test_a_cleared_idea_keeps_its_work_on_another_board(self, api, owner_client, workspace):
        idea_id = _submit(api, "2026-12-16")["ideas"][0]["id"]
        IdeaOutput.objects.create(
            workspace=workspace, idea_id=idea_id, format="tweet", status=IdeaOutput.Status.WRITTEN
        )
        _move(owner_client, workspace, idea_id, "Discarded")
        ideas.clear_workspace(workspace)
        idea = Idea.objects.select_related("review_idea", "group").get(id=idea_id)
        assert ideas.board_column(idea, ideas.LINKEDIN) is None
        assert ideas.board_column(idea, ideas.TWEET) == "Written"

    def test_a_card_with_work_queued_or_being_written_stays(self, api, owner_client, workspace):
        idea_id = _submit(api, "2026-12-16")["ideas"][0]["id"]
        _move(owner_client, workspace, idea_id, "Discarded")
        IdeaOutput.objects.create(
            workspace=workspace, idea_id=idea_id, format="tweet", status=IdeaOutput.Status.WRITING
        )
        assert ideas.clear_workspace(workspace).cleared == []

    def test_every_board_is_cleared(self, api, owner_client, workspace):
        for pipeline in ("linkedin", "essay", "thought"):
            idea_id = _submit(api, f"2026-12-16-{pipeline}", pipeline=pipeline)["ideas"][0]["id"]
            _move(owner_client, workspace, idea_id, "Discarded")
        # An idea whose own type is a tweet shows on no board, and is cleared by the same rule. The row is as the hub
        # holds a daily tweet idea from before 17 December 2026.
        old = _submit(api, "2026-12-16-old")["ideas"][0]["id"]
        _move(owner_client, workspace, old, "Discarded")
        ReviewIdea.objects.filter(idea_id=old).update(pipeline="tweet", formats=["tweet"])
        cleared = ideas.clear_workspace(workspace).cleared
        assert sorted(c["pipeline"] for c in cleared) == ["essay", "linkedin", "thought", "tweet"]


@pytest.mark.django_db
class TestOncePerDay:
    def test_the_clearing_runs_once_per_new_york_day(self, api, owner_client, workspace):
        first, second = [i["id"] for i in _submit(api, "2026-12-16", count=2)["ideas"]]
        _move(owner_client, workspace, first, "Discarded")
        morning = _ny(2026, 12, 16, 0, 30).astimezone(UTC)
        assert ideas.clear_due(morning) == 1
        # A card discarded later that day waits for the next day's clearing.
        _move(owner_client, workspace, second, "Discarded")
        assert ideas.clear_due(_ny(2026, 12, 16, 23, 30).astimezone(UTC)) == 0
        assert not _cleared(second)
        assert ideas.clear_due(_ny(2026, 12, 17, 0, 30).astimezone(UTC)) == 1
        assert _cleared(second)
        assert list(IdeaClearing.objects.filter(workspace=workspace).values_list("day", flat=True)) == [
            dt.date(2026, 12, 17),
            dt.date(2026, 12, 16),
        ]

    def test_the_clearing_runs_before_the_expiry_so_an_expired_card_reads_expired_for_a_day(self, api, workspace):
        topic = _topic(1)
        topic.update({"expires_on": "2026-12-12"})
        r = _post_json(api, "/api/v1/review/ideas", {"batch": "2026-12-11", "ideas": [topic], "origin": "daily"})
        idea_id = r.json()["ideas"][0]["id"]
        at = _ny(2026, 12, 13, 0, 30).astimezone(UTC)
        assert (ideas.clear_due(at), ideas.expire_due(at)) == (0, 1)
        assert not _cleared(idea_id)
        assert ideas.clear_due(_ny(2026, 12, 14, 0, 30).astimezone(UTC)) == 1


@pytest.mark.django_db
class TestOffTheBoard:
    def test_a_cleared_card_leaves_the_board_and_the_chat_listing_but_research_still_receives_it(
        self, api, owner_client, workspace
    ):
        kept, gone = [i["id"] for i in _submit(api, "2026-12-16", count=2)["ideas"]]
        _move(owner_client, workspace, gone, "Discarded")
        ideas.clear_workspace(workspace)
        html = _board(owner_client, workspace)
        assert "2026-12-16 story 1" in html and "2026-12-16 story 2" not in html
        chat = api.get("/api/v1/review/chat/calendar").json()["ideas"]
        assert [i["id"] for i in chat] == [kept]
        research = {i["id"]: i for i in api.get("/api/v1/review/ideas").json()["ideas"]}
        assert research[gone]["cleared"] is True and research[gone]["column"] == "Cleared"
        assert research[gone]["cleared_on"] == ideas.today().isoformat()
        assert research[kept]["cleared"] is False and research[kept]["column"] == "Ideas"

    def test_research_receives_cleared_ideas_for_thirty_days(self, api, owner_client, workspace):
        idea_id = _submit(api, "2026-12-16")["ideas"][0]["id"]
        _move(owner_client, workspace, idea_id, "Discarded")
        ideas.clear_workspace(workspace)
        listed = lambda days: [  # noqa: E731
            i["id"] for i in ideas.listing(workspace, cleared=True, now=timezone.now() + dt.timedelta(days=days))
        ]
        assert listed(ideas.CLEARED_RESEARCH_DAYS - 1) == [idea_id]
        assert listed(ideas.CLEARED_RESEARCH_DAYS + 1) == []

    def test_the_ideas_waiting_count_leaves_out_cleared_cards(self, api, workspace):
        from apps.review import control

        ids = [i["id"] for i in _submit(api, "2026-12-01", count=2)["ideas"]]
        _reached(ids[0], timezone.now() - dt.timedelta(days=10))
        ideas.clear_workspace(workspace)
        assert control.content(workspace)["ideas_waiting"] == 1


@pytest.mark.django_db
class TestRestore:
    def test_a_day_of_clearing_can_be_restored_to_its_columns(self, api, owner_client, workspace):
        old, discarded = [i["id"] for i in _submit(api, "2026-12-01", count=2)["ideas"]]
        _reached(old, timezone.now() - dt.timedelta(days=10))
        _move(owner_client, workspace, discarded, "Discarded")
        clearing = ideas.clear_workspace(workspace)
        assert len(clearing.cleared) == 2
        assert ideas.restore_cleared(workspace, day=clearing.day) == 2
        idea = Idea.objects.select_related("review_idea", "group").get(id=discarded)
        assert ideas.board_column(idea, ideas.LINKEDIN) == "Discarded"
        # A card restored to Ideas starts its days again, so the next clearing doesn't take it back off.
        assert ideas.clearing_preview(workspace, timezone.now() + dt.timedelta(days=1)) == [
            {
                "idea": discarded,
                "title": "2026-12-01 story 2",
                "pipeline": "linkedin",
                "column": "Discarded",
                "origin": "daily",
                "days_in_ideas": None,
            }
        ]

    def test_a_cleared_card_the_chat_moves_is_back_on_the_board(self, api, workspace):
        idea_id = _submit(api, "2026-12-01")["ideas"][0]["id"]
        _reached(idea_id, timezone.now() - dt.timedelta(days=10))
        ideas.clear_workspace(workspace)
        moved = ideas.move(Idea.objects.get(id=idea_id), "Discarded")
        assert not _cleared(idea_id)
        assert ideas.board_column(moved, ideas.LINKEDIN) == "Discarded"

    def test_the_command_reports_without_changing_anything_then_runs_once(self, api, owner_client, workspace, capsys):
        import json

        idea_id = _submit(api, "2026-12-16")["ideas"][0]["id"]
        _move(owner_client, workspace, idea_id, "Discarded")
        _typed(workspace, "Typed and thrown out", "Discarded")
        call_command("clear_ideas")
        report = next(iter(json.loads(capsys.readouterr().out).values()))
        assert report["total"] == 2 and report["typed_by_owner"] == ["Typed and thrown out"]
        assert report["by_board"] == {"LinkedIn posts": {"Discarded": 2}}
        assert not IdeaClearing.objects.exists() and not _cleared(idea_id)
        call_command("clear_ideas", "--run")
        assert next(iter(json.loads(capsys.readouterr().out).values()))["total"] == 2
        call_command("clear_ideas", "--run")
        assert next(iter(json.loads(capsys.readouterr().out).values())) == {"already_ran_today": True}
        call_command("clear_ideas", "--restore", idea_id)
        assert not _cleared(idea_id)


@pytest.mark.django_db
class TestDailyBatches:
    def test_each_day_is_a_new_batch_and_a_same_day_repeat_makes_no_card(self, api, workspace):
        assert _submit(api, "2026-12-17", count=2)["created"] == 2
        assert _submit(api, "2026-12-17", count=2)["created"] == 0
        assert _submit(api, "2026-12-18", count=2)["created"] == 2
        assert _submit(api, "2026-12-17-thoughts", count=2, pipeline="thought")["created"] == 2
        assert ReviewIdea.objects.filter(workspace=workspace).count() == 6

    def test_the_chat_names_a_daily_batch_by_its_day(self, workspace, api):
        from apps.review.models import WorkspaceChatMessage

        _submit(api, "2026-12-17-thoughts", pipeline="thought")
        body = WorkspaceChatMessage.objects.filter(workspace=workspace).latest("created_at").body
        assert body.startswith("1 idea from the research on 17 December, at the top of its Ideas board:")
        assert ideas._batch_label("2026-12-17") == "the research on 17 December"
        assert ideas._batch_label("2026-12-17-thoughts") == "the research on 17 December"
        assert ideas._batch_label("2026-12-08-am") == "the daily research"
        assert ideas._batch_label("2026-02-30") == "the daily research"

    def test_the_founder_thoughts_board_says_the_research_is_daily(self, owner_client, workspace):
        url = reverse("composer:ideas_thoughts", kwargs={"workspace_id": workspace.id})
        html = owner_client.get(url).content.decode()
        assert "The daily research finds more to fill the gaps." in html
        assert "Sunday" not in html
