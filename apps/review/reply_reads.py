"""Reads of recent X posts for the reply writer (EXE-332).

The Mac asks for the recent original posts of its account list, in groups. The hub reads them through the
workspace's connected X account and its existing token helper, which rotates the refresh token. This module only
reads. It never posts, likes, follows, or quotes.

How a read works.

* One search covers many accounts: ``(from:a OR from:b ...) -is:reply -is:retweet``, packed up to
  ``QUERY_LIMIT`` characters (docs.x.com: 512 for self-serve access). A group that doesn't fit takes a second query.
  Each group is its own query, so busy accounts in one tier can't fill the results of another.
* ``sort_order=relevancy`` puts posts with engagement first. ``start_time`` limits the window, so a post read in an
  earlier slot isn't returned and billed again.
* A post's ``author_id`` comes back at no charge. ``XUserId`` maps it to a handle. The map is filled once, by one
  ``users/by`` lookup of the handles that have no row. X bills a user read at $0.010, so the hub counts it as
  ``USER_READ_UNITS`` post reads.
* A quoted post is fetched by id, only for a post the hub keeps, and never more than ``QUOTE_ALLOWANCE`` a request.

Cost. X bills each post it returns at ``POST_READ_PRICE_USD`` (docs.x.com, Pricing, "Post read"). The hub counts
every read in ``XReadUsage``. ``DAILY_READ_CEILING`` per New York day is the hard limit, so the most the hub spends
on these reads in one day is ``DAILY_READ_CEILING * POST_READ_PRICE_USD``, which is $0.60. Before each call the hub
adds the call's worst case to the day's stored count, and refuses the call when the total would pass the ceiling.
After the call it replaces the worst case with the count X returned. Concurrent calls queue on the row lock, so they
can't pass it. The one-time user lookup of 49 handles counts 98 of the 120 that day.
"""

from __future__ import annotations

import datetime as dt
import logging

from django.db import IntegrityError, transaction
from django.utils import timezone

from providers.exceptions import APIError
from providers.x import USERS_BY_MAX

from .models import XReadUsage, XUserId
from .replies import new_york_day
from .services import ReviewError
from .tweets import x_account

logger = logging.getLogger(__name__)

# The most post reads the hub pays for in one New York day.
DAILY_READ_CEILING = 120
POST_READ_PRICE_USD = 0.005
USER_READ_USD = 0.010
USER_READ_UNITS = 2  # a user read costs twice a post read
QUERY_LIMIT = 500  # docs.x.com allows 512 characters in a self-serve search query; 12 are held back
QUOTE_ALLOWANCE = 10  # the most quoted posts one request fetches
WINDOW_HOURS = 18  # the oldest post a read returns when the Mac sends no start_time
MAX_HANDLES = 100
SEARCH_SUFFIX = " -is:reply -is:retweet"


def pack_queries(handles: list[str], limit: int = QUERY_LIMIT) -> list[tuple[list[str], str]]:
    """Split *handles* into the fewest queries of at most *limit* characters, keeping their order."""
    packs: list[list[str]] = []
    for handle in handles:
        for pack in packs:
            if len(_query(pack + [handle])) <= limit:
                pack.append(handle)
                break
        else:
            packs.append([handle])
    return [(pack, _query(pack)) for pack in packs]


def _query(handles: list[str]) -> str:
    return "(" + " OR ".join(f"from:{h}" for h in handles) + ")" + SEARCH_SUFFIX


def max_daily_cost_usd() -> float:
    return round(DAILY_READ_CEILING * POST_READ_PRICE_USD, 2)


def _usage_row(workspace, day):
    try:
        with transaction.atomic():
            XReadUsage.objects.get_or_create(workspace=workspace, day=day)
    except IntegrityError:
        pass
    return XReadUsage.objects.select_for_update().get(workspace=workspace, day=day)


def reserve(workspace, amount: int, now: dt.datetime | None = None) -> bool:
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
    """The whole text: a long post's note text when X returns one (``note_tweet``, or ``note_post`` in the docs)."""
    for key in ("note_tweet", "note_post"):
        note = post.get(key)
        if isinstance(note, dict) and note.get("text"):
            return str(note["text"]).strip()
    return str(post.get("text") or "").strip()


def _metrics(post: dict) -> dict:
    m = post.get("public_metrics") if isinstance(post.get("public_metrics"), dict) else {}
    return {
        k: int(m.get(k) or 0) for k in ("like_count", "reply_count", "retweet_count", "quote_count", "impression_count")
    }


def _kinds(post: dict) -> dict:
    refs = post.get("referenced_tweets") or post.get("referenced_posts") or []
    return {r.get("type"): str(r.get("id")) for r in refs if isinstance(r, dict)}


def _handle_of(handle: str) -> str:
    handle = str(handle or "").lstrip("@").strip()
    if not handle.replace("_", "").isalnum() or len(handle) > 15:
        raise ReviewError(f"{handle!r} isn't a valid X handle.")
    return handle


def ensure_user_ids(workspace, provider, token, handles: list[str], now) -> dict:
    """Map each handle to its X id, looking up only the handles with no stored row.

    Returns ``{"ids": {lower handle: id}, "unknown": [...], "units": n}``. A handle X doesn't know, or one the daily
    ceiling has no room to look up, is ``unknown``. It isn't searched.
    """
    have = dict(
        XUserId.objects.filter(workspace=workspace, handle__in=[h.lower() for h in handles]).values_list(
            "handle", "user_id"
        )
    )
    missing = [h for h in handles if h.lower() not in have]
    units = 0
    unknown: list[str] = []
    for start in range(0, len(missing), USERS_BY_MAX):
        chunk = missing[start : start + USERS_BY_MAX]
        cost = USER_READ_UNITS * len(chunk)
        if not reserve(workspace, cost, now):
            unknown.extend(chunk)
            continue
        try:
            body = provider.lookup_users(token, chunk)
        except Exception as exc:  # noqa: BLE001
            unknown.extend(chunk)
            if isinstance(exc, APIError) and exc.status_code:
                settle(workspace, cost, 0, now)
            else:
                units += cost
            logger.warning("X user lookup failed: %s", exc)
            continue
        found = [u for u in body.get("data") or [] if isinstance(u, dict) and u.get("id") and u.get("username")]
        settle(workspace, cost, USER_READ_UNITS * len(found), now)
        units += USER_READ_UNITS * len(found)
        for user in found:
            XUserId.objects.update_or_create(
                workspace=workspace,
                handle=str(user["username"]).lower(),
                defaults={"user_id": str(user["id"]), "username": str(user["username"])},
            )
            have[str(user["username"]).lower()] = str(user["id"])
        unknown.extend(h for h in chunk if h.lower() not in have)
    return {"ids": have, "unknown": unknown, "units": units}


def read_recent(
    workspace,
    groups: list[dict],
    budget: int | None = None,
    start_time: str | None = None,
    seen_ids: list[str] | None = None,
    now: dt.datetime | None = None,
) -> dict:
    """Read the recent original posts of every account in *groups*.

    *groups* is ``[{"name": "tier1", "handles": ["a", "b"]}]``, in the order to read them. *budget* limits the
    post reads this request may spend (the daily ceiling limits all requests). *start_time* is an ISO time no older
    than 7 days, and defaults to ``WINDOW_HOURS`` ago. *seen_ids* are posts an earlier slot already returned.
    A handle the budget or the ceiling can't cover is listed in ``not_read`` and costs nothing.
    """
    from apps.publisher.engine import _provider_and_access_token

    groups = [g for g in groups if isinstance(g, dict) and g.get("handles")]
    if not groups:
        raise ReviewError("Send at least one group of handles.")
    seen_groups: list[tuple[str, list[str]]] = []
    taken: set[str] = set()
    for g in groups:
        names = []
        for raw in g["handles"]:
            handle = _handle_of(raw)
            if handle.lower() not in taken:
                taken.add(handle.lower())
                names.append(handle)
        seen_groups.append((str(g.get("name") or ""), names))
    if len(taken) > MAX_HANDLES:
        raise ReviewError(f"One call reads at most {MAX_HANDLES} handles.")
    seen = {str(i) for i in seen_ids or []}
    account = x_account(workspace)
    if account is None:
        raise ReviewError("No X account is connected to this workspace, so the hub can't read posts.", status=409)
    now = now or timezone.now()
    floor = now - dt.timedelta(hours=WINDOW_HOURS)
    window = start_time or floor.strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        start = dt.datetime.fromisoformat(window.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ReviewError("start_time must be an ISO time.") from exc
    if start < now - dt.timedelta(days=7) + dt.timedelta(minutes=5):
        window = (now - dt.timedelta(days=7) + dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    provider, token = _provider_and_access_token(account)

    lookup = ensure_user_ids(workspace, provider, token, [h for _, hs in seen_groups for h in hs], now)
    by_id = {v: k for k, v in lookup["ids"].items()}
    not_read: list[str] = list(lookup["unknown"])
    failed: list[dict] = []
    queries: list[tuple[str, list[str], str]] = []
    for name, handles in seen_groups:
        known = [h for h in handles if h.lower() in lookup["ids"]]
        queries.extend((name, pack, q) for pack, q in pack_queries(known))
    search_room = None if budget is None else max(0, budget - QUOTE_ALLOWANCE)
    per_query = 10 if not queries or search_room is None else max(10, min(100, search_room // len(queries)))
    spent = 0
    kept: dict[str, dict] = {}
    for name, pack, query in queries:
        if (search_room is not None and spent + per_query > search_room) or not reserve(workspace, per_query, now):
            not_read.extend(pack)
            continue
        spent += per_query
        try:
            body = provider.search_recent_posts(token, query, start_time=window, max_results=per_query)
        except Exception as exc:  # noqa: BLE001 - every failure is reported per query
            failed.append({"group": name, "handles": pack, "reason": str(exc)[:200]})
            if isinstance(exc, APIError) and exc.status_code:
                settle(workspace, per_query, 0, now)  # X bills nothing for an error
                spent -= per_query
            # With no answer, a read might have been billed, so the reservation stays.
            logger.warning("X search for %s failed: %s", name, exc)
            continue
        actual = min(len(body.get("data") or []), per_query)
        settle(workspace, per_query, actual, now)
        spent += actual - per_query
        for post in body.get("data") or []:
            handle = by_id.get(str(post.get("author_id")))
            post_id = str(post.get("id") or "")
            kinds = _kinds(post)
            if not handle or not post_id or post_id in seen or post_id in kept:
                continue
            if "replied_to" in kinds or "retweeted" in kinds or post.get("reply_settings", "everyone") != "everyone":
                continue
            display = (
                XUserId.objects.filter(workspace=workspace, handle=handle).values_list("username", flat=True).first()
                or handle
            )
            kept[post_id] = {
                "post_id": post_id,
                "handle": display,
                "url": f"https://x.com/{display}/status/{post_id}",
                "text": _text(post),
                "created_at": post.get("created_at") or "",
                "metrics": _metrics(post),
                "quoted_text": "",
                "quoted_id": kinds.get("quoted", ""),
                "reply_settings": post.get("reply_settings", "everyone"),
            }
    # Quoted posts: fetched by id, for kept posts only, the most liked first, within what is left.
    want = sorted((p for p in kept.values() if p["quoted_id"]), key=lambda p: -p["metrics"]["like_count"])
    room = QUOTE_ALLOWANCE if budget is None else max(0, min(QUOTE_ALLOWANCE, budget - spent))
    ids = list(dict.fromkeys(p["quoted_id"] for p in want))[:room]
    if ids and reserve(workspace, len(ids), now):
        spent += len(ids)
        try:
            body = provider.lookup_posts(token, ids)
        except Exception as exc:  # noqa: BLE001
            failed.append({"group": "quoted posts", "handles": [], "reason": str(exc)[:200]})
            if isinstance(exc, APIError) and exc.status_code:
                settle(workspace, len(ids), 0, now)
                spent -= len(ids)
        else:
            returned = [p for p in body.get("data") or [] if isinstance(p, dict)]
            settle(workspace, len(ids), min(len(returned), len(ids)), now)
            spent += min(len(returned), len(ids)) - len(ids)
            texts = {str(p.get("id")): _text(p) for p in returned}
            for p in kept.values():
                p["quoted_text"] = texts.get(p["quoted_id"], "")
    for p in kept.values():
        p.pop("quoted_id", None)
    used = used_today(workspace, now)
    return {
        "posts": list(kept.values()),
        "not_read": list(dict.fromkeys(not_read)),
        "failed": failed,
        "start_time": window,
        "queries": [{"group": n, "handles": h, "query": q} for n, h, q in queries],
        "reads_spent": spent,
        "user_lookup_reads": lookup["units"],
        "reads_today": used,
        "reads_left_today": max(0, DAILY_READ_CEILING - used),
        "daily_ceiling": DAILY_READ_CEILING,
        "max_daily_cost_usd": max_daily_cost_usd(),
    }
