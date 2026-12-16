# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""Age and expiry for the cards on the Ideas board (EXE-282).

Runs against the real PostgreSQL test database, through the real API with a
real key, and through the board the owner sees.
"""

from __future__ import annotations

import datetime as dt
import importlib

import pytest
from background_task.models import Task
from django.db import connection
from django.db.models.fields import NOT_PROVIDED
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import Idea
from apps.review import ideas
from apps.review.models import ReviewIdea, WorkspaceChatMessage, WorkspaceChatRequest
from apps.review.posting_days import POSTING_ZONE
from apps.review.tasks import IDEA_EXPIRY_INTERVAL_SECONDS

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


def _ny(year, month, day, hour=12, minute=0):
    """A New York wall-clock time as an aware datetime."""
    return dt.datetime(year, month, day, hour, minute, tzinfo=POSTING_ZONE)


def _timed(n, expires_on=None, news_date=None, reason=None):
    topic = _topic(n)
    topic.update({"news_date": news_date, "expires_on": expires_on, "expires_reason": reason})
    return topic


def _submit(api, topics, batch="2026-12-07"):
    return _post_json(api, "/api/v1/review/ideas", {"batch": batch, "ideas": topics})


def _board(owner_client, workspace) -> str:
    return owner_client.get(reverse("composer:idea_board", kwargs={"workspace_id": workspace.id})).content.decode()


def _card(html: str, title: str) -> str:
    """The HTML of the card whose title is *title*."""
    end = html.index(f">{title}</h4>")
    start = html.rindex('<div class="idea-card', 0, end)
    close = html.index('<div class="idea-card', end) if '<div class="idea-card' in html[end:] else len(html)
    return html[start:close]


def _title(n):
    return f"Anthropic story {n}, December 2026"


# ---------------------------------------------------------------------------
# The API fields
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestTimingFields:
    def test_the_fields_are_stored_as_columns_and_returned(self, api, workspace):
        r = _submit(
            api,
            [
                _timed(1, "2026-12-18", "2026-12-05", "The vote is on 18 December."),
                _timed(2),
            ],
        )
        assert r.status_code == 200, r.content
        first, second = r.json()["ideas"]
        assert first["news_date"] == "2026-12-05"
        assert first["expires_on"] == "2026-12-18"
        assert first["expires_reason"] == "The vote is on 18 December."
        assert first["expired"] is False
        assert second["expires_on"] is None and second["news_date"] is None and second["expires_reason"] is None
        row = ReviewIdea.objects.get(idea_id=first["id"])
        assert row.news_date == dt.date(2026, 12, 5)
        assert row.expires_on == dt.date(2026, 12, 18)
        assert row.expires_reason == "The vote is on 18 December."
        listed = {i["id"]: i for i in api.get("/api/v1/review/ideas").json()["ideas"]}
        assert listed[first["id"]]["expires_on"] == "2026-12-18"

    def test_an_older_client_that_sends_no_fields_still_works(self, api, workspace):
        r = _submit(api, [_topic(1), _topic(2)])
        assert r.status_code == 200, r.content
        assert (
            ReviewIdea.objects.filter(workspace=workspace, expires_on__isnull=True, news_date__isnull=True).count() == 2
        )

    def test_empty_values_mean_no_expiry(self, api, workspace):
        topic = _topic(1)
        topic.update({"news_date": "", "expires_on": None, "expires_reason": "  "})
        r = _submit(api, [topic])
        assert r.status_code == 200, r.content
        row = ReviewIdea.objects.get(workspace=workspace)
        assert (row.news_date, row.expires_on, row.expires_reason) == (None, None, None)

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("expires_on", "next Friday"),
            ("expires_on", "2026-13-01"),
            ("expires_on", "2026-W51-5"),
            ("expires_on", "2026-12-18T00:00:00"),
            ("news_date", "18/12/2026"),
            ("news_date", 20261218),
        ],
    )
    def test_a_date_that_isnt_an_iso_date_is_refused_and_nothing_is_created(self, api, workspace, key, value):
        good = _timed(1, "2026-12-18")
        bad = _timed(2, "2026-12-18")
        bad[key] = value
        r = _submit(api, [good, bad])
        assert r.status_code == 422
        assert f"Idea 2 has a {key} that isn't a date in the form 2026-12-18." in r.content.decode()
        assert not Idea.objects.filter(workspace=workspace).exists()

    def test_a_repeat_submit_updates_the_dates_on_a_card_still_in_ideas(self, api, workspace):
        _submit(api, [_timed(1, "2026-12-18")])
        _submit(api, [_timed(1, "2026-12-20", reason="Moved to the 20th.")])
        row = ReviewIdea.objects.get(workspace=workspace)
        assert row.expires_on == dt.date(2026, 12, 20) and row.expires_reason == "Moved to the 20th."

    def test_the_sunday_message_adds_the_expiry_date_after_a_time_sensitive_idea(self, api, workspace):
        _submit(api, [_timed(1, "2026-12-18", reason="The vote."), _timed(2)])
        body = WorkspaceChatMessage.objects.get(workspace=workspace).body
        first, second = body.split("\n\n")[1:3]
        assert first == (
            f"1. {_title(1)} (LinkedIn post)\nYour take: Amazon gains either way, 1. Anthropic's investors pay.\n"
            "Expires on Friday, 18 December."
        )
        assert second == (
            f"2. {_title(2)} (LinkedIn post)\nYour take: Amazon gains either way, 2. Anthropic's investors pay."
        )
        assert "Expires" not in second


# ---------------------------------------------------------------------------
# The labels
# ---------------------------------------------------------------------------


class TestLabels:
    @pytest.mark.parametrize(
        ("created", "now", "label"),
        [
            (_ny(2026, 12, 8, 0, 5), _ny(2026, 12, 8, 23, 55), "Today"),
            # 10:30 p.m. in New York is 3:30 a.m. the next day in UTC. The age counts New York days.
            (_ny(2026, 12, 7, 22, 30), _ny(2026, 12, 8, 7), "1 day old"),
            (_ny(2026, 12, 8, 7), _ny(2026, 12, 8, 22, 30), "Today"),
            (_ny(2026, 12, 2), _ny(2026, 12, 8), "6 days old"),
            (_ny(2026, 12, 1), _ny(2026, 12, 8), "1 week old"),
            (_ny(2026, 11, 26), _ny(2026, 12, 8), "1 week old"),
            (_ny(2026, 11, 17), _ny(2026, 12, 8), "3 weeks old"),
        ],
    )
    def test_the_age(self, created, now, label):
        assert ideas.age_label(created.astimezone(UTC), now.astimezone(UTC)) == label

    @pytest.mark.parametrize(
        ("expires_on", "label"),
        [
            (dt.date(2026, 12, 12), "Expires in 4 days"),
            (dt.date(2026, 12, 10), "Expires in 2 days"),
            (dt.date(2026, 12, 9), "Expires tomorrow"),
            (dt.date(2026, 12, 8), "Expires today"),
            (dt.date(2026, 12, 7), "Expired on 7 December"),
        ],
    )
    def test_the_expiry(self, expires_on, label):
        # 11 p.m. on 8 December in New York is already 9 December in UTC.
        assert ideas.expiry_label(expires_on, _ny(2026, 12, 8, 23).astimezone(UTC)) == label


@pytest.mark.django_db
class TestBoard:
    def test_a_card_in_ideas_shows_its_age_and_when_it_expires(self, api, owner_client, workspace):
        today = ideas.today()
        _submit(api, [_timed(1, (today + dt.timedelta(days=4)).isoformat()), _timed(2)])
        Idea.objects.filter(title=_title(2)).update(created_at=timezone.now() - dt.timedelta(days=21))
        html = _board(owner_client, workspace)
        first, second = _card(html, _title(1)), _card(html, _title(2))
        assert "Today" in first and "Expires in 4 days" in first
        assert "3 weeks old" in second and "Expires" not in second

    def test_a_card_outside_ideas_shows_neither(self, api, owner_client, workspace):
        today = ideas.today()
        idea_id = _submit(api, [_timed(1, today.isoformat())]).json()["ideas"][0]["id"]
        for column in ("Write these", "Discarded"):
            _move(owner_client, workspace, idea_id, column)
            card = _card(_board(owner_client, workspace), _title(1))
            assert "Today" not in card and "Expire" not in card

    def test_a_drop_returns_the_card_as_it_reads_in_its_column(self, api, owner_client, workspace):
        today = ideas.today()
        idea_id = _submit(api, [_timed(1, (today + dt.timedelta(days=1)).isoformat())]).json()["ideas"][0]["id"]
        group = ideas.ensure_columns(workspace)["Write these"]
        url = reverse("composer:idea_move", kwargs={"workspace_id": workspace.id, "idea_id": idea_id})
        r = owner_client.post(url, {"group": str(group.id), "position": 0}, HTTP_ACCEPT="application/json")
        assert r.status_code == 200
        body = r.json()
        assert body["group_id"] == str(group.id)
        assert "Queued." in body["card_html"] and "Expires" not in body["card_html"]
        back = owner_client.post(
            url,
            {"group": str(ideas.ensure_columns(workspace)["Ideas"].id), "position": 0},
            HTTP_ACCEPT="application/json",
        )
        assert "Expires tomorrow" in back.json()["card_html"]


# ---------------------------------------------------------------------------
# The expiry task
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestExpiry:
    def _three(self, api):
        """Idea 1 is current to 12 December, idea 2 to 20 December, and idea 3 never goes stale."""
        r = _submit(api, [_timed(1, "2026-12-12", "2026-12-01"), _timed(2, "2026-12-20"), _timed(3)])
        return [i["id"] for i in r.json()["ideas"]]

    def test_an_idea_expires_the_day_after_its_last_day_in_new_york(self, api, workspace):
        first, second, third = self._three(api)
        # 10 p.m. on 12 December in New York is 13 December in UTC. Idea 1 is still current.
        assert ideas.expire_due(_ny(2026, 12, 12, 22).astimezone(UTC)) == 0
        assert Idea.objects.get(id=first).group.name == "Ideas"
        # Half past midnight on 13 December in New York.
        at = _ny(2026, 12, 13, 0, 30).astimezone(UTC)
        assert ideas.expire_due(at) == 1
        moved = Idea.objects.get(id=first)
        assert moved.group.name == "Discarded"
        assert ReviewIdea.objects.get(idea_id=first).expired_at == at
        assert {Idea.objects.get(id=i).group.name for i in (second, third)} == {"Ideas"}

    def test_it_is_idempotent(self, api, workspace):
        first, *_ = self._three(api)
        at = _ny(2026, 12, 14).astimezone(UTC)
        assert ideas.expire_due(at) == 1
        stamp = ReviewIdea.objects.get(idea_id=first).expired_at
        assert ideas.expire_due(at) == 0
        assert ideas.expire_due(_ny(2026, 12, 15).astimezone(UTC)) == 0
        assert ReviewIdea.objects.get(idea_id=first).expired_at == stamp

    def test_only_a_card_in_ideas_expires(self, api, owner_client, workspace, linkedin):
        r = _submit(api, [_timed(n, "2026-12-12") for n in (1, 2, 3, 4)])
        ids = [i["id"] for i in r.json()["ideas"]]
        _move(owner_client, workspace, ids[1], "Write these")
        _move(owner_client, workspace, ids[2], "Discarded")
        writing = Idea.objects.get(id=ids[3])
        writing.group = ideas.ensure_columns(workspace)["Writing"]
        writing.save(update_fields=["group"])
        assert ideas.expire_due(_ny(2026, 12, 20).astimezone(UTC)) == 1
        columns = {i: Idea.objects.get(id=i).group.name for i in ids}
        assert columns == {ids[0]: "Discarded", ids[1]: "Write these", ids[2]: "Discarded", ids[3]: "Writing"}
        rows = {i: ReviewIdea.objects.get(idea_id=i) for i in ids}
        assert rows[ids[0]].expired_at is not None
        assert all(rows[i].expired_at is None for i in ids[1:])

    def test_an_expired_card_reads_expired_and_one_the_owner_discarded_does_not(self, api, owner_client, workspace):
        first, second, _ = self._three(api)
        _move(owner_client, workspace, second, "Discarded")
        ideas.expire_due(_ny(2026, 12, 13, 9).astimezone(UTC))
        html = _board(owner_client, workspace)
        assert "Expired on 12 December" in _card(html, _title(1))
        assert "Expired" not in _card(html, _title(2))
        listed = {i["id"]: i for i in api.get("/api/v1/review/ideas").json()["ideas"]}
        assert listed[first]["expired"] is True and listed[first]["column"] == "Discarded"
        assert listed[second]["expired"] is False and listed[second]["column"] == "Discarded"

    def test_a_card_the_owner_drags_back_stays(self, api, owner_client, workspace):
        first, *_ = self._three(api)
        ideas.expire_due(_ny(2026, 12, 13, 9).astimezone(UTC))
        assert _move(owner_client, workspace, first, "Ideas").status_code == 204
        row = ReviewIdea.objects.get(idea_id=first)
        assert row.restored_at is not None
        # No write request: the move into Ideas starts nothing.
        assert not WorkspaceChatRequest.objects.filter(workspace=workspace).exists()
        assert ideas.expire_due(_ny(2026, 12, 30).astimezone(UTC)) == 1  # idea 2 expires; idea 1 stays
        assert Idea.objects.get(id=first).group.name == "Ideas"
        card = _card(_board(owner_client, workspace), _title(1))
        assert "Today" in card and "Expire" not in card
        # Discarded by the owner later, it reads as an ordinary discarded card.
        _move(owner_client, workspace, first, "Discarded")
        assert "Expired" not in _card(_board(owner_client, workspace), _title(1))

    def test_a_card_the_chat_brings_back_stays(self, api, workspace):
        first, *_ = self._three(api)
        ideas.expire_due(_ny(2026, 12, 13, 9).astimezone(UTC))
        ideas.move(Idea.objects.select_related("workspace").get(id=first), "Ideas")
        assert ReviewIdea.objects.get(idea_id=first).restored_at is not None
        assert ideas.expire_due(_ny(2026, 12, 14).astimezone(UTC)) == 0
        assert Idea.objects.get(id=first).group.name == "Ideas"

    def test_the_task_is_registered_to_repeat_hourly(self):
        task = Task.objects.filter(verbose_name="run_idea_expiry_cycle").first()
        assert task is not None, "run_idea_expiry_cycle was never registered, so expired ideas would stay in Ideas"
        assert task.repeat == IDEA_EXPIRY_INTERVAL_SECONDS == 3600
        from apps.review.apps import ReviewConfig

        ReviewConfig._register_tasks(sender=None)
        assert Task.objects.filter(verbose_name="run_idea_expiry_cycle").count() == 1

    def test_the_task_body_moves_the_expired_ideas(self, api, workspace):
        first, *_ = self._three(api)
        ReviewIdea.objects.filter(idea_id=first).update(expires_on=ideas.today() - dt.timedelta(days=1))
        from apps.review.tasks import run_idea_expiry_cycle

        run_idea_expiry_cycle.now()
        assert Idea.objects.get(id=first).group.name == "Discarded"


# ---------------------------------------------------------------------------
# The migration
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_the_migration_only_adds_nullable_columns_with_no_default():
    migration = importlib.import_module("apps.review.migrations.0006_idea_expiry").Migration
    names = set()
    for op in migration.operations:
        assert type(op).__name__ == "AddField" and op.model_name == "reviewidea"
        assert op.field.null is True and not op.field.has_default() and op.field.db_default is NOT_PROVIDED
        names.add(op.name)
    assert names == {"news_date", "expires_on", "expires_reason", "expired_at", "restored_at"}
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_name, is_nullable, column_default FROM information_schema.columns "
            "WHERE table_name = 'review_idea' AND column_name = ANY(%s)",
            [sorted(names)],
        )
        columns = cursor.fetchall()
    assert {c[0] for c in columns} == names
    assert all(nullable == "YES" and default is None for _, nullable, default in columns)
