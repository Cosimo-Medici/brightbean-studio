"""The LinkedIn posts pages (the board, and the item page with its chat and Schedule button), the Tweets page, the Show board, and the Control center."""

from __future__ import annotations

import datetime as dt
from urllib.parse import urlsplit

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_GET, require_POST

from apps.composer.models import Post
from apps.members.decorators import membership_permissions, require_permission
from apps.members.models import WorkspaceMembership
from apps.workspaces.models import Workspace

from . import chat, control, edits, essays, ideas, posting_days, replies, results, services, show, tweets
from .models import IdeaOutput, Reply, ReviewItem, RevisionRequest, ShowCard, Tweet, content_type_label
from .services import ReviewError

BOARD_LIMIT = 300


def _workspace(request, workspace_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    if not WorkspaceMembership.objects.filter(user=request.user, workspace=workspace).exists():
        raise PermissionDenied("You are not a member of this workspace.")
    return workspace


def _post(workspace, post_id):
    return get_object_or_404(
        Post.objects.select_related("workspace").prefetch_related("platform_posts__social_account"),
        id=post_id,
        workspace=workspace,
    )


def _item_url(workspace, post):
    return reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": post.id})


# ---------------------------------------------------------------------------
# The Schedule panel: a default in one click, or a day and time in New York
# ---------------------------------------------------------------------------


def _picked_time(data) -> dt.datetime:
    """The day and time from the Schedule panel's date and time inputs, in New York time."""
    try:
        day = dt.date.fromisoformat(str(data.get("date", "")).strip())
        clock = dt.time.fromisoformat(str(data.get("time", "")).strip())
    except ValueError as exc:
        raise ReviewError("Pick a day and a time.") from exc
    return dt.datetime.combine(day, clock.replace(second=0, microsecond=0), tzinfo=posting_days.POSTING_ZONE)


def _picker_values(at: dt.datetime | None) -> dict:
    """Values for the panel's date and time inputs: *at*, or one hour from now on the quarter hour."""
    if at is None:
        at = timezone.now() + dt.timedelta(hours=1)
        at = at.replace(minute=(at.minute // 15) * 15, second=0, microsecond=0)
    local = at.astimezone(posting_days.POSTING_ZONE)
    today = timezone.now().astimezone(posting_days.POSTING_ZONE).date()
    return {"pick_date": local.date().isoformat(), "pick_time": local.strftime("%H:%M"), "min_date": today.isoformat()}


def _schedule_panel(request, post, pps, working) -> dict:
    """The Schedule button's panel on the item page: the default in words, and the day and time inputs."""
    waiting = [pp for pp in pps if pp.status in services.SCHEDULABLE_STATES and pp.status != "scheduled"]
    scheduled = [pp for pp in pps if pp.status == "scheduled"]
    if working:
        waiting += [pp for pp in pps if pp.status == "changes_requested"]
    targets = waiting or scheduled
    if not targets:
        return {}
    now = timezone.now()
    chosen = [services.default_time(post, pp, now=now) for pp in targets]
    first = next((c for c in chosen if c.at is not None), None)
    panel = {
        "notes": services.next_slot_notes(post, targets, now=now),
        "default_button": f"Schedule for {posting_days.short_label(first.at)}" if first else "",
        "open": False,
        "taken": "",
        **_picker_values(first.at if first else None),
    }
    picked = request.GET.get("pick", "")
    if picked:
        try:
            at = dt.datetime.fromisoformat(picked)
        except ValueError:
            at = None
        if at is not None and at.tzinfo is None:
            at = at.replace(tzinfo=posting_days.POSTING_ZONE)
        if at is not None:
            panel.update(_picker_values(at), open=True)
            others = services.taken_by_others(post, targets, at)
            if others:
                panel["taken"] = str(services.DayTakenError(at, others))
    return panel


def _scheduled_lines(post, pps) -> list[str]:
    """ "Scheduled for Wednesday, 9 December at 12:15 p.m." for each scheduled version."""
    lines = []
    for pp in pps:
        if pp.status == "scheduled" and pp.scheduled_at:
            line = f"Scheduled for {posting_days.when_label(pp.scheduled_at)}"
            if len(pps) > 1:
                line = f"{pp.social_account.get_platform_display()}: {line}"
            lines.append(posting_days.sentence(line))
    return lines


# ---------------------------------------------------------------------------
# Board
# ---------------------------------------------------------------------------


def _results_lines(pps) -> list[dict]:
    """The stored results of the posted YouTube versions: a plain line and an "as of" time each."""
    lines = []
    for pp in pps:
        text = results.line(pp.results) if pp.status == "published" else ""
        if text:
            lines.append(
                {
                    "text": text,
                    "read_at": parse_datetime(results.read_label(pp.results)),
                    "reconnect": bool(pp.results.get("reconnect_for_watch_numbers")),
                }
            )
    return lines


@login_required
@require_permission("create_posts")
@require_GET
def board(request, workspace_id):
    workspace = _workspace(request, workspace_id)
    posts = services.annotate_board(
        Post.objects.filter(workspace=workspace)
        .select_related("review_item")
        .prefetch_related("platform_posts__social_account", "media_attachments__media_asset")
    ).order_by("-updated_at")[:BOARD_LIMIT]

    columns = {key: [] for key, _ in services.BOARD_COLUMNS}
    for post in posts:
        pps = list(post.platform_posts.all())
        column = services.board_column([pp.status for pp in pps], post.open_revision_count)
        if not services.on_review_board(post, pps, column):
            continue
        columns[column].append(
            {
                "post": post,
                "type_label": content_type_label(services.infer_content_type(post)),
                "platforms": sorted({pp.social_account.get_platform_display() for pp in pps}),
                "slot": services.slot_for(post),
                "open_revisions": post.open_revision_count,
                "title": post.title or post.caption_snippet or "Untitled",
                "results": _results_lines(pps),
            }
        )
    context = {
        "workspace": workspace,
        "columns": [(key, label, columns[key]) for key, label in services.BOARD_COLUMNS],
    }
    return render(request, "review/board.html", context)


# ---------------------------------------------------------------------------
# Item page: the preview, one chat with the agent, and one Approve button
# ---------------------------------------------------------------------------


def _item_context(request, workspace, post):
    item = ReviewItem.objects.filter(post=post).select_related("thumbnail", "producer_user").first()
    pps = list(post.platform_posts.select_related("social_account").order_by("created_at"))
    media = list(post.media_attachments.select_related("media_asset").order_by("position"))
    open_statuses = set(services.open_revisions(post).values_list("status", flat=True))
    working = ""
    if open_statuses:
        working = "claimed" if RevisionRequest.Status.CLAIMED in open_statuses else "queued"

    thread = list(services.thread(post))
    for comment in thread:
        comment.is_producer = services.is_producer_user(comment.author)

    can_review = membership_permissions(request).get("approve_posts", False)
    # The owner edits the text in place while no agent is changing it and some version is still to go out.
    refusal = edits.edit_refusal(post, pps, working=bool(working))
    can_edit = bool(can_review and not refusal)
    # Versions the Schedule button covers. While the agent works they wait in rework and the button is off.
    approve_targets = [
        pp
        for pp in pps
        if (pp.status in services.SCHEDULABLE_STATES and pp.status != "scheduled")
        or (working and pp.status == "changes_requested")
    ]
    scheduled_lines = _scheduled_lines(post, pps)
    return {
        "workspace": workspace,
        "post": post,
        "item": item,
        "content_type": services.infer_content_type(post),
        "platform_posts": pps,
        "result_lines": _results_lines(pps),
        "documents": [pm for pm in media if pm.media_asset.media_type == "document"],
        "images": [pm for pm in media if pm.media_asset.media_type in ("image", "gif")],
        "videos": [pm for pm in media if pm.media_asset.media_type == "video"],
        "column": services.board_column([pp.status for pp in pps], len(open_statuses)),
        "working": working,
        "thread": thread,
        "approve_targets": approve_targets,
        "scheduled_lines": scheduled_lines,
        # What Schedule does with each version: its set time, or the next open slot as it stands now.
        "panel": _schedule_panel(request, post, pps, working) if can_review else {},
        "can_review": can_review,
        # The agent can change an item it made until it publishes. A change to a scheduled item returns it to review.
        "can_chat": bool(
            can_review
            and item
            and any(pp.status in services.FEEDBACK_STATES | services.UNSCHEDULABLE_STATES for pp in pps)
        ),
        "state_token": services.state_token(post),
        "version_number": services.latest_version_number(post),
        "post_text": edits.post_text(post, pps),
        "can_edit": can_edit,
        "check": edits.post_state(post, pps=pps) if can_edit else None,
        # The other formats of the idea this post was written from, and "Produce" once the post is written.
        "related": ideas.related_view(ideas.idea_of_post(post), ideas.LINKEDIN, written=not ideas.in_production(post)),
        "here": request.get_full_path(),
        **_introduces(essays.essay_of_post(post), "post"),
    }


def _introduces(essay, which: str) -> dict:
    """The essay a post or a tweet introduces, and its Schedule state while it waits for the essay's address.

    Publishing the essay approves neither piece (EXE-282 phase 7). Before the address, Schedule records the
    owner's press and the piece holds no slot. ``hold_panel`` is the Schedule panel in that state.
    """
    if essay is None:
        return {
            "introduces": None,
            "introduces_url": "",
            "essay_held": False,
            "intro_scheduled": False,
            "intro_when": "",
            "hold_panel": {},
        }
    held = essays.held(essay)
    scheduled = held and essays.intro_scheduled(essay, which)
    picked = getattr(essay, f"intro_{which}_at")
    at, _picked = essays.intro_time(essay, which)
    return {
        "introduces": essay,
        "introduces_url": essays.url_for(essay),
        "essay_held": held,
        "intro_scheduled": scheduled,
        "intro_when": essays.intro_when(essay, which) if held else "",
        "hold_panel": {
            "notes": [
                posting_days.sentence(f"The default: {essays.DEFAULT_WORDS[which]}"),
                "It holds no slot until the essay has its address. A picked time must come after the essay's time.",
            ],
            "default_button": "Schedule at the default time",
            "open": False,
            "taken": "",
            **_picker_values(picked or at),
        }
        if held
        else {},
    }


@login_required
@require_permission("create_posts")
@require_GET
def item(request, workspace_id, post_id):
    workspace = _workspace(request, workspace_id)
    post = _post(workspace, post_id)
    return render(request, "review/item.html", _item_context(request, workspace, post))


def _live(request, workspace, post, *, seen_version=None, editing=False, since=""):
    """The chat, the Approve button, and the preview when its version changed, for an in-place swap."""
    context = _item_context(request, workspace, post)
    context["oob"] = True
    context["preview_changed"] = str(context["version_number"]) != str(seen_version)
    if editing:
        context["preview_changed"] = False
        context["state_token"], context["version_number"] = since, seen_version or ""
    return render(request, "review/partials/live.html", context)


@login_required
@require_permission("create_posts")
@require_GET
def live(request, workspace_id, post_id):
    """HTMX poll target. Answers 204 until something on the item changes."""
    workspace = _workspace(request, workspace_id)
    post = _post(workspace, post_id)
    if request.GET.get("since") == services.state_token(post):
        return HttpResponse(status=204)
    return _live(
        request,
        workspace,
        post,
        seen_version=request.GET.get("v"),
        # The owner's page holds text the server hasn't stored. The answer leaves the preview and the editor alone
        # and keeps the poll's token and version, so the change arrives on the first poll after the editing stops.
        editing=request.GET.get("editing") == "1",
        since=request.GET.get("since", ""),
    )


@login_required
@require_permission("create_posts")
@require_GET
def captions(request, workspace_id, post_id):
    workspace = _workspace(request, workspace_id)
    item = ReviewItem.objects.filter(post_id=post_id, workspace=workspace).first()
    if item is None or not item.captions_vtt:
        raise Http404
    body = item.captions_vtt if item.captions_vtt.lstrip().startswith("WEBVTT") else "WEBVTT\n\n" + item.captions_vtt
    return HttpResponse(body, content_type="text/vtt; charset=utf-8")


@login_required
@require_permission("approve_posts")
@require_POST
def message(request, workspace_id, post_id):
    """One free-form chat message. The agent that made the item reads it and changes the item."""
    workspace = _workspace(request, workspace_id)
    post = _post(workspace, post_id)
    is_htmx = request.headers.get("HX-Request") == "true"
    try:
        if any(pp.status in services.UNSCHEDULABLE_STATES for pp in post.platform_posts.all()):
            # A change to a scheduled post returns it to review first, so the new text posts only after
            # it is scheduled again (EXE-282). A direct edit keeps it scheduled instead.
            _, note = chat.revise_post(post, user=request.user, body=request.POST.get("body", ""))
            if note and not is_htmx:
                messages.info(request, note)
        else:
            services.queue_revision(post, request.user, request.POST.get("body", ""))
    except ReviewError as exc:
        if is_htmx:
            return HttpResponse(str(exc), status=exc.status, content_type="text/plain; charset=utf-8")
        messages.error(request, str(exc))
    if is_htmx:
        return _live(request, workspace, post, seen_version=services.latest_version_number(post))
    return redirect(_item_url(workspace, post))


@login_required
@require_permission("approve_posts")
@require_POST
def edit(request, workspace_id, post_id):
    """Save the owner's direct edit of the post text. It doesn't go to the agent; the Mac checks it."""
    workspace = _workspace(request, workspace_id)
    post = _post(workspace, post_id)
    is_htmx = request.headers.get("HX-Request") == "true"
    autosave = request.headers.get("X-Autosave") == "1"
    note = ""
    try:
        _check, note = edits.save_post_text(post, request.user, request.POST.get("text", ""))
    except ReviewError as exc:
        if is_htmx or autosave:
            return HttpResponse(str(exc), status=exc.status, content_type="text/plain; charset=utf-8")
        messages.error(request, str(exc))
        return redirect(_item_url(workspace, post))
    if autosave:
        # The editor stays as it is. The answer carries only the pieces around it: the poll with the token and
        # version this save made, the check label, and the schedule note.
        post = _post(workspace, post_id)
        response = render(
            request,
            "review/partials/autosave_post.html",
            {
                "workspace": workspace,
                "post": post,
                "state_token": services.state_token(post),
                "version_number": services.latest_version_number(post),
                "working": "",
                "edit_note": note,
                "check": edits.post_state(post),
                "check_id": "review-edit-check",
                "check_url": reverse("review:item_check", kwargs={"workspace_id": workspace.id, "post_id": post.id}),
            },
        )
        response["X-Autosave"] = "saved"
        return response
    if is_htmx:
        post = _post(workspace, post_id)
        context = _item_context(request, workspace, post)
        context.update(oob=True, preview_changed=True, edit_note=note)
        return render(request, "review/partials/live.html", context)
    if note:
        messages.success(request, note)
    return redirect(_item_url(workspace, post))


@login_required
@require_permission("create_posts")
@require_GET
def item_check(request, workspace_id, post_id):
    """HTMX poll target: the label beside the post editor while the Mac checks the owner's edit."""
    workspace = _workspace(request, workspace_id)
    post = _post(workspace, post_id)
    return render(
        request,
        "review/partials/edit_check.html",
        {
            "check": edits.post_state(post),
            "check_id": "review-edit-check",
            "check_url": reverse("review:item_check", kwargs={"workspace_id": workspace.id, "post_id": post.id}),
        },
    )


@login_required
@require_permission("approve_posts")
@require_POST
def schedule(request, workspace_id, post_id):
    """Schedule the post at its default, or at the day and time picked in the panel.

    A picked time on a day another post holds comes back to the panel with a
    notice and a "Schedule anyway" button.
    """
    workspace = _workspace(request, workspace_id)
    post = _post(workspace, post_id)
    perms = membership_permissions(request)
    at = None
    try:
        if request.POST.get("when") == "pick":
            at = _picked_time(request.POST)
        outcomes = services.schedule_post(
            post,
            request.user,
            at=at,
            confirm_taken=request.POST.get("confirm") == "1",
            can_schedule=perms.get("publish_directly", False),
        )
    except services.DayTakenError as exc:
        local = exc.at.astimezone(posting_days.POSTING_ZONE).replace(tzinfo=None)
        return redirect(f"{_item_url(workspace, post)}?pick={local.isoformat(timespec='minutes')}")
    except ReviewError as exc:
        messages.error(request, str(exc))
    else:
        for line in outcomes:
            messages.success(request, line)
    return redirect(_item_url(workspace, post))


@login_required
@require_permission("approve_posts")
@require_POST
def unschedule(request, workspace_id, post_id):
    """Take the post off the schedule and back to review. Its day opens for another post."""
    workspace = _workspace(request, workspace_id)
    post = _post(workspace, post_id)
    try:
        messages.success(request, services.unschedule_post(post, request.user))
    except ReviewError as exc:
        messages.error(request, str(exc))
    return redirect(_item_url(workspace, post))


@login_required
@require_permission("approve_posts")
@require_POST
def approve(request, workspace_id, post_id):
    """Schedule every version that waits for approval at its default. The older route for Schedule."""
    workspace = _workspace(request, workspace_id)
    post = _post(workspace, post_id)
    perms = membership_permissions(request)
    try:
        outcomes = services.approve_and_schedule(post, request.user, can_schedule=perms.get("publish_directly", False))
    except ReviewError as exc:
        messages.error(request, str(exc))
    else:
        for line in outcomes:
            messages.success(request, line)
    return redirect(_item_url(workspace, post))


# ---------------------------------------------------------------------------
# Workspace chat: the panel on every workspace page
# ---------------------------------------------------------------------------


def _chat_live(request, workspace, *, seen_change=None):
    from .templatetags.hub_chat import panel_context

    context = panel_context(request, workspace, oob=True)
    response = render(request, "review/chat/live.html", context)
    if seen_change is not None and context["chat_change"] and context["chat_change"] != seen_change:
        response["HX-Trigger"] = "hubChanged"
    return response


@login_required
@require_permission("create_posts")
@require_GET
def chat_live(request, workspace_id):
    """HTMX poll target for the chat panel. Answers 204 until the chat changes."""
    workspace = _workspace(request, workspace_id)
    if request.GET.get("since") == chat.state_token(workspace):
        return HttpResponse(status=204)
    return _chat_live(request, workspace, seen_change=request.GET.get("change", ""))


@login_required
@require_permission("approve_posts")
@require_POST
def chat_send(request, workspace_id):
    """One message to the agent on the Mac, which creates, moves, changes, approves, or removes posts."""
    workspace = _workspace(request, workspace_id)
    is_htmx = request.headers.get("HX-Request") == "true"
    page = request.POST.get("page", "")
    try:
        chat.send(workspace, request.user, request.POST.get("body", ""), page if page.startswith("/") else "")
    except ReviewError as exc:
        if is_htmx:
            return HttpResponse(str(exc), status=exc.status, content_type="text/plain; charset=utf-8")
        messages.error(request, str(exc))
    if is_htmx:
        return _chat_live(request, workspace)
    return redirect(
        page
        if page.startswith("/") and not page.startswith("//")
        else reverse("review:board", kwargs={"workspace_id": workspace.id})
    )


# ---------------------------------------------------------------------------
# Tweets: read each tweet beside its background, edit it, then approve or discard it
# ---------------------------------------------------------------------------

TWEET_ACTIONS = (
    "save",
    "approve",
    "schedule",
    "unschedule",
    "discard",
    "restore",
    "change",
    "picture-off",
    "picture-on",
)
TWEET_HISTORY = 30


def _http_url(value) -> str:
    value = str(value or "").strip()
    return value if value.startswith(("https://", "http://")) else ""


def _tweet_link(tweet: Tweet, visual) -> dict | None:
    """The article a tweet goes out with as a link: its address, with the headline, outlet, and preview photo the Mac read.

    A link tweet has no picture. Its text ends with the article's address, and X draws the article's own card under it.
    The Mac reads the photo and headline from the article's Open Graph tags. A page that refuses that read leaves no
    photo, and the card shows the headline and the plain link. Only an https photo is shown.
    """
    if not isinstance(visual, dict) or visual.get("kind") != "link" or tweet.image:
        return None
    url = _http_url(visual.get("url"))
    if not url or url not in (tweet.text or ""):
        return None
    image = str(visual.get("image_url") or "").strip()
    return {
        "url": url,
        "host": urlsplit(url).hostname or "",
        "title": str(visual.get("title") or "").strip(),
        "outlet": str(visual.get("outlet") or "").strip(),
        "image_url": image if image.startswith("https://") else "",
    }


def _tweet_output(tweet: Tweet):
    return IdeaOutput.objects.filter(tweet=tweet).select_related("idea").first()


def _tweet_view(tweet: Tweet) -> dict:
    """A tweet with its background laid out for the page. Only http and https links become links."""
    c = tweet.context if isinstance(tweet.context, dict) else {}
    output = _tweet_output(tweet)
    idea = output.idea if output else None
    checks = [
        {"claim": k.get("claim", ""), "quote": k.get("quote", ""), "url": _http_url(k.get("url"))}
        for k in c.get("checks") or []
        if isinstance(k, dict) and (k.get("claim") or k.get("quote"))
    ]
    sources = [u for u in (_http_url(s) for s in c.get("sources") or []) if u]
    working = bool(tweet.change_request) or tweet.status in (Tweet.Status.APPROVED, Tweet.Status.POSTING)
    return {
        "t": tweet,
        "c": c,
        "fact_url": _http_url(c.get("fact_url")),
        "posted_url": _http_url(tweet.posted_url),
        "checks": checks,
        "sources": sources,
        "length": tweets.weighted_length(tweet.text),
        "edited": tweet.text != tweet.written_text,
        "editable": tweet.status in tweets.EDITABLE and not tweet.change_request,
        "voice": c.get("voice") if isinstance(c.get("voice"), dict) else {},
        "visual": c.get("visual") if isinstance(c.get("visual"), dict) else {},
        "has_image": bool(tweet.image),
        # The article preview of a tweet that goes out with its article's link and no picture.
        "link": _tweet_link(tweet, c.get("visual")),
        "image_alt": str((c.get("visual") or {}).get("title") or (c.get("visual") or {}).get("quote") or "")
        if isinstance(c.get("visual"), dict)
        else "",
        "image_version": int(tweet.updated_at.timestamp()),
        "working": working,
        "scheduled_label": posting_days.sentence(f"Scheduled for {posting_days.when_label(tweet.scheduled_at)}")
        if tweet.status == Tweet.Status.SCHEDULED and tweet.scheduled_at
        else "",
        **_picker_values(tweet.scheduled_at if tweet.status == Tweet.Status.SCHEDULED else None),
        # The idea this tweet was written from, when the owner picked one (EXE-282). Its card links the idea's home
        # board (``related.board_url``), or names the idea without a link when its home is a tweet, which has no board.
        "idea": idea,
        # EXE-329. The page of all three pieces, when the tweet is one piece of a Founder Thought.
        "thought_url": ideas.thought_url(idea),
        # The other formats of that idea, and "Also write as" (phase 6). None for a tweet with no idea.
        "related": ideas.related_view(idea, ideas.TWEET),
        # True when the tweet was written from the same research and argument as the idea's post.
        "from_argument": bool(output and output.written_from == ideas.ARGUMENT),
        # The Mac's checks on the owner's last direct edit, while the owner can still change the tweet.
        "check": edits.tweet_state(tweet) if tweet.status in tweets.EDITABLE and not tweet.change_request else None,
        # The essay this tweet introduces, and whether it waits for the essay's address (phase 7).
        **_introduces(essays.essay_of_tweet(tweet), "tweet"),
    }


_newest_batch_first = tweets.newest_batch_first


def _tweet(workspace, tweet_id) -> Tweet:
    return get_object_or_404(Tweet, id=tweet_id, workspace=workspace)


def _tweet_card(request, workspace, tweet):
    context = {"workspace": workspace, "can_review": membership_permissions(request).get("approve_posts", False)}
    return render(request, "review/partials/tweet_card.html", {**context, **_tweet_view(tweet)})


@login_required
@require_permission("create_posts")
@require_GET
def tweets_page(request, workspace_id):
    workspace = _workspace(request, workspace_id)
    tweets.expire_stale(workspace)
    rows = Tweet.objects.filter(workspace=workspace)
    open_statuses = tweets.OPEN_STATUSES
    context = {
        "workspace": workspace,
        "can_review": membership_permissions(request).get("approve_posts", False),
        "open": [_tweet_view(t) for t in _newest_batch_first(rows.filter(status__in=open_statuses))],
        "posted": [
            _tweet_view(t) for t in rows.filter(status=Tweet.Status.POSTED).order_by("-posted_at")[:TWEET_HISTORY]
        ],
        "discarded": [
            _tweet_view(t) for t in rows.filter(status=Tweet.Status.DISCARDED).order_by("-updated_at")[:TWEET_HISTORY]
        ],
        "newest": rows.order_by("-created_at").values_list("created_at", flat=True).first(),
    }
    return render(request, "review/tweets.html", context)


@login_required
@require_permission("create_posts")
@require_GET
def tweet_card(request, workspace_id, tweet_id):
    """HTMX poll target for one tweet while the Mac rewrites or posts it."""
    workspace = _workspace(request, workspace_id)
    tweets.expire_stale(workspace)
    return _tweet_card(request, workspace, _tweet(workspace, tweet_id))


@login_required
@require_permission("create_posts")
@require_GET
def tweet_check(request, workspace_id, tweet_id):
    """HTMX poll target: the label beside one tweet while the Mac checks the owner's edit."""
    workspace = _workspace(request, workspace_id)
    tweet = _tweet(workspace, tweet_id)
    view = _tweet_view(tweet)
    return render(
        request,
        "review/partials/edit_check.html",
        {
            "check": view["check"],
            "check_id": f"tweet-check-{tweet.id}",
            "check_url": reverse("review:tweet_check", kwargs={"workspace_id": workspace.id, "tweet_id": tweet.id}),
        },
    )


@login_required
@require_permission("create_posts")
@require_GET
def tweet_image(request, workspace_id, tweet_id):
    """The tweet's picture, for the page."""
    tweet = _tweet(_workspace(request, workspace_id), tweet_id)
    if not tweet.image:
        raise Http404()
    response = HttpResponse(bytes(tweet.image), content_type="image/png")
    response["Cache-Control"] = "private, max-age=86400"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@login_required
@require_permission("create_posts")
@require_GET
def tweets_new(request, workspace_id):
    """HTMX poll target for the page: the tweets that arrived after the newest one shown. Answers 204 when there are none."""
    from django.utils.dateparse import parse_datetime

    workspace = _workspace(request, workspace_id)
    since = parse_datetime(request.GET.get("since", "") or "")
    rows = Tweet.objects.filter(workspace=workspace, status=Tweet.Status.REVIEW)
    rows = _newest_batch_first(rows.filter(created_at__gt=since) if since else rows)
    if not rows:
        return HttpResponse(status=204)
    context = {
        "workspace": workspace,
        "can_review": membership_permissions(request).get("approve_posts", False),
        "cards": [_tweet_view(t) for t in rows],
        "newest": max(t.created_at for t in rows),
    }
    return render(request, "review/partials/tweets_new.html", context)


@login_required
@require_permission("approve_posts")
@require_POST
def tweet_action(request, workspace_id, tweet_id, action):
    """Save an edit, schedule, unschedule, discard, restore, or ask for a change. Answers with the tweet's card."""
    workspace = _workspace(request, workspace_id)
    if action not in TWEET_ACTIONS:
        raise Http404()
    tweet = _tweet(workspace, tweet_id)
    text = request.POST.get("text")
    autosave = action == "save" and request.headers.get("X-Autosave") == "1"
    try:
        if action == "save":
            tweet = tweets.save_text(tweet, text or "", request.user)
        elif action == "approve":
            tweet = tweets.approve(tweet, request.user, text)
        elif action == "schedule":
            at = _picked_time(request.POST) if request.POST.get("when") == "pick" else None
            tweet = tweets.schedule(tweet, request.user, at=at, text=text)
        elif action == "unschedule":
            tweet = tweets.unschedule(tweet)
        elif action == "discard":
            tweet = tweets.discard(tweet, request.user)
        elif action == "restore":
            tweet = tweets.restore(tweet)
        elif action in ("picture-off", "picture-on"):
            tweet = tweets.set_picture(tweet, action == "picture-on")
        else:
            tweet = tweets.request_change(tweet, request.POST.get("body", ""), text, request.user)
    except ReviewError as exc:
        if autosave or request.headers.get("HX-Request") == "true":
            return HttpResponse(str(exc), status=exc.status, content_type="text/plain; charset=utf-8")
        messages.error(request, str(exc))
        return redirect(reverse("review:tweets", kwargs={"workspace_id": workspace.id}))
    if autosave:
        # The card stays as it is. The answer carries the check label and the "Edited by you" chip only.
        view = _tweet_view(tweet)
        response = render(
            request,
            "review/partials/autosave_tweet.html",
            {
                "t": tweet,
                "edited": view["edited"],
                "check": view["check"],
                "check_id": f"tweet-check-{tweet.id}",
                "check_url": reverse("review:tweet_check", kwargs={"workspace_id": workspace.id, "tweet_id": tweet.id}),
            },
        )
        response["X-Autosave"] = "saved"
        return response
    if request.headers.get("HX-Request") == "true":
        return _tweet_card(request, workspace, tweet)
    return redirect(reverse("review:tweets", kwargs={"workspace_id": workspace.id}))


# ---------------------------------------------------------------------------
# Replies: read the post and its context, edit the reply, copy it, and post it on X by hand (EXE-332)
# ---------------------------------------------------------------------------

REPLY_ACTIONS = ("save", "swap", "posted", "skip", "restore", "change")
REPLY_HISTORY = 30


def _reply_view(reply: Reply) -> dict:
    """A reply with its post and context laid out for the page. Only http and https links become links."""
    c = reply.context if isinstance(reply.context, dict) else {}
    facts = [
        {"claim": f.get("claim", ""), "url": _http_url(f.get("url"))}
        for f in c.get("facts") or []
        if isinstance(f, dict) and f.get("claim")
    ]
    metrics = reply.metrics if isinstance(reply.metrics, dict) else {}
    return {
        "r": reply,
        "about": c.get("about", ""),
        "why_funny": c.get("why_funny", ""),
        "facts": facts,
        "likes": metrics.get("like_count"),
        "replies_count": metrics.get("reply_count"),
        "views": metrics.get("impression_count"),
        "length": tweets.weighted_length(reply.text),
        "edited": reply.text != reply.written_text,
        "editable": reply.status in replies.EDITABLE and not reply.change_request,
        "working": bool(reply.change_request),
    }


def _reply(workspace, reply_id) -> Reply:
    return get_object_or_404(Reply, id=reply_id, workspace=workspace)


def _reply_card(request, workspace, reply):
    context = {"workspace": workspace, "can_review": membership_permissions(request).get("approve_posts", False)}
    return render(request, "review/partials/reply_card.html", {**context, **_reply_view(reply)})


@login_required
@require_permission("create_posts")
@require_GET
def replies_page(request, workspace_id):
    workspace = _workspace(request, workspace_id)
    rows = Reply.objects.filter(workspace=workspace)
    context = {
        "workspace": workspace,
        "can_review": membership_permissions(request).get("approve_posts", False),
        "tab": "replies",
        "open": [_reply_view(r) for r in replies.open_replies(workspace)],
        "earlier": [_reply_view(r) for r in replies.earlier_replies(workspace, limit=REPLY_HISTORY)],
        "posted": [
            _reply_view(r) for r in rows.filter(status=Reply.Status.POSTED).order_by("-posted_at")[:REPLY_HISTORY]
        ],
        "skipped": [
            _reply_view(r) for r in rows.filter(status=Reply.Status.SKIPPED).order_by("-skipped_at")[:REPLY_HISTORY]
        ],
    }
    return render(request, "review/replies.html", context)


@login_required
@require_permission("create_posts")
@require_GET
def reply_card(request, workspace_id, reply_id):
    """HTMX poll target for one reply while the Mac rewrites it."""
    workspace = _workspace(request, workspace_id)
    return _reply_card(request, workspace, _reply(workspace, reply_id))


@login_required
@require_permission("approve_posts")
@require_POST
def reply_action(request, workspace_id, reply_id, action):
    """Save an edit, swap in another take, mark posted or skipped, bring one back, or ask for a change."""
    workspace = _workspace(request, workspace_id)
    if action not in REPLY_ACTIONS:
        raise Http404()
    reply = _reply(workspace, reply_id)
    text = request.POST.get("text")
    autosave = action == "save" and request.headers.get("X-Autosave") == "1"
    try:
        if action == "save":
            reply = replies.save_text(reply, text or "")
        elif action == "swap":
            try:
                index = int(request.POST.get("index", ""))
            except ValueError:
                raise ReviewError("That take isn't there.", status=404) from None
            reply = replies.swap(reply, index)
        elif action == "posted":
            reply = replies.mark_posted(reply, request.user, text)
        elif action == "skip":
            reply = replies.skip(reply, request.user)
        elif action == "restore":
            reply = replies.restore(reply)
        else:
            reply = replies.request_change(reply, request.POST.get("body", ""), text)
    except ReviewError as exc:
        if autosave or request.headers.get("HX-Request") == "true":
            return HttpResponse(str(exc), status=exc.status, content_type="text/plain; charset=utf-8")
        messages.error(request, str(exc))
        return redirect(reverse("review:replies", kwargs={"workspace_id": workspace.id}))
    if autosave:
        response = render(
            request, "review/partials/autosave_reply.html", {"r": reply, "edited": reply.text != reply.written_text}
        )
        response["X-Autosave"] = "saved"
        return response
    if request.headers.get("HX-Request") == "true":
        return _reply_card(request, workspace, reply)
    return redirect(reverse("review:replies", kwargs={"workspace_id": workspace.id}))


# ---------------------------------------------------------------------------
# The failed-post alert on the Scheduled page
# ---------------------------------------------------------------------------


@login_required
@require_permission("approve_posts")
@require_POST
def dismiss_failure(request, workspace_id):
    """Hide one line of the failed-post alert, then go back to the Scheduled page."""
    import uuid

    from . import failures

    workspace = _workspace(request, workspace_id)
    try:
        item_id = str(uuid.UUID(request.POST.get("id", "")))
        failures.dismiss(workspace, request.user, request.POST.get("kind", ""), item_id)
    except ValueError:
        messages.error(request, "Say which failure to dismiss.")
    except ReviewError as exc:
        messages.error(request, str(exc))
    return redirect(reverse("calendar:calendar", kwargs={"workspace_id": workspace.id}))


# ---------------------------------------------------------------------------
# The Show board: guest interviews and solo videos, from idea to published
# ---------------------------------------------------------------------------


def _show_card(workspace, card_id) -> ShowCard:
    return get_object_or_404(ShowCard.objects.prefetch_related("jobs"), id=card_id, workspace=workspace)


@login_required
@require_permission("create_posts")
@require_GET
def show_page(request, workspace_id):
    workspace = _workspace(request, workspace_id)
    return render(request, "review/show.html", {"workspace": workspace, "columns": show.columns(workspace)})


@login_required
@require_permission("create_posts")
@require_GET
def show_board(request, workspace_id):
    """The columns alone. The page loads them again in place when the Mac changes a card."""
    workspace = _workspace(request, workspace_id)
    return render(
        request, "review/partials/show_board.html", {"workspace": workspace, "columns": show.columns(workspace)}
    )


@login_required
@require_permission("create_posts")
@require_GET
def show_card(request, workspace_id, card_id):
    """An open card: the research, the links, and the draft."""
    workspace = _workspace(request, workspace_id)
    view = show.card_view(_show_card(workspace, card_id))
    return render(request, "review/partials/show_card_detail.html", {"workspace": workspace, "view": view})


@login_required
@require_permission("create_posts")
@require_POST
def show_pick_title(request, workspace_id, card_id):
    """The owner picks one of the card's title options, or clears the pick."""
    workspace = _workspace(request, workspace_id)
    card = _show_card(workspace, card_id)
    try:
        show.pick_title(card, request.POST.get("title", ""))
    except ReviewError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=exc.status)
    return JsonResponse({"ok": True, "card_id": str(card.id), "picked_title": card.picked_title})


@login_required
@require_permission("create_posts")
@require_POST
def show_move(request, workspace_id, card_id):
    """A drag to another column. The answer carries the card as it reads in its new column."""
    workspace = _workspace(request, workspace_id)
    card = _show_card(workspace, card_id)
    try:
        show.move(card, request.POST.get("stage", ""), user=request.user)
    except ReviewError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=exc.status)
    card = _show_card(workspace, card_id)
    html = render_to_string(
        "review/partials/show_card.html", {"workspace": workspace, "view": show.card_view(card)}, request=request
    )
    return JsonResponse({"ok": True, "card_id": str(card.id), "stage": card.stage, "card_html": html})


# ---------------------------------------------------------------------------
# Control center: the Mac's snapshot of marketing and sales, and the hub's own content counts. The owner changes stalls, goal targets, and tests here.
# ---------------------------------------------------------------------------


@login_required
@require_permission("create_posts")
@require_GET
def control_page(request, workspace_id):
    workspace = _workspace(request, workspace_id)
    return render(request, "review/control.html", {**control.page_context(workspace), "tab": "overview"})


@login_required
@require_permission("create_posts")
@require_GET
def control_email_page(request, workspace_id):
    """The Email tab of the Control center. It is read-only: nothing here sends, resumes, or approves."""
    workspace = _workspace(request, workspace_id)
    return render(request, "review/control.html", {**control.page_context(workspace), "tab": "email"})


@login_required
@require_permission("create_posts")
@require_POST
def control_stall(request, workspace_id):
    """The inline editor on a prospect row saves here. The change waits as a request until the Mac applies it."""
    workspace = _workspace(request, workspace_id)
    try:
        req = control.create_stall_request(workspace, request.user, request.POST)
    except ReviewError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=exc.status)
    return JsonResponse(
        {
            "ok": True,
            "id": str(req.id),
            "status": req.status,
            "note": "Saving to your Mac" if req.status == "pending" else "Saved",
        }
    )


@login_required
@require_permission("create_posts")
@require_POST
def control_goal_target(request, workspace_id):
    """The Change target control on a goal row saves here. The change waits as a request until the Mac applies it."""
    workspace = _workspace(request, workspace_id)
    try:
        req = control.create_goal_target_request(workspace, request.user, request.POST)
    except ReviewError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=exc.status)
    if req is None:
        return JsonResponse({"ok": True, "id": None, "status": "unchanged", "note": "No change"})
    return JsonResponse({"ok": True, "id": str(req.id), "status": req.status, "note": "Saving to your Mac"})


@login_required
@require_permission("create_posts")
@require_POST
def control_test(request, workspace_id):
    """Approve, Drop, and Keep on a test save here. The press waits as a request until the Mac applies it. Undo cancels a Drop that still waits."""
    workspace = _workspace(request, workspace_id)
    if request.POST.get("action") == "undo":
        try:
            control.cancel_test_drop(workspace, request.POST)
        except ReviewError as exc:
            return JsonResponse({"ok": False, "error": str(exc)}, status=exc.status)
        return JsonResponse({"ok": True, "id": None, "status": "cancelled", "note": "Drop undone"})
    try:
        req = control.create_test_request(workspace, request.user, request.POST)
    except ReviewError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=exc.status)
    return JsonResponse({"ok": True, "id": str(req.id), "status": req.status, "note": "Saving to your Mac"})


@login_required
@require_permission("create_posts")
@require_GET
def control_live(request, workspace_id):
    """HTMX poll target for the Control center. Answers 204 until a snapshot arrives, the snapshot turns stale, or Content changes."""
    workspace = _workspace(request, workspace_id)
    if request.GET.get("since") == control.state_token(workspace):
        return HttpResponse(status=204)
    return render(request, "review/partials/control_body.html", {**control.page_context(workspace), "tab": "overview"})


@login_required
@require_permission("create_posts")
@require_GET
def control_email_live(request, workspace_id):
    """HTMX poll target for the Email tab. It answers 204 until the snapshot changes, and swaps only the Email tab."""
    workspace = _workspace(request, workspace_id)
    if request.GET.get("since") == control.state_token(workspace):
        return HttpResponse(status=204)
    return render(request, "review/partials/control_body.html", {**control.page_context(workspace), "tab": "email"})
