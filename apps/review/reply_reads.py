"""Reads of recent X posts for the reply writer (EXE-332).

The Mac asks for the recent original posts of a list of handles. The hub reads
them through the workspace's connected X account and its existing token
helper, which rotates the refresh token. This module only reads. It never
posts, likes, follows, or quotes.

Cost. X bills each post it returns at ``POST_READ_PRICE_USD`` (docs.x.com,
Pricing, "Post read"). The call asks for the quoted posts too, and X bills those
as post reads. It asks for no author expansion, which would bill user reads
at twice the price. ``DAILY_READ_CEILING`` post reads per New York day is the
hard limit, so the most the hub spends on these reads in one day is
``DAILY_READ_CEILING * POST_READ_PRICE_USD``, which is $0.60. Before each call the hub adds the
call's worst case to the day's stored count, and refuses the call when the
total would pass the ceiling. After the call it replaces the worst case with the
count X returned. Concurrent calls queue on the row lock, so they can't pass it.
"""

from __future__ import annotations

import datetime as dt
import logging

from django.db import IntegrityError, transaction
from django.utils import timezone

from providers.exceptions import APIError
from providers.x import SEARCH_MAX_RESULTS

from .models import XReadUsage
from .replies import new_york_day
from .services import ReviewError
from .tweets import x_account

logger = logging.getLogger(__name__)

# The most post reads the hub pays for in one New York day.
DAILY_READ_CEILING = 120
POST_READ_PRICE_USD = 0.005
# One call can return a full page of posts and a full page of quoted posts.
CALL_WORST_CASE = 2 * SEARCH_MAX_RESULTS
# With no since_id, a handle's search starts this far back.
FIRST_READ_HOURS = 12
MAX_HANDLES = 60
SEARCH_QUERY = "from:{handle} -is:reply -is:retweet"


def max_daily_cost_usd() -> float:
    return round(DAILY_READ_CEILING * POST_READ_PRICE_USD, 2)


def _usage_row(workspace, day):
    try:
        with transaction.atomic():
            XReadUsage.objects.get_or_create(workspace=workspace, day=day)
    except IntegrityError:
        pass
    return XReadUsage.objects.select_for_update().get(workspace=workspace, day=day)


def reserve(workspace, amount: int = CALL_WORST_CASE, now: dt.datetime | None = None) -> bool:
    """Add *amount* to today's count. False, with nothing added, when that would pass the ceiling."""
    day = new_york_day(now or timezone.now())
    with transaction.atomic():
        row = _usage_row(workspace, day)
        if row.units + amount > DAILY_READ_CEILING:
            return False
        row.units += amount
        row.calls += 1
        row.save(update_fields=["units", "calls", "updated_at"])
    return True


def settle(workspace, reserved: int, actual: int, now: dt.datetime | None = None) -> None:
    """Replace the reserved worst case with the reads X returned. Use ``actual == reserved`` to keep it."""
    day = new_york_day(now or timezone.now())
    with transaction.atomic():
        row = _usage_row(workspace, day)
        row.units = max(0, row.units - reserved + actual)
        row.save(update_fields=["units", "updated_at"])


def used_today(workspace, now: dt.datetime | None = None) -> int:
    row = XReadUsage.objects.filter(workspace=workspace, day=new_york_day(now or timezone.now())).first()
    return row.units if row else 0


def _text(post: dict) -> str:
    """The whole text: a long post's ``note_tweet`` text when X returns one."""
    note = post.get("note_tweet") if isinstance(post.get("note_tweet"), dict) else {}
    return str(note.get("text") or post.get("text") or "").strip()


def _metrics(post: dict) -> dict:
    m = post.get("public_metrics") if isinstance(post.get("public_metrics"), dict) else {}
    return {
        k: int(m.get(k) or 0) for k in ("like_count", "reply_count", "retweet_count", "quote_count", "impression_count")
    }


def _kinds(post: dict) -> dict:
    return {r.get("type"): str(r.get("id")) for r in post.get("referenced_tweets") or [] if isinstance(r, dict)}


def posts_from(handle: str, body: dict) -> list[dict]:
    """The posts to offer from one search answer. Drops replies, reposts, and posts that don't take replies from everyone."""
    quoted = {str(p.get("id")): p for p in (body.get("includes") or {}).get("tweets") or [] if isinstance(p, dict)}
    out = []
    for post in body.get("data") or []:
        kinds = _kinds(post)
        if "replied_to" in kinds or "retweeted" in kinds:
            continue
        if post.get("reply_settings", "everyone") != "everyone":
            continue
        quote = quoted.get(kinds.get("quoted", ""))
        out.append(
            {
                "post_id": str(post["id"]),
                "handle": handle,
                "url": f"https://x.com/{handle}/status/{post['id']}",
                "text": _text(post),
                "created_at": post.get("created_at") or "",
                "metrics": _metrics(post),
                "quoted_text": _text(quote) if quote else "",
                "reply_settings": post.get("reply_settings", "everyone"),
            }
        )
    return out


def _returned(body: dict) -> int:
    """The post reads X bills for this answer: its posts and its quoted posts."""
    return len(body.get("data") or []) + len((body.get("includes") or {}).get("tweets") or [])


def read_recent(workspace, handles: list[dict], budget: int | None = None, now: dt.datetime | None = None) -> dict:
    """Read the recent original posts of each handle, one search per handle.

    *handles* is ``[{"handle": "...", "since_id": "..."}]``. *budget* limits the post reads this request may
    spend, and the daily ceiling limits all requests. A handle the budget can't cover is listed in
    ``not_read`` and costs nothing.
    """
    from apps.publisher.engine import _provider_and_access_token

    handles = [h for h in handles if isinstance(h, dict)]
    if not handles:
        raise ReviewError("Send at least one handle.")
    if len(handles) > MAX_HANDLES:
        raise ReviewError(f"One call reads at most {MAX_HANDLES} handles.")
    account = x_account(workspace)
    if account is None:
        raise ReviewError("No X account is connected to this workspace, so the hub can't read posts.", status=409)
    now = now or timezone.now()
    provider, token = _provider_and_access_token(account)
    spent, posts, newest, not_read, failed = 0, [], {}, [], []
    for entry in handles:
        handle = str(entry.get("handle") or "").lstrip("@").strip()
        since_id = str(entry.get("since_id") or "").strip()
        if not handle.replace("_", "").isalnum() or len(handle) > 15:
            raise ReviewError(f"{handle!r} isn't a valid X handle.")
        if since_id and not since_id.isdigit():
            raise ReviewError(f"since_id for {handle} must be a number.")
        if budget is not None and spent + CALL_WORST_CASE > budget:
            not_read.append(handle)
            continue
        if not reserve(workspace, CALL_WORST_CASE, now):
            not_read.append(handle)
            continue
        spent += CALL_WORST_CASE
        start = None if since_id else (now - dt.timedelta(hours=FIRST_READ_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            body = provider.search_recent_posts(
                token, SEARCH_QUERY.format(handle=handle), since_id=since_id or None, start_time=start
            )
        except Exception as exc:  # noqa: BLE001 - every failure is reported per handle
            failed.append({"handle": handle, "reason": str(exc)[:200]})
            if isinstance(exc, APIError) and exc.status_code:
                # X answered with an error, and X bills nothing for an error.
                settle(workspace, CALL_WORST_CASE, 0, now)
                spent -= CALL_WORST_CASE
            # With no answer, a read might have been billed, so the reservation stays.
            logger.warning("X search for %s failed: %s", handle, exc)
            continue
        actual = min(_returned(body), CALL_WORST_CASE)
        settle(workspace, CALL_WORST_CASE, actual, now)
        spent += actual - CALL_WORST_CASE
        found = posts_from(handle, body)
        posts.extend(found)
        top = (body.get("meta") or {}).get("newest_id")
        if top:
            newest[handle] = str(top)
    used = used_today(workspace, now)
    return {
        "posts": posts,
        "newest_ids": newest,
        "not_read": not_read,
        "failed": failed,
        "reads_spent": spent,
        "reads_today": used,
        "reads_left_today": max(0, DAILY_READ_CEILING - used),
        "daily_ceiling": DAILY_READ_CEILING,
        "max_daily_cost_usd": max_daily_cost_usd(),
    }
