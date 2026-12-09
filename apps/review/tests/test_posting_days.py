# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""Schedule: posting days, the next open slot, the Schedule step, and the backfill.

Eliot, 7 December 2026: a post is scheduled only when he schedules it, in the
next open slot at that moment, unless he set a time. Eliot, 8 December 2026:
the next open slot is on the next business day or later, and he can pick any
other day and time instead. Runs against the real
PostgreSQL test database. The race test uses real threads with their own
connections, so the advisory lock is exercised, not simulated.
"""

from __future__ import annotations

import datetime as dt
import io
import threading
import time

import pytest
from django.core.management import call_command
from django.db import connection, transaction
from django.urls import reverse
from django.utils import timezone

from apps.api_keys.models import ApiKeyAuditLog
from apps.composer.models import PlatformPost, Post, PostVersion
from apps.review import backfills, posting_days, services
from apps.review.models import ReviewItem, WorkspaceChatRequest
from apps.review.posting_days import POSTING_ZONE, OpenSlot, holiday_name, next_open_slot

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


def ny(year, month, day, hour=0, minute=0, second=0):
    return dt.datetime(year, month, day, hour, minute, second, tzinfo=POSTING_ZONE)


def _untimed(api, linkedin, source_id, **kw):
    """A post in review with no time set: the way a finished post arrives from the writer."""
    post = _submit(api, linkedin, source_id=source_id, **kw)
    PlatformPost.objects.filter(post=post).update(planned_at=None)
    Post.objects.filter(id=post.id).update(proposed_publish_at=None)
    return Post.objects.get(id=post.id)


def _occupy(owner, account, status, at, *, field="scheduled_at"):
    """A post on *account* in *status* at *at*."""
    post = Post.objects.create(workspace=account.workspace, author=owner, caption=f"{status} post")
    pp = PlatformPost.objects.create(post=post, social_account=account, status=status)
    setattr(pp, field, at)
    pp.save()
    return pp


# ---------------------------------------------------------------------------
# Posting days
# ---------------------------------------------------------------------------


def test_observed_federal_holidays_match_the_official_tables():
    # The Office of Personnel Management tables, the same dates the engine's posting-days test checks.
    observed = [
        "2026-01-01", "2026-01-19", "2026-02-16", "2026-05-25", "2026-06-19", "2026-07-03",
        "2026-09-07", "2026-10-12", "2026-11-11", "2026-11-26", "2026-12-25",
        "2027-01-01", "2027-01-18", "2027-02-15", "2027-05-31", "2027-06-18", "2027-07-05",
        "2027-09-06", "2027-10-11", "2027-11-11", "2027-11-25", "2027-12-24",
    ]  # fmt: skip
    for day in observed:
        assert holiday_name(dt.date.fromisoformat(day)), day
    assert holiday_name(dt.date(2026, 7, 3)) == "Independence Day"
    # New Year's Day 2028 is a Saturday, so 31 December 2027 is the observed holiday.
    assert holiday_name(dt.date(2027, 12, 31)) == "New Year's Day"
    for day in ("2026-11-27", "2026-12-24", "2026-11-25", "2027-11-26"):
        assert holiday_name(dt.date.fromisoformat(day)) is None, day


@pytest.mark.django_db
class TestNextOpenSlot:
    def test_monday_is_a_posting_day(self, linkedin):
        # Sunday 13 December 2026, 3 p.m.: the next slot is Monday at 12:15.
        assert next_open_slot(linkedin, now=ny(2026, 12, 13, 15)) == OpenSlot(ny(2026, 12, 14, 12, 15))

    def test_a_weekend_goes_to_monday(self, linkedin):
        assert next_open_slot(linkedin, now=ny(2026, 12, 12, 9)).at == ny(2026, 12, 14, 12, 15)

    def test_a_holiday_is_skipped(self, owner, linkedin):
        # Thanksgiving, Thursday 26 November 2026: the post goes Friday.
        assert next_open_slot(linkedin, now=ny(2026, 11, 26, 9)).at == ny(2026, 11, 27, 12, 15)
        # Friday 24 December 2027 is the observed Christmas Day: Thursday 23 to Monday 27.
        _occupy(owner, linkedin, "scheduled", ny(2027, 12, 23, 12, 15))
        assert next_open_slot(linkedin, now=ny(2027, 12, 23, 8)).at == ny(2027, 12, 27, 12, 15)

    def test_occupied_days_are_skipped(self, owner, linkedin):
        _occupy(owner, linkedin, "scheduled", ny(2026, 12, 14, 12, 15))
        _occupy(owner, linkedin, "published", ny(2026, 12, 15, 12, 20), field="published_at")
        _occupy(owner, linkedin, "approved", ny(2026, 12, 16, 9, 0), field="planned_at")
        _occupy(owner, linkedin, "publishing", ny(2026, 12, 17, 12, 15))
        assert next_open_slot(linkedin, now=ny(2026, 12, 13, 15)).at == ny(2026, 12, 18, 12, 15)

    def test_a_time_set_on_a_post_in_review_holds_its_day(self, owner, linkedin):
        # A post in review at 9 a.m. Monday holds the whole day, not only 9 a.m.
        _occupy(owner, linkedin, "pending_review", ny(2026, 12, 14, 9), field="planned_at")
        _occupy(owner, linkedin, "draft", ny(2026, 12, 15, 12, 15), field="planned_at")
        _occupy(owner, linkedin, "changes_requested", ny(2026, 12, 16, 12, 15), field="planned_at")
        assert next_open_slot(linkedin, now=ny(2026, 12, 13, 15)).at == ny(2026, 12, 17, 12, 15)

    def test_rejected_failed_and_untimed_posts_hold_nothing(self, owner, linkedin, bluesky):
        _occupy(owner, linkedin, "rejected", ny(2026, 12, 14, 12, 15), field="planned_at")
        _occupy(owner, linkedin, "failed", ny(2026, 12, 14, 12, 15))
        _occupy(owner, linkedin, "pending_review", None, field="planned_at")
        _occupy(owner, bluesky, "scheduled", ny(2026, 12, 14, 12, 15))  # another account
        assert next_open_slot(linkedin, now=ny(2026, 12, 13, 15)).at == ny(2026, 12, 14, 12, 15)

    def test_today_is_never_the_default(self, linkedin):
        # Monday 14 December 2026 at 9 a.m.: today's 12:15 slot is open, and the default is still Tuesday.
        assert next_open_slot(linkedin, now=ny(2026, 12, 14, 9)) == OpenSlot(ny(2026, 12, 15, 12, 15))
        assert next_open_slot(linkedin, now=ny(2026, 12, 14, 0, 1)).at == ny(2026, 12, 15, 12, 15)
        assert next_open_slot(linkedin, now=ny(2026, 12, 14, 23, 59)).at == ny(2026, 12, 15, 12, 15)

    def test_friday_goes_to_monday(self, linkedin):
        assert next_open_slot(linkedin, now=ny(2026, 12, 18, 9)).at == ny(2026, 12, 21, 12, 15)
        assert next_open_slot(linkedin, now=ny(2026, 12, 18, 19)).at == ny(2026, 12, 21, 12, 15)

    def test_the_day_before_a_holiday_skips_it(self, linkedin):
        # Wednesday 25 November 2026: Thursday is Thanksgiving, so the default is Friday.
        assert next_open_slot(linkedin, now=ny(2026, 11, 25, 10)).at == ny(2026, 11, 27, 12, 15)

    def test_a_post_holds_no_day_against_itself(self, owner, linkedin):
        pp = _occupy(owner, linkedin, "scheduled", ny(2026, 12, 14, 12, 15))
        assert next_open_slot(linkedin, now=ny(2026, 12, 13, 15)).at == ny(2026, 12, 15, 12, 15)
        assert next_open_slot(linkedin, now=ny(2026, 12, 13, 15), exclude_post=pp.post).at == ny(2026, 12, 14, 12, 15)

    def test_summer_slots_are_12_15_daylight_time(self, linkedin):
        slot = next_open_slot(linkedin, now=ny(2027, 6, 7, 8)).at
        assert slot.astimezone(dt.UTC) == dt.datetime(2027, 6, 8, 16, 15, tzinfo=dt.UTC)

    def test_labels(self):
        assert posting_days.when_label(ny(2026, 12, 9, 12, 15)) == "Wednesday, 9 December at 12:15 p.m."
        assert posting_days.when_label(ny(2026, 12, 9, 9, 5)) == "Wednesday, 9 December at 9:05 a.m."
        assert posting_days.short_label(ny(2026, 12, 9, 12, 15)) == "Wednesday at 12:15 p.m."
        assert OpenSlot(ny(2026, 12, 9, 12, 15)).late is False

    def test_coming_days_skip_weekends_holidays_and_past_slots(self):
        days = posting_days.coming_days(now=ny(2026, 11, 23, 13), count=4)
        # Monday 23 November at 1 p.m.: Monday's slot has passed, and Thanksgiving is skipped.
        assert days == [
            ny(2026, 11, 24, 12, 15),
            ny(2026, 11, 25, 12, 15),
            ny(2026, 11, 27, 12, 15),
            ny(2026, 11, 30, 12, 15),
        ]


# ---------------------------------------------------------------------------
# Approval
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestApproval:
    def test_a_post_with_no_time_goes_into_the_next_open_slot(self, api, owner, workspace, linkedin):
        workspace.timezone = "America/New_York"
        workspace.save(update_fields=["timezone"])
        _occupy(owner, linkedin, "scheduled", ny(2026, 12, 14, 12, 15))
        post = _untimed(api, linkedin, "chat:pick-1")

        outcomes = services.approve_and_schedule(post, owner, now=ny(2026, 12, 13, 15))

        pp = post.platform_posts.get()
        assert pp.status == "scheduled" and pp.scheduled_at == ny(2026, 12, 15, 12, 15)
        assert pp.planned_at is None, "approval sets the schedule, not a held time"
        post.refresh_from_db()
        assert post.scheduled_at == ny(2026, 12, 15, 12, 15) and post.proposed_publish_at is None
        assert outcomes == ["Eliot on LinkedIn: scheduled for Tuesday, 15 December at 12:15 p.m."]

    def test_approval_order_sets_posting_order(self, api, owner, linkedin):
        posts = [_untimed(api, linkedin, f"chat:pick-{n}") for n in (3, 1, 2)]
        now = ny(2026, 12, 13, 15)
        for post in posts:
            services.approve_and_schedule(post, owner, now=now)
        days = [p.platform_posts.get().scheduled_at for p in posts]
        assert days == [ny(2026, 12, 14, 12, 15), ny(2026, 12, 15, 12, 15), ny(2026, 12, 16, 12, 15)]

    def test_a_named_time_is_used_even_on_a_busy_day(self, api, owner, linkedin):
        _occupy(owner, linkedin, "scheduled", ny(2026, 12, 17, 12, 15))
        post = _untimed(api, linkedin, "chat:named-1")
        PlatformPost.objects.filter(post=post).update(planned_at=ny(2026, 12, 17, 9))
        services.approve_and_schedule(post, owner, now=ny(2026, 12, 13, 15))
        assert post.platform_posts.get().scheduled_at == ny(2026, 12, 17, 9)

    def test_a_named_time_a_few_minutes_away_is_kept_and_one_that_has_passed_takes_the_next_open_slot(
        self, api, owner, workspace, linkedin
    ):
        workspace.timezone = "America/New_York"
        workspace.save(update_fields=["timezone"])
        post = _untimed(api, linkedin, "chat:named-2")
        PlatformPost.objects.filter(post=post).update(planned_at=ny(2026, 12, 14, 12, 15))
        services.approve_and_schedule(post, owner, now=ny(2026, 12, 14, 12, 10))
        assert post.platform_posts.get().scheduled_at == ny(2026, 12, 14, 12, 15)

        late = _untimed(api, linkedin, "chat:named-3")
        PlatformPost.objects.filter(post=late).update(planned_at=ny(2026, 12, 14, 12, 15))
        outcomes = services.approve_and_schedule(late, owner, now=ny(2026, 12, 14, 12, 16))
        pp = late.platform_posts.get()
        assert pp.status == "scheduled" and pp.scheduled_at == ny(2026, 12, 15, 12, 15)
        assert outcomes == ["Eliot on LinkedIn: scheduled for Tuesday, 15 December at 12:15 p.m."]

    def test_only_the_linkedin_version_takes_a_slot(self, api, owner, owner_client, workspace, linkedin, bluesky):
        # The TikTok and X versions of a video are posted from Chrome, so a version on a
        # platform outside the slot rule stays approved with no time until a time is picked.
        post = _submit(api, linkedin, bluesky, source_id="clip:mixed-1")
        PlatformPost.objects.filter(post=post).update(planned_at=None)
        page = owner_client.get(_url("item", workspace, post)).content.decode()
        assert "Bluesky: The default is none: it has no set time, so pick a day and time." in page
        assert "LinkedIn (Personal Profile): The default is the next open slot, " in page

        outcomes = services.approve_and_schedule(post, owner, now=ny(2026, 12, 13, 15))
        li = post.platform_posts.get(social_account=linkedin)
        bs = post.platform_posts.get(social_account=bluesky)
        assert li.status == "scheduled" and li.scheduled_at == ny(2026, 12, 14, 12, 15)
        assert bs.status == "approved" and bs.scheduled_at is None
        assert outcomes[1] == "Eliot on Bluesky: approved, with no time. Pick a day and time to schedule it."

    def test_an_afternoon_approval_goes_to_the_next_business_day(self, api, owner, linkedin):
        post = _untimed(api, linkedin, "chat:late-1")
        services.approve_and_schedule(post, owner, now=ny(2026, 12, 14, 15, 30))
        assert post.platform_posts.get().scheduled_at == ny(2026, 12, 15, 12, 15)

    def test_without_permission_to_schedule_nothing_is_scheduled(self, api, owner, linkedin):
        post = _untimed(api, linkedin, "chat:no-perm")
        outcomes = services.approve_and_schedule(post, owner, can_schedule=False, now=ny(2026, 12, 13, 15))
        pp = post.platform_posts.get()
        assert pp.status == "approved" and pp.scheduled_at is None and pp.planned_at is None
        assert "permission" in outcomes[0]

    def test_chat_approval_schedules_in_the_next_open_slot(self, owner_client, workspace, api, linkedin):
        post = _untimed(api, linkedin, "chat:pick-chat")
        r = owner_client.post(
            reverse("review:chat_send", kwargs={"workspace_id": workspace.id}),
            {"body": "Approve it", "page": "/"},
            HTTP_HX_REQUEST="true",
        )
        assert r.status_code == 200
        request = WorkspaceChatRequest.objects.get(workspace=workspace)
        expected = next_open_slot(linkedin)
        r = _post_json(api, f"/api/v1/review/chat/posts/{post.id}/approve", {"request_id": str(request.id)})
        assert r.status_code == 200, r.content
        pp = post.platform_posts.get()
        assert pp.status == "scheduled" and pp.scheduled_at == expected.at
        assert r.json()["outcomes"] == [
            posting_days.sentence(
                f"Eliot on LinkedIn: scheduled for {posting_days.when_label(expected.at, workspace.effective_timezone)}"
            )
        ]


@pytest.mark.django_db(transaction=True)
def test_two_approvals_at_once_take_different_days(api, owner, linkedin):
    first = _untimed(api, linkedin, "chat:race-1")
    second = _untimed(api, linkedin, "chat:race-2")
    now = ny(2026, 12, 13, 15)
    result = {}

    def approve_second():
        try:
            result["outcomes"] = services.approve_and_schedule(Post.objects.get(id=second.id), owner, now=now)
        finally:
            connection.close()

    with transaction.atomic():
        services.approve_and_schedule(Post.objects.get(id=first.id), owner, now=now)
        racer = threading.Thread(target=approve_second)
        racer.start()
        time.sleep(1.0)
        # The second approval waits on the posting-day lock while the first is uncommitted.
        assert racer.is_alive()
    racer.join(timeout=30)
    assert not racer.is_alive()
    assert first.platform_posts.get().scheduled_at == ny(2026, 12, 14, 12, 15)
    assert second.platform_posts.get().scheduled_at == ny(2026, 12, 15, 12, 15), result


# ---------------------------------------------------------------------------
# Words on screen and the calendar the chat reads
# ---------------------------------------------------------------------------


def _url(name, workspace, post=None):
    kwargs = {"workspace_id": workspace.id}
    if post is not None:
        kwargs["post_id"] = post.id
    return reverse(f"review:{name}", kwargs=kwargs)


@pytest.mark.django_db
class TestOnScreen:
    def test_the_item_page_names_the_next_open_slot_and_updates_when_it_is_taken(
        self, api, owner, owner_client, workspace, linkedin
    ):
        workspace.timezone = "America/New_York"
        workspace.save(update_fields=["timezone"])
        post = _untimed(api, linkedin, "chat:label-1")
        slot = next_open_slot(linkedin)
        label = posting_days.slot_label(slot, "America/New_York")
        page = owner_client.get(_url("item", workspace, post)).content.decode()
        assert posting_days.sentence(f"The default is the next open slot, {label}") in page
        assert f"Schedule for {posting_days.short_label(slot.at)}" in page
        token = services.state_token(post)

        # Another approval takes that day.
        other = _untimed(api, linkedin, "chat:label-2")
        services.approve_and_schedule(other, owner)
        assert other.platform_posts.get().scheduled_at.astimezone(POSTING_ZONE).date() == slot.day
        assert services.state_token(post) != token
        r = owner_client.get(_url("live", workspace, post), {"since": token, "v": "1"})
        assert r.status_code == 200
        new_label = posting_days.slot_label(next_open_slot(linkedin), "America/New_York")
        assert new_label != label and posting_days.sentence(f"next open slot, {new_label}") in r.content.decode()

    def test_the_item_page_states_a_named_time_as_set_not_scheduled(self, api, owner_client, workspace, linkedin):
        workspace.timezone = "America/New_York"
        workspace.save(update_fields=["timezone"])
        post = _untimed(api, linkedin, "chat:named-page")
        at = (
            (timezone.now() + dt.timedelta(days=5))
            .astimezone(POSTING_ZONE)
            .replace(hour=12, minute=15, second=0, microsecond=0)
        )
        PlatformPost.objects.filter(post=post).update(planned_at=at)
        page = owner_client.get(_url("item", workspace, post)).content.decode()
        assert f"The default is {posting_days.when_label(at)}, the time set for it." in page

    def test_the_board_shows_no_date_on_an_untimed_post(self, api, owner_client, workspace, linkedin):
        post = _untimed(api, linkedin, "chat:board-1")
        html = owner_client.get(_url("board", workspace)).content.decode()
        card = html[html.index(f'data-item="{post.id}"') :]
        card = card[: card.index("</a>")]
        assert "Not scheduled. Schedule takes the next open slot" in card
        assert "Proposed" not in html

    def test_the_calendar_gives_no_slot_to_an_untimed_post_and_lists_the_next_open_slot(
        self, api, owner, workspace, linkedin
    ):
        post = _untimed(api, linkedin, "chat:cal-1")
        body = api.get("/api/v1/review/chat/calendar").json()
        entry = next(p for p in body["posts"] if p["id"] == str(post.id))
        assert entry["slot"] is None and entry["column"] == "Ready for review"
        expected = next_open_slot(linkedin)
        listed = next(s for s in body["next_open_slots"] if s["account_id"] == str(linkedin.id))
        assert [s["platform"] for s in body["next_open_slots"]] == ["linkedin_personal"], "Bluesky takes no slot"
        assert dt.datetime.fromisoformat(listed["at"]) == expected.at
        assert listed["late"] is expected.late
        assert listed["label"] == posting_days.slot_label(expected, workspace.effective_timezone)


# ---------------------------------------------------------------------------
# Backfill: clear the automatic times on posts waiting for approval
# ---------------------------------------------------------------------------


def _producer_post(api, linkedin, source_id, *, placeholder_at=None, final_at, producer="weekly-posts"):
    """A post submitted the way the engine does: a chat placeholder first, when *source_id* is a chat one."""
    if source_id.startswith("chat:"):
        version = {"account_id": str(linkedin.id), "caption": ""}
        if placeholder_at is not None:
            version["planned_at"] = placeholder_at.isoformat()
        body = {"type": "image_post", "producer": producer, "source_id": source_id, "ready": False,
                "title": "Placeholder", "platform_versions": [version]}  # fmt: skip
        r = _post_json(api, "/api/v1/review/items", body)
        assert r.status_code == 201, r.content
    body = {"type": "image_post", "producer": producer, "source_id": source_id, "title": f"Post {source_id}",
            "platform_versions": [{"account_id": str(linkedin.id), "caption": f"Text of {source_id}",
                                   "planned_at": final_at.isoformat()}]}  # fmt: skip
    r = _post_json(api, "/api/v1/review/items", body)
    assert r.status_code in (200, 201), r.content
    return Post.objects.get(id=r.json()["item"]["id"])


@pytest.mark.django_db
class TestBackfill:
    def test_automatic_times_clear_and_named_times_stay(self, api, owner, workspace, linkedin, bluesky):
        when = ny(2027, 3, 2, 12, 15)
        request = WorkspaceChatRequest.objects.create(workspace=workspace, body="Write a Buffett post for Thursday")
        picked = _producer_post(api, linkedin, f"chat:{request.id}:1", final_at=when)
        named = _producer_post(api, linkedin, f"chat:{request.id}:2", placeholder_at=when, final_at=when)
        batch = _producer_post(api, linkedin, "weekly:2027-03-01:1", final_at=when)
        dragged = _producer_post(api, linkedin, "weekly:2027-03-01:2", final_at=when)
        PlatformPost.objects.filter(post=dragged).update(planned_at=when + dt.timedelta(days=1))
        moved = _producer_post(api, linkedin, "chat:moved:1", final_at=when)
        ApiKeyAuditLog.objects.create(
            action="review.chat.move", target_id=moved.id, method="POST", path="/x", status_code=200
        )
        clip = _producer_post(api, linkedin, "clip:show-1", final_at=when, producer="video-clips")
        other_platform = _producer_post(api, bluesky, "weekly:2027-03-01:4", final_at=when)
        scheduled = _producer_post(api, linkedin, "weekly:2027-03-01:3", final_at=when)
        services.approve_and_schedule(scheduled, owner, now=ny(2027, 3, 1, 9))
        composer = Post.objects.create(workspace=workspace, author=owner, caption="Composer draft")
        PlatformPost.objects.create(post=composer, social_account=linkedin, status="draft", planned_at=when)
        before = {p.id: p.platform_posts.get().planned_at for p in (named, dragged, moved, clip, composer)}

        rows, stale = backfills.clear_automatic_times(apply=False)
        actions = {r.platform_post.post_id: (r.action, r.reason) for r in rows}
        assert actions[picked.id][0] == "clear"
        assert actions[batch.id][0] == "clear"
        assert actions[named.id][0] == "unclassified"
        assert actions[dragged.id][0] == "keep" and "moved" in actions[dragged.id][1]
        assert actions[moved.id] == ("keep", "moved in the chat")
        assert actions[clip.id][0] == "unclassified"
        assert actions[other_platform.id][0] == "unclassified" and "bluesky" in actions[other_platform.id][1]
        assert actions[composer.id][0] == "unclassified"
        assert scheduled.id not in actions
        named_row = next(r for r in rows if r.platform_post.post_id == named.id)
        assert named_row.chat_message == "Write a Buffett post for Thursday"
        # A dry run changes nothing.
        assert PlatformPost.objects.get(post=picked).planned_at == when

        rows, _ = backfills.clear_automatic_times(apply=True, named=[f"chat:{request.id}:2"])
        for post in (picked, batch):
            pp = post.platform_posts.get()
            post.refresh_from_db()
            assert pp.planned_at is None and post.proposed_publish_at is None, post.id
            assert pp.status == "pending_review"
        for post_id, at in before.items():
            assert PlatformPost.objects.get(post_id=post_id).planned_at == at, post_id
        assert Post.objects.get(id=named.id).proposed_publish_at == when
        sched = scheduled.platform_posts.get()
        assert sched.status == "scheduled" and sched.scheduled_at == when

    def test_a_proposed_time_with_no_planned_time_behind_it_clears(self, api, owner, workspace, linkedin):
        post = _untimed(api, linkedin, "chat:stale-1")
        Post.objects.filter(id=post.id).update(proposed_publish_at=ny(2027, 3, 2, 12, 15))
        _, stale = backfills.clear_automatic_times(apply=False)
        assert stale == 1 and Post.objects.get(id=post.id).proposed_publish_at is not None
        _, stale = backfills.clear_automatic_times(apply=True)
        assert stale == 1 and Post.objects.get(id=post.id).proposed_publish_at is None

    def test_the_command_reports_and_applies(self, api, workspace, linkedin):
        post = _producer_post(api, linkedin, "weekly:2027-03-08:1", final_at=ny(2027, 3, 9, 12, 15))
        out = io.StringIO()
        call_command("clear_automatic_posting_times", stdout=out)
        text = out.getvalue()
        assert "Would clear: 1" in text and "weekly:2027-03-08:1" in text and "Nothing changed." in text
        assert post.platform_posts.get().planned_at is not None
        out = io.StringIO()
        call_command("clear_automatic_posting_times", "--apply", stdout=out)
        assert "Cleared: 1" in out.getvalue()
        assert post.platform_posts.get().planned_at is None
        assert ReviewItem.objects.get(post=post).source_id == "weekly:2027-03-08:1"
        # The backfill writes no version: the content didn't change.
        assert PostVersion.objects.filter(post=post).count() == 1
