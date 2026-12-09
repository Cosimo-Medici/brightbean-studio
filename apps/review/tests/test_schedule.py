# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""The Schedule button on a LinkedIn post: the default, a picked time, Change time, and Unschedule (EXE-282).

Eliot, 8 December 2026: "pressing schedule should bring up a choice to schedule
it for a different day / time (I will usually just use default)." Runs against
the real PostgreSQL test database through the real pages and the real API.
"""

from __future__ import annotations

import datetime as dt
import html as html_lib

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import PlatformPost, Post
from apps.review import posting_days, services
from apps.review.models import WorkspaceChatRequest
from apps.review.posting_days import POSTING_ZONE, next_open_slot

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


def _url(name, workspace, post):
    return reverse(f"review:{name}", kwargs={"workspace_id": workspace.id, "post_id": post.id})


def _untimed(api, linkedin, source_id):
    post = _submit(api, linkedin, source_id=source_id)
    PlatformPost.objects.filter(post=post).update(planned_at=None)
    Post.objects.filter(id=post.id).update(proposed_publish_at=None)
    return Post.objects.get(id=post.id)


def _ny(days, clock):
    """A New York day *days* from today at *clock*, as the panel sends it, and the instant it means."""
    day = timezone.now().astimezone(POSTING_ZONE).date() + dt.timedelta(days=days)
    at = dt.datetime.combine(day, dt.time.fromisoformat(clock), tzinfo=POSTING_ZONE)
    return {"when": "pick", "date": day.isoformat(), "time": clock}, at


def _page(client, workspace, post) -> str:
    return html_lib.unescape(client.get(_url("item", workspace, post)).content.decode())


@pytest.mark.django_db
class TestScheduleButton:
    def test_the_panel_states_the_default_and_one_click_confirms_it(self, api, owner_client, workspace, linkedin):
        post = _untimed(api, linkedin, "weekly:s-1")
        slot = next_open_slot(linkedin)
        today = timezone.now().astimezone(POSTING_ZONE).date()
        assert slot.day > today, "the default is never today"
        page = _page(owner_client, workspace, post)
        assert "Approve and schedule" not in page and "data-schedule-panel" in page
        assert f"The default is the next open slot, {posting_days.when_label(slot.at)}" in page
        assert 'type="date"' in page and 'type="time"' in page and "New York time" in page
        assert "<script" not in page[page.index("data-schedule-panel") : page.index('id="review-live"')]

        r = owner_client.post(_url("schedule", workspace, post), {"when": "default"}, follow=True)
        pp = post.platform_posts.get()
        assert (pp.status, pp.scheduled_at) == ("scheduled", slot.at)
        page = html_lib.unescape(r.content.decode())
        assert f"Scheduled for {posting_days.when_label(slot.at)}" in page
        assert "Change time" in page and "Unschedule" in page

    def test_a_picked_time_can_be_a_weekend_or_today(self, api, owner_client, workspace, linkedin):
        post = _untimed(api, linkedin, "weekly:s-2")
        # The first Saturday from today.
        days = (5 - timezone.now().astimezone(POSTING_ZONE).weekday()) % 7 or 7
        data, at = _ny(days, "10:30")
        owner_client.post(_url("schedule", workspace, post), data)
        pp = post.platform_posts.get()
        assert (pp.status, pp.scheduled_at) == ("scheduled", at)
        assert at.astimezone(POSTING_ZONE).weekday() == 5

        other = _untimed(api, linkedin, "weekly:s-3")
        soon = (timezone.now() + dt.timedelta(minutes=30)).astimezone(POSTING_ZONE)
        owner_client.post(
            _url("schedule", workspace, other),
            {"when": "pick", "date": soon.date().isoformat(), "time": soon.strftime("%H:%M")},
        )
        assert other.platform_posts.get().status == "scheduled"

    def test_a_picked_time_one_minute_ahead_or_in_the_present_minute_is_accepted(self, api, owner, linkedin, workspace):
        now = timezone.now().replace(second=30, microsecond=0)
        for n, at in enumerate((now + dt.timedelta(minutes=1), now.replace(second=0))):
            post = _untimed(api, linkedin, f"weekly:s-min-{n}")
            services.schedule_post(post, owner, at=at.replace(second=0), now=now, confirm_taken=True)
            assert post.platform_posts.get().status == "scheduled"
            assert post.platform_posts.get().scheduled_at == at.replace(second=0)

    def test_a_picked_time_in_an_earlier_minute_is_refused(self, api, owner_client, workspace, linkedin):
        post = _untimed(api, linkedin, "weekly:s-4")
        past = (timezone.now() - dt.timedelta(minutes=2)).astimezone(POSTING_ZONE)
        r = owner_client.post(
            _url("schedule", workspace, post),
            {"when": "pick", "date": past.date().isoformat(), "time": past.strftime("%H:%M")},
            follow=True,
        )
        assert "That time has passed. Pick the present minute or a later one." in html_lib.unescape(r.content.decode())
        assert post.platform_posts.get().status == "pending_review"

    def test_a_day_another_post_holds_needs_a_second_click(self, api, owner, owner_client, workspace, linkedin):
        holder = _untimed(api, linkedin, "weekly:s-5")
        services.schedule_post(holder, owner)
        held = holder.platform_posts.get().scheduled_at.astimezone(POSTING_ZONE)
        Post.objects.filter(id=holder.id).update(title="The Apple post")
        post = _untimed(api, linkedin, "weekly:s-6")

        data = {"when": "pick", "date": held.date().isoformat(), "time": "16:00"}
        r = owner_client.post(_url("schedule", workspace, post), data)
        assert r.status_code == 302 and "?pick=" in r["Location"]
        assert post.platform_posts.get().status == "pending_review", "nothing changes before he confirms"
        page = html_lib.unescape(owner_client.get(r["Location"]).content.decode())
        assert '"The Apple post" is already set for' in page and "Schedule anyway" in page
        assert 'value="16:00"' in page and f'value="{held.date().isoformat()}"' in page
        assert "data-schedule-panel open" in page

        owner_client.post(_url("schedule", workspace, post), {**data, "confirm": "1"})
        pp = post.platform_posts.get()
        at = dt.datetime.combine(held.date(), dt.time(16, 0), tzinfo=POSTING_ZONE)
        assert (pp.status, pp.scheduled_at) == ("scheduled", at)

    def test_schedule_order_sets_posting_order_from_the_next_business_day(self, api, owner, linkedin):
        now = dt.datetime(2026, 12, 14, 9, tzinfo=POSTING_ZONE)  # Monday morning
        posts = [_untimed(api, linkedin, f"weekly:order-{n}") for n in range(3)]
        for post in posts:
            services.schedule_post(post, owner, now=now)
        days = [p.platform_posts.get().scheduled_at for p in posts]
        assert days == [
            dt.datetime(2026, 12, 15, 12, 15, tzinfo=POSTING_ZONE),
            dt.datetime(2026, 12, 16, 12, 15, tzinfo=POSTING_ZONE),
            dt.datetime(2026, 12, 17, 12, 15, tzinfo=POSTING_ZONE),
        ]

    def test_change_time_keeps_it_scheduled(self, api, owner, owner_client, workspace, linkedin):
        post = _untimed(api, linkedin, "weekly:s-7")
        services.schedule_post(post, owner)
        data, at = _ny(9, "08:45")
        owner_client.post(_url("schedule", workspace, post), data)
        pp = post.platform_posts.get()
        post.refresh_from_db()
        assert (pp.status, pp.scheduled_at, post.scheduled_at) == ("scheduled", at, at)
        assert "Scheduled for" in _page(owner_client, workspace, post)

    def test_change_time_default_can_return_the_post_to_its_own_day(self, api, owner, workspace, linkedin):
        post = _untimed(api, linkedin, "weekly:s-8")
        now = dt.datetime(2026, 12, 13, 15, tzinfo=POSTING_ZONE)
        services.schedule_post(post, owner, now=now)
        first = post.platform_posts.get().scheduled_at
        services.schedule_post(post, owner, at=first + dt.timedelta(days=3), now=now)
        # The default skips no day for the post itself, so it goes back to Monday.
        services.schedule_post(post, owner, now=now)
        assert post.platform_posts.get().scheduled_at == first

    def test_unschedule_returns_it_to_review_and_frees_the_day(self, api, owner, owner_client, workspace, linkedin):
        post = _untimed(api, linkedin, "weekly:s-9")
        slot = next_open_slot(linkedin)
        services.schedule_post(post, owner)
        assert next_open_slot(linkedin) != slot
        r = owner_client.post(_url("unschedule", workspace, post), follow=True)
        pp = post.platform_posts.get()
        post.refresh_from_db()
        assert (pp.status, pp.scheduled_at, pp.planned_at, post.scheduled_at) == ("pending_review", None, None, None)
        assert next_open_slot(linkedin) == slot
        page = html_lib.unescape(r.content.decode())
        assert "Unscheduled. It's back in review" in page and "data-schedule-panel" in page

    def test_a_failed_post_can_be_scheduled_again(self, api, owner, owner_client, workspace, linkedin):
        post = _untimed(api, linkedin, "weekly:s-10")
        services.schedule_post(post, owner)
        PlatformPost.objects.filter(post=post).update(status="failed", publish_error="LinkedIn refused the token.")
        page = _page(owner_client, workspace, post)
        assert "data-schedule-panel" in page
        data, at = _ny(4, "13:00")
        owner_client.post(_url("schedule", workspace, post), data)
        pp = post.platform_posts.get()
        assert (pp.status, pp.scheduled_at, pp.publish_error) == ("scheduled", at, "")

    def test_a_published_post_has_no_schedule_or_editor(self, api, owner_client, workspace, linkedin):
        post = _untimed(api, linkedin, "weekly:s-11")
        PlatformPost.objects.filter(post=post).update(status="published", published_at=timezone.now())
        page = _page(owner_client, workspace, post)
        assert "data-schedule-panel" not in page and 'id="review-edit-text"' not in page
        assert owner_client.post(_url("unschedule", workspace, post)).status_code == 302
        assert post.platform_posts.get().status == "published"


@pytest.mark.django_db
class TestChatSchedule:
    def _request(self, owner_client, workspace, body):
        owner_client.post(
            reverse("review:chat_send", kwargs={"workspace_id": workspace.id}),
            {"body": body, "page": "/"},
            HTTP_HX_REQUEST="true",
        )
        return WorkspaceChatRequest.objects.filter(workspace=workspace).latest("created_at")

    def test_schedule_at_a_named_time(self, api, owner_client, workspace, linkedin):
        post = _untimed(api, linkedin, "weekly:c-1")
        request = self._request(owner_client, workspace, "Schedule the Apple post for Friday at 9")
        _, at = _ny(6, "09:00")
        r = _post_json(
            api, f"/api/v1/review/chat/posts/{post.id}/schedule", {"request_id": str(request.id), "at": at.isoformat()}
        )
        assert r.status_code == 200, r.content
        pp = post.platform_posts.get()
        assert (pp.status, pp.scheduled_at) == ("scheduled", at)
        assert r.json()["outcomes"][0].startswith("Eliot on LinkedIn: scheduled for")

    def test_schedule_with_no_time_takes_the_default_and_approve_does_too(self, api, owner_client, workspace, linkedin):
        first = _untimed(api, linkedin, "weekly:c-2")
        second = _untimed(api, linkedin, "weekly:c-3")
        request = self._request(owner_client, workspace, "Schedule both")
        expected = next_open_slot(linkedin)
        r = _post_json(api, f"/api/v1/review/chat/posts/{first.id}/schedule", {"request_id": str(request.id)})
        assert r.status_code == 200, r.content
        assert first.platform_posts.get().scheduled_at == expected.at
        r = _post_json(api, f"/api/v1/review/chat/posts/{second.id}/approve", {"request_id": str(request.id)})
        assert r.status_code == 200, r.content
        assert second.platform_posts.get().scheduled_at > expected.at

    def test_a_named_time_on_a_held_day_is_scheduled_and_named(self, api, owner, owner_client, workspace, linkedin):
        holder = _untimed(api, linkedin, "weekly:c-4")
        Post.objects.filter(id=holder.id).update(title="The Tesla post")
        services.schedule_post(holder, owner)
        held = holder.platform_posts.get().scheduled_at
        post = _untimed(api, linkedin, "weekly:c-5")
        request = self._request(owner_client, workspace, "Put it on the same day at 4")
        at = held.astimezone(POSTING_ZONE).replace(hour=16, minute=0)
        r = _post_json(
            api, f"/api/v1/review/chat/posts/{post.id}/schedule", {"request_id": str(request.id), "at": at.isoformat()}
        )
        assert r.status_code == 200, r.content
        assert post.platform_posts.get().scheduled_at == at
        assert r.json()["outcomes"][-1] == '"The Tesla post" is also set for that day.'

    def test_unschedule(self, api, owner, owner_client, workspace, linkedin):
        post = _untimed(api, linkedin, "weekly:c-6")
        services.schedule_post(post, owner)
        request = self._request(owner_client, workspace, "Unschedule it")
        r = _post_json(api, f"/api/v1/review/chat/posts/{post.id}/unschedule", {"request_id": str(request.id)})
        assert r.status_code == 200, r.content
        assert r.json()["outcome"].startswith("Unscheduled.")
        assert post.platform_posts.get().status == "pending_review"
        r = _post_json(api, f"/api/v1/review/chat/posts/{post.id}/unschedule", {"request_id": str(request.id)})
        assert r.status_code == 409

    def test_move_keeps_working_on_a_scheduled_post(self, api, owner, owner_client, workspace, linkedin):
        post = _untimed(api, linkedin, "weekly:c-7")
        services.schedule_post(post, owner)
        request = self._request(owner_client, workspace, "Move it")
        _, at = _ny(10, "12:15")
        r = _post_json(
            api, f"/api/v1/review/chat/posts/{post.id}/move", {"request_id": str(request.id), "at": at.isoformat()}
        )
        assert r.status_code == 200, r.content
        pp = post.platform_posts.get()
        assert (pp.status, pp.scheduled_at) == ("scheduled", at)

    def test_the_calendar_lists_the_posting_days(self, api, owner, linkedin):
        post = _untimed(api, linkedin, "weekly:c-8")
        services.schedule_post(post, owner)
        at = post.platform_posts.get().scheduled_at
        body = api.get("/api/v1/review/chat/calendar").json()
        days = body["posting_days"]
        assert len(days) == posting_days.LISTED_DAYS
        for day in days:
            date = dt.date.fromisoformat(day["date"])
            assert posting_days.is_posting_day(date)
            assert dt.datetime.fromisoformat(day["slot"]) > timezone.now()
            assert day["slot_local"].endswith("at 12:15 p.m.")
        held = next(d for d in days if d["date"] == at.astimezone(POSTING_ZONE).date().isoformat())
        assert [p["id"] for p in held["in_slot"]] == [str(post.id)]
        assert all(s["late"] is False for s in body["next_open_slots"])
