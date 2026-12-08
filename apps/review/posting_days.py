"""Posting days, and the next open slot that Schedule puts a post into.

Eliot, 7 December 2026: a post is scheduled only when he schedules it. A post
he gave no time for goes into the next open slot at the moment he schedules it,
so the order in which he schedules posts sets the posting order.

* Posts go out Monday to Friday at 12:15 p.m. New York time.
* No post goes out on a United States federal holiday (Eliot, 25 November
  2026). The slot moves to the next open weekday.
* A day is open when the account has no approved, scheduled, or published post
  on it, and no post waiting for approval holds a time on it. A post holds a
  time only when someone set one: Eliot in the chat, or a drag on the calendar.
* The rule covers LinkedIn accounts (``SLOTTED_PLATFORMS``). A version on any
  other platform with no set time stays approved with no time: the TikTok and
  X versions of a video are posted from Chrome, not by the hub.
* The next open slot is on the next business day or later (Eliot, 8 December
  2026). Today never counts for the default. A time he picks can be any day,
  today included, at least ``MINIMUM_SCHEDULE_LEAD`` ahead.

This module is the only place that computes posting days. The content engine
on the Mac reads them from the hub's chat calendar (``posting_days`` and
``next_open_slots`` in ``GET /api/v1/review/chat/calendar``).
"""

from __future__ import annotations

import calendar
import datetime as dt
from dataclasses import dataclass
from functools import lru_cache
from zoneinfo import ZoneInfo

from django.db.models import Q
from django.utils import timezone

# Platforms whose versions approval puts in the next open slot when no time is set.
SLOTTED_PLATFORMS = frozenset({"linkedin_personal", "linkedin_company"})
POSTING_ZONE = ZoneInfo("America/New_York")
POSTING_TIME = dt.time(12, 15)
# Monday is 0 and Friday is 4, as in ``datetime.date.weekday``.
POSTING_WEEKDAYS = frozenset({0, 1, 2, 3, 4})
# A picked time must be at least this far ahead. A post scheduled a few minutes
# out can publish before anyone sees the result.
MINIMUM_SCHEDULE_LEAD = dt.timedelta(minutes=10)
# How far ahead Schedule looks for an open day.
SEARCH_DAYS = 120
# How many coming posting days the chat calendar lists.
LISTED_DAYS = 12

# Versions that post, or are committed to post, at their time.
COMMITTED_STATUSES = frozenset({"approved", "scheduled", "publishing", "published"})
# Versions waiting for approval. One of these holds a day only through a time someone set.
WAITING_STATUSES = frozenset({"draft", "pending_review", "pending_client", "changes_requested", "on_hold"})


# ---------------------------------------------------------------------------
# Federal holidays: the eleven in 5 U.S.C. 6103, on their dates and observed dates
# ---------------------------------------------------------------------------


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> dt.date:
    """The *n*th *weekday* (Monday is 0) of a month. ``n = -1`` is the last one."""
    if n > 0:
        first = dt.date(year, month, 1)
        return first + dt.timedelta(days=(weekday - first.weekday()) % 7 + (n - 1) * 7)
    last = dt.date(year, month, calendar.monthrange(year, month)[1])
    return last - dt.timedelta(days=(last.weekday() - weekday) % 7)


def _observed(day: dt.date) -> dt.date:
    """A fixed-date holiday on Saturday is observed on Friday, and on Sunday on Monday."""
    if day.weekday() == 5:
        return day - dt.timedelta(days=1)
    if day.weekday() == 6:
        return day + dt.timedelta(days=1)
    return day


@lru_cache(maxsize=64)
def federal_holidays(year: int) -> dict[dt.date, str]:
    named = {
        "New Year's Day": dt.date(year, 1, 1),
        "Birthday of Martin Luther King, Jr.": _nth_weekday(year, 1, 0, 3),
        "Washington's Birthday": _nth_weekday(year, 2, 0, 3),
        "Memorial Day": _nth_weekday(year, 5, 0, -1),
        "Juneteenth National Independence Day": dt.date(year, 6, 19),
        "Independence Day": dt.date(year, 7, 4),
        "Labor Day": _nth_weekday(year, 9, 0, 1),
        "Columbus Day": _nth_weekday(year, 10, 0, 2),
        "Veterans Day": dt.date(year, 11, 11),
        "Thanksgiving Day": _nth_weekday(year, 11, 3, 4),
        "Christmas Day": dt.date(year, 12, 25),
    }
    out: dict[dt.date, str] = {}
    for name, day in named.items():
        out[day] = name
        out[_observed(day)] = name
    return out


def holiday_name(day: dt.date) -> str | None:
    # New Year's Day on a Saturday is observed on 31 December of the year before.
    return federal_holidays(day.year).get(day) or federal_holidays(day.year + 1).get(day)


def is_posting_day(day: dt.date) -> bool:
    return day.weekday() in POSTING_WEEKDAYS and holiday_name(day) is None


def takes_open_slot(account) -> bool:
    """True when Schedule puts an untimed version on *account* in the next open slot."""
    return account.platform in SLOTTED_PLATFORMS


# ---------------------------------------------------------------------------
# Open days and the next open slot
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OpenSlot:
    """The time Schedule puts a post at when no time is set.

    ``late`` is always False. It stays so the chat calendar keeps the field an
    older content engine reads.
    """

    at: dt.datetime
    late: bool = False

    @property
    def day(self) -> dt.date:
        return self.at.astimezone(POSTING_ZONE).date()

    def token(self) -> str:
        """Changes when the slot changes."""
        return self.at.isoformat()


def _version_time(status, scheduled_at, published_at, planned_at, post_scheduled_at):
    if status == "published":
        return published_at or scheduled_at or post_scheduled_at
    if status in ("scheduled", "publishing"):
        return scheduled_at or post_scheduled_at
    if status == "approved":
        return scheduled_at or planned_at
    if status in WAITING_STATUSES:
        return planned_at
    return None  # rejected or failed: nothing goes out


def _holding_rows(account, *, since: dt.datetime, exclude_post=None):
    from apps.composer.models import PlatformPost

    rows = PlatformPost.objects.filter(social_account=account, status__in=COMMITTED_STATUSES | WAITING_STATUSES)
    if exclude_post is not None:
        rows = rows.exclude(post_id=exclude_post.id)
    return rows.filter(
        Q(scheduled_at__gte=since)
        | Q(published_at__gte=since)
        | Q(planned_at__gte=since)
        | Q(scheduled_at__isnull=True, post__scheduled_at__gte=since)
    )


def taken_days(account, *, since: dt.datetime, exclude_post=None) -> set[dt.date]:
    """New York days from *since* on that hold a post for *account*. *exclude_post* holds nothing."""
    rows = _holding_rows(account, since=since, exclude_post=exclude_post).values_list(
        "status", "scheduled_at", "published_at", "planned_at", "post__scheduled_at"
    )
    days = set()
    for row in rows:
        when = _version_time(*row)
        if when is not None and when >= since:
            days.add(when.astimezone(POSTING_ZONE).date())
    return days


def posts_on_day(account, day: dt.date, *, exclude_post=None) -> list:
    """The other posts that hold New York *day* for *account*, oldest first."""
    since = dt.datetime.combine(day, dt.time.min, tzinfo=POSTING_ZONE)
    until = since + dt.timedelta(days=1)
    rows = _holding_rows(account, since=since, exclude_post=exclude_post).select_related("post")
    found = {}
    for pp in rows.order_by("created_at"):
        when = _version_time(pp.status, pp.scheduled_at, pp.published_at, pp.planned_at, pp.post.scheduled_at)
        if when is not None and since <= when < until:
            found.setdefault(pp.post_id, pp.post)
    return list(found.values())


def next_open_slot(account, *, now: dt.datetime | None = None, exclude_post=None) -> OpenSlot | None:
    """The slot Schedule puts a post for *account* in, if scheduled at *now*. ``None`` when no day is open.

    The slot is on the next business day or later: today is never the default.
    *exclude_post* holds no day, so a scheduled post can move to its own day.
    The answer is only a forecast until Schedule runs: another post can take
    the day first. Schedule calls this while it holds ``lock_posting_days``.
    """
    now = now or timezone.now()
    today = now.astimezone(POSTING_ZONE).date()
    tomorrow = today + dt.timedelta(days=1)
    since = dt.datetime.combine(tomorrow, dt.time.min, tzinfo=POSTING_ZONE)
    taken = taken_days(account, since=since, exclude_post=exclude_post)
    for offset in range(SEARCH_DAYS):
        day = tomorrow + dt.timedelta(days=offset)
        if not is_posting_day(day) or day in taken:
            continue
        slot = dt.datetime.combine(day, POSTING_TIME, tzinfo=POSTING_ZONE)
        if slot - now >= MINIMUM_SCHEDULE_LEAD:
            return OpenSlot(slot)
    return None


def coming_days(*, now: dt.datetime | None = None, count: int = LISTED_DAYS) -> list[dt.datetime]:
    """The next *count* posting-day slots at 12:15 p.m. New York time that haven't passed."""
    now = now or timezone.now()
    out = []
    day = now.astimezone(POSTING_ZONE).date()
    while len(out) < count:
        slot = dt.datetime.combine(day, POSTING_TIME, tzinfo=POSTING_ZONE)
        if is_posting_day(day) and slot > now:
            out.append(slot)
        day += dt.timedelta(days=1)
    return out


def lock_posting_days(account_ids) -> None:
    """Serialize slot choice per account until the transaction ends.

    Two approvals at once would otherwise read the same open day and both take
    it. The second approval waits here, then reads the first one's schedule.
    """
    from .services import _advisory_lock

    for account_id in sorted({str(i) for i in account_ids}):
        _advisory_lock("posting-day", account_id)


# ---------------------------------------------------------------------------
# Words on screen
# ---------------------------------------------------------------------------


def _clock(local: dt.datetime) -> str:
    hour = local.hour % 12 or 12
    suffix = "a.m." if local.hour < 12 else "p.m."
    return f"{hour}:{local.minute:02d} {suffix}"


def when_label(value: dt.datetime, tz: str | None = None) -> str:
    """For example "Wednesday, 9 December at 12:15 p.m.", in the workspace time zone."""
    local = value.astimezone(ZoneInfo(tz) if tz else POSTING_ZONE)
    return f"{local:%A}, {local.day} {local:%B} at {_clock(local)}"


def sentence(text: str) -> str:
    """End *text* with one period. A label that ends in "p.m." already has it."""
    return text if text.endswith(".") else text + "."


def slot_label(slot: OpenSlot, tz: str | None = None) -> str:
    """The open slot in words, for example "Wednesday, 9 December at 12:15 p.m."."""
    return when_label(slot.at, tz)


def short_label(value: dt.datetime, tz: str | None = None) -> str:
    """For example "Wednesday at 12:15 p.m.", for a button."""
    local = value.astimezone(ZoneInfo(tz) if tz else POSTING_ZONE)
    return f"{local:%A} at {_clock(local)}"
