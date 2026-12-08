"""The LinkedIn posts pages (the board, and the item page with its chat and Approve button) and the Tweets page."""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from apps.composer.models import Post
from apps.members.decorators import membership_permissions, require_permission
from apps.members.models import WorkspaceMembership
from apps.workspaces.models import Workspace

from . import chat, edits, services, tweets
from .models import ReviewItem, RevisionRequest, Tweet, content_type_label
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
# Board
# ---------------------------------------------------------------------------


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
        columns[column].append(
            {
                "post": post,
                "type_label": content_type_label(services.infer_content_type(post)),
                "platforms": sorted({pp.social_account.get_platform_display() for pp in pps}),
                "slot": services.slot_for(post),
                "open_revisions": post.open_revision_count,
                "title": post.title or post.caption_snippet or "Untitled",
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
    # Versions the Approve button covers. While the agent works they wait in rework and the button is off.
    approve_targets = [
        pp for pp in pps if pp.status in services.APPROVABLE_STATES or (working and pp.status == "changes_requested")
    ]
    return {
        "workspace": workspace,
        "post": post,
        "item": item,
        "content_type": services.infer_content_type(post),
        "platform_posts": pps,
        "documents": [pm for pm in media if pm.media_asset.media_type == "document"],
        "images": [pm for pm in media if pm.media_asset.media_type in ("image", "gif")],
        "videos": [pm for pm in media if pm.media_asset.media_type == "video"],
        "column": services.board_column([pp.status for pp in pps], len(open_statuses)),
        "working": working,
        "thread": thread,
        "approve_targets": approve_targets,
        # What approval does with each version: its set time, or the next open slot as it stands now.
        "slot_notes": services.next_slot_notes(post, approve_targets) if can_review and approve_targets else [],
        "can_review": can_review,
        # The agent can change an item it made, while a version is still in review or rework.
        "can_chat": bool(can_review and item and any(pp.status in services.FEEDBACK_STATES for pp in pps)),
        "state_token": services.state_token(post),
        "version_number": services.latest_version_number(post),
        "post_text": edits.post_text(post, pps),
        "can_edit": can_edit,
        # Saving an edit to a scheduled or approved post sends it back to review, as a chat change does.
        "edit_reopens": can_edit and any(pp.status in edits.REOPENED_STATUSES for pp in pps),
        "check": edits.post_state(post, pps=pps) if can_edit else None,
    }


@login_required
@require_permission("create_posts")
@require_GET
def item(request, workspace_id, post_id):
    workspace = _workspace(request, workspace_id)
    post = _post(workspace, post_id)
    return render(request, "review/item.html", _item_context(request, workspace, post))


def _live(request, workspace, post, *, seen_version=None):
    """The chat, the Approve button, and the preview when its version changed, for an in-place swap."""
    context = _item_context(request, workspace, post)
    context["oob"] = True
    context["preview_changed"] = str(context["version_number"]) != str(seen_version)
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
    return _live(request, workspace, post, seen_version=request.GET.get("v"))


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
    note = ""
    try:
        _check, note = edits.save_post_text(post, request.user, request.POST.get("text", ""))
    except ReviewError as exc:
        if is_htmx:
            return HttpResponse(str(exc), status=exc.status, content_type="text/plain; charset=utf-8")
        messages.error(request, str(exc))
        return redirect(_item_url(workspace, post))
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
def approve(request, workspace_id, post_id):
    """Approve every version that is waiting, and schedule each at its set time or in the next open slot."""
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

TWEET_ACTIONS = ("save", "approve", "discard", "restore", "change", "picture-off", "picture-on")
TWEET_HISTORY = 30


def _http_url(value) -> str:
    value = str(value or "").strip()
    return value if value.startswith(("https://", "http://")) else ""


def _tweet_view(tweet: Tweet) -> dict:
    """A tweet with its background laid out for the page. Only http and https links become links."""
    c = tweet.context if isinstance(tweet.context, dict) else {}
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
        "image_alt": str((c.get("visual") or {}).get("title") or (c.get("visual") or {}).get("quote") or "")
        if isinstance(c.get("visual"), dict)
        else "",
        "image_version": int(tweet.updated_at.timestamp()),
        "working": working,
        # The Mac's checks on the owner's last direct edit, while the owner can still change the tweet.
        "check": edits.tweet_state(tweet) if tweet.status in tweets.EDITABLE and not tweet.change_request else None,
    }


def _newest_batch_first(rows) -> list[Tweet]:
    """The newest research batch first, and inside a batch the researcher's order."""
    in_order = sorted(rows, key=lambda t: (t.number, t.created_at))
    return sorted(in_order, key=lambda t: t.batch or t.created_at.isoformat(), reverse=True)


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
    open_statuses = (Tweet.Status.REVIEW, Tweet.Status.FAILED, Tweet.Status.APPROVED, Tweet.Status.POSTING)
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
    """Save an edit, approve, discard, restore, or ask the agent for a change. Answers with the tweet's card."""
    workspace = _workspace(request, workspace_id)
    if action not in TWEET_ACTIONS:
        raise Http404()
    tweet = _tweet(workspace, tweet_id)
    text = request.POST.get("text")
    try:
        if action == "save":
            tweet = tweets.save_text(tweet, text or "", request.user)
        elif action == "approve":
            tweet = tweets.approve(tweet, request.user, text)
        elif action == "discard":
            tweet = tweets.discard(tweet, request.user)
        elif action == "restore":
            tweet = tweets.restore(tweet)
        elif action in ("picture-off", "picture-on"):
            tweet = tweets.set_picture(tweet, action == "picture-on")
        else:
            tweet = tweets.request_change(tweet, request.POST.get("body", ""), text, request.user)
    except ReviewError as exc:
        if request.headers.get("HX-Request") == "true":
            return HttpResponse(str(exc), status=exc.status, content_type="text/plain; charset=utf-8")
        messages.error(request, str(exc))
        return redirect(reverse("review:tweets", kwargs={"workspace_id": workspace.id}))
    if request.headers.get("HX-Request") == "true":
        return _tweet_card(request, workspace, tweet)
    return redirect(reverse("review:tweets", kwargs={"workspace_id": workspace.id}))
