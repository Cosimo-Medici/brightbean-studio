"""Review tab on the Create page: the board, and the item page with its chat and Approve button."""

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

from . import chat, services
from .models import ReviewItem, RevisionRequest, content_type_label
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
        # Versions the Approve button covers. While the agent works they wait in rework and the button is off.
        "approve_targets": [
            pp
            for pp in pps
            if pp.status in services.APPROVABLE_STATES or (working and pp.status == "changes_requested")
        ],
        "can_review": can_review,
        # The agent can change an item it made, while a version is still in review or rework.
        "can_chat": bool(can_review and item and any(pp.status in services.FEEDBACK_STATES for pp in pps)),
        "state_token": services.state_token(post),
        "version_number": services.latest_version_number(post),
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
def approve(request, workspace_id, post_id):
    """Approve every version that is waiting, and schedule each at its planned slot."""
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
