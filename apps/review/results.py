"""Results for posted YouTube items: views, watch time, and retention (EXE-289).

``read_youtube_results`` runs every six hours on the existing background worker
and stores one JSON record on each posted YouTube version from the last 90 days.
The review pages and ``GET /api/v1/review/results`` show the stored record with
the time it was read. Nothing here calls YouTube when a page loads.

Calls and the pages that document them:

* YouTube Analytics ``reports.query`` returns views, average view duration (in
  seconds), and average view percentage for one video:
  https://developers.google.com/youtube/analytics/reference/reports/query
  Metric names: https://developers.google.com/youtube/analytics/metrics
* The same call with the ``elapsedVideoTimeRatio`` dimension and the
  ``audienceWatchRatio`` metric returns the retention curve (one row per
  point in the video):
  https://developers.google.com/youtube/analytics/channel_reports#video-reports
* YouTube Data API ``videos.list?part=statistics`` returns views, likes, and
  comments when the account lacks the analytics scope:
  https://developers.google.com/youtube/v3/docs/videos/list
* The Analytics API has no thumbnail click-through rate metric, so this module
  stores none.
"""

from __future__ import annotations

import datetime as dt
import logging

from django.utils import timezone

logger = logging.getLogger(__name__)

RESULTS_WINDOW_DAYS = 90
RETENTION_POINTS = 100


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _analytics_results(provider, token: str, video_id: str, published_at) -> dict:
    """Read the Analytics numbers for one video. Raises when the scope is missing."""
    from providers.youtube import ANALYTICS_BASE

    start = (published_at or timezone.now() - dt.timedelta(days=RESULTS_WINDOW_DAYS)).date().isoformat()
    base = {
        "ids": "channel==MINE",
        "startDate": start,
        "endDate": timezone.now().date().isoformat(),
        "filters": f"video=={video_id}",
    }
    body = provider._request(
        "GET",
        f"{ANALYTICS_BASE}/reports",
        access_token=token,
        params={**base, "metrics": "views,averageViewDuration,averageViewPercentage"},
    ).json()
    names = [c.get("name") for c in body.get("columnHeaders") or []]
    row = (body.get("rows") or [[]])[0]
    values = dict(zip(names, row, strict=False))
    record = {
        "views": int(values["views"]) if values.get("views") is not None else None,
        "average_view_duration_seconds": _num(values.get("averageViewDuration")),
        "average_view_percentage": _num(values.get("averageViewPercentage")),
    }
    curve = provider._request(
        "GET",
        f"{ANALYTICS_BASE}/reports",
        access_token=token,
        params={**base, "metrics": "audienceWatchRatio", "dimensions": "elapsedVideoTimeRatio"},
    ).json()
    points = [[_num(r[0]), _num(r[1])] for r in curve.get("rows") or [] if len(r) >= 2 and _num(r[0]) is not None]
    record["retention"] = points[:RETENTION_POINTS]
    return record


def read_one(pp, provider, token: str) -> dict:
    """One results record for a posted YouTube version."""
    now = timezone.now()
    try:
        record = _analytics_results(provider, token, pp.platform_post_id, pp.published_at)
        record["source"] = "analytics"
    except Exception as exc:  # the Analytics scope is missing, or the API is not answering
        logger.info("YouTube Analytics unavailable for %s (%s); reading statistics", pp.platform_post_id, exc)
        stats = provider.get_post_metrics_batch(token, [pp.platform_post_id]).get(pp.platform_post_id)
        if stats is None:
            return {"source": "none", "read_at": now.isoformat(), "reconnect_for_watch_numbers": True}
        record = {
            "source": "statistics",
            "views": stats.video_views,
            "likes": stats.likes,
            "comments": stats.comments,
            "reconnect_for_watch_numbers": True,
        }
    record["read_at"] = now.isoformat()
    return record


def read_youtube_results() -> int:
    """Read and store results for each posted YouTube item from the last 90 days."""
    from apps.analytics.tasks import _analytics_provider_and_token
    from apps.composer.models import PlatformPost

    since = timezone.now() - dt.timedelta(days=RESULTS_WINDOW_DAYS)
    posts = (
        PlatformPost.objects.filter(social_account__platform="youtube", status="published", published_at__gte=since)
        .exclude(platform_post_id="")
        .select_related("social_account")
    )
    clients: dict = {}
    stored = 0
    for pp in posts:
        try:
            if pp.social_account_id not in clients:
                clients[pp.social_account_id] = _analytics_provider_and_token(pp.social_account)
            provider, token = clients[pp.social_account_id]
            pp.results = read_one(pp, provider, token)
            pp.save(update_fields=["results", "updated_at"])
            stored += 1
        except Exception:
            logger.exception("Could not read YouTube results for %s", pp.platform_post_id)
    return stored


def _duration(seconds) -> str:
    seconds = int(round(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


def line(results) -> str:
    """The results as one plain line, such as "1,204 views, average 4:12 (63%)", or "" when none are stored."""
    if not isinstance(results, dict) or results.get("views") is None:
        return ""
    parts = [f"{int(results['views']):,} views"]
    if results.get("average_view_duration_seconds") is not None:
        text = f"average view {_duration(results['average_view_duration_seconds'])}"
        if results.get("average_view_percentage") is not None:
            text += f" ({results['average_view_percentage']:.0f}% of the video)"
        parts.append(text)
    if results.get("likes") is not None:
        parts.append(f"{int(results['likes']):,} likes")
    if results.get("comments") is not None:
        parts.append(f"{int(results['comments']):,} comments")
    return ", ".join(parts)


def read_label(results) -> str:
    """The "as of" time, as an ISO string the page formats."""
    return (results or {}).get("read_at") or ""


def listing(workspace, allowed_account_ids=None) -> list[dict]:
    """Posted YouTube items from the last 90 days with their stored results, newest first."""
    from apps.composer.models import PlatformPost

    from .api import _public_url

    since = timezone.now() - dt.timedelta(days=RESULTS_WINDOW_DAYS)
    rows = PlatformPost.objects.filter(
        post__workspace=workspace, social_account__platform="youtube", status="published", published_at__gte=since
    ).select_related("post", "social_account")
    if allowed_account_ids is not None:
        rows = rows.filter(social_account_id__in=allowed_account_ids)
    return [
        {
            "post_id": str(pp.post_id),
            "title": pp.platform_specific_title or pp.post.title or "Untitled",
            "platform": pp.social_account.platform,
            "public_url": _public_url(pp.social_account.platform, pp.platform_post_id),
            "published_at": pp.published_at.isoformat() if pp.published_at else None,
            "results": pp.results,
        }
        for pp in rows.order_by("-published_at")
    ]
