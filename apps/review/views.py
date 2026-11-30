"""Review tab on the Create page: the board, the item page, and feedback rules."""

from __future__ import annotations

import datetime as dt

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.composer.models import Post
from apps.members.decorators import membership_permissions, require_permission
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

from . import services
from .models import CONTENT_TYPE_LABELS, FeedbackRule, ReviewItem, RevisionRequest, content_type_label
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
    week = request.GET.get("week", "")
    type_filter = request.GET.get("type", "")
    platform = request.GET.get("platform", "")
    producer = request.GET.get("producer", "")

    qs = services.annotate_board(
        Post.objects.filter(workspace=workspace)
        .select_related("review_item")
        .prefetch_related("platform_posts__social_account", "media_attachments__media_asset")
    )
    if platform:
        qs = qs.filter(platform_posts__social_account__platform=platform).distinct()
    if producer == "hub":
        qs = qs.filter(review_item__isnull=True)
    elif producer:
        qs = qs.filter(review_item__producer=producer)
    posts = list(qs.order_by("-updated_at")[:BOARD_LIMIT])

    week_date = None
    if week:
        try:
            week_date = dt.date.fromisoformat(week)
        except ValueError:
            week_date = None

    columns = {key: [] for key, _ in services.BOARD_COLUMNS}
    for post in posts:
        content_type = services.infer_content_type(post)
        if type_filter and content_type != type_filter:
            continue
        slot = services.slot_for(post)
        if week_date and services.week_start(slot or post.created_at) != week_date:
            continue
        pps = list(post.platform_posts.all())
        column = services.board_column([pp.status for pp in pps], post.open_revision_count)
        item = getattr(post, "review_item", None)
        columns[column].append(
            {
                "post": post,
                "type_label": content_type_label(content_type),
                "producer": item.producer if item else "",
                "platforms": sorted({pp.social_account.get_platform_display() for pp in pps}),
                "slot": slot,
                "open_revisions": post.open_revision_count,
                "title": post.title or post.caption_snippet or "Untitled",
            }
        )

    today = timezone.localdate()
    this_monday = today - dt.timedelta(days=today.weekday())
    weeks = [this_monday + dt.timedelta(weeks=n) for n in range(-4, 9)]
    producers = sorted(set(ReviewItem.objects.filter(workspace=workspace).values_list("producer", flat=True)))
    labels = dict(SocialAccount._meta.get_field("platform").choices)
    platforms = sorted(
        {(p, labels.get(p, p)) for p in workspace.social_accounts.values_list("platform", flat=True)},
        key=lambda pair: pair[1],
    )
    context = {
        "workspace": workspace,
        "columns": [(key, label, columns[key]) for key, label in services.BOARD_COLUMNS],
        "weeks": weeks,
        "this_monday": this_monday,
        "types": sorted(CONTENT_TYPE_LABELS.items(), key=lambda kv: kv[1]),
        "producers": producers,
        "platforms": platforms,
        "filters": {"week": week, "type": type_filter, "platform": platform, "producer": producer},
        "limited": len(posts) >= BOARD_LIMIT,
    }
    return render(request, "review/board.html", context)


# ---------------------------------------------------------------------------
# Item page
# ---------------------------------------------------------------------------


def _item_context(request, workspace, post):
    item = ReviewItem.objects.filter(post=post).select_related("thumbnail", "producer_user").first()
    pps = list(post.platform_posts.select_related("social_account").order_by("created_at"))
    media = list(post.media_attachments.select_related("media_asset").order_by("position"))
    content_type = services.infer_content_type(post)
    open_count = services.open_revisions(post).count()
    versions = list(post.versions.select_related("created_by").order_by("-version_number"))

    comparison = None
    if len(versions) >= 2:
        by_number = {v.version_number: v for v in versions}
        try:
            new_n = int(request.GET.get("v2") or versions[0].version_number)
            old_n = int(request.GET.get("v1") or (new_n - 1))
        except ValueError:
            new_n, old_n = versions[0].version_number, versions[1].version_number
        if old_n in by_number and new_n in by_number and old_n != new_n:
            comparison = services.compare_versions(by_number[old_n], by_number[new_n], workspace)

    thread = list(services.thread(post))
    for comment in thread:
        revisions = list(comment.revision_requests.all())
        comment.revision = revisions[0] if revisions else None
        comment.is_producer = services.is_producer_user(comment.author)

    perms = membership_permissions(request)
    documents = [pm for pm in media if pm.media_asset.media_type == "document"]
    images = [pm for pm in media if pm.media_asset.media_type in ("image", "gif")]
    videos = [pm for pm in media if pm.media_asset.media_type == "video"]
    revisions = list(post.revision_requests.select_related("created_by", "result_version").order_by("-created_at"))
    return {
        "workspace": workspace,
        "post": post,
        "item": item,
        "content_type": content_type,
        "type_label": content_type_label(content_type),
        "platform_posts": pps,
        "media": media,
        "documents": documents,
        "images": images,
        "videos": videos,
        "column": services.board_column([pp.status for pp in pps], open_count),
        "column_label": services.BOARD_LABELS[services.board_column([pp.status for pp in pps], open_count)],
        "open_count": open_count,
        "versions": versions,
        "comparison": comparison,
        "thread": thread,
        "revisions": revisions,
        "approvable": [pp for pp in pps if pp.status in services.APPROVABLE_STATES],
        "feedback_targets": [pp for pp in pps if pp.status in services.FEEDBACK_STATES],
        "can_review": perms.get("approve_posts", False),
        "state_token": services.state_token(post),
        "target_kinds": RevisionRequest.TargetKind.choices,
    }


@login_required
@require_permission("create_posts")
@require_GET
def item(request, workspace_id, post_id):
    workspace = _workspace(request, workspace_id)
    post = _post(workspace, post_id)
    return render(request, "review/item.html", _item_context(request, workspace, post))


@login_required
@require_permission("create_posts")
@require_GET
def item_status(request, workspace_id, post_id):
    """HTMX poll target. Reloads the item page when anything on it changed."""
    workspace = _workspace(request, workspace_id)
    post = _post(workspace, post_id)
    token = services.state_token(post)
    if request.GET.get("since") and request.GET["since"] != token:
        response = HttpResponse(status=204)
        response["HX-Refresh"] = "true"
        return response
    open_count = services.open_revisions(post).count()
    return render(
        request,
        "review/partials/item_status.html",
        {"workspace": workspace, "post": post, "state_token": token, "open_count": open_count},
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


def _target_from_form(data):
    target = {"kind": data.get("target_kind") or "whole"}
    for key in ("excerpt", "media_id", "page", "start_seconds", "end_seconds", "platform_post_id"):
        value = (data.get(key) or "").strip()
        if value:
            target[key] = value
    return target


@login_required
@require_permission("approve_posts")
@require_POST
def feedback(request, workspace_id, post_id):
    workspace = _workspace(request, workspace_id)
    post = _post(workspace, post_id)
    try:
        services.queue_revision(
            post,
            request.user,
            request.POST.get("body", ""),
            _target_from_form(request.POST),
            save_as_rule=request.POST.get("save_as_rule") == "on",
        )
    except ReviewError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, "Feedback sent. The item is being reworked.")
    return redirect(_item_url(workspace, post))


@login_required
@require_permission("create_posts")
@require_POST
def comment(request, workspace_id, post_id):
    """A plain message in the thread. It doesn't queue a revision."""
    workspace = _workspace(request, workspace_id)
    post = _post(workspace, post_id)
    try:
        services.post_reply(post, request.user, request.POST.get("body", ""), parent_id=request.POST.get("parent_id"))
    except ReviewError as exc:
        messages.error(request, str(exc))
    return redirect(_item_url(workspace, post) + "#thread")


@login_required
@require_permission("approve_posts")
@require_POST
def approve(request, workspace_id, post_id):
    workspace = _workspace(request, workspace_id)
    post = _post(workspace, post_id)
    perms = membership_permissions(request)
    try:
        outcomes = services.approve_and_schedule(
            post,
            request.user,
            platform_post_ids=request.POST.getlist("platform_post_ids"),
            can_schedule=perms.get("publish_directly", False),
        )
    except ReviewError as exc:
        messages.error(request, str(exc))
    else:
        for line in outcomes:
            messages.success(request, line)
    return redirect(_item_url(workspace, post))


@login_required
@require_permission("approve_posts")
@require_POST
def reject(request, workspace_id, post_id):
    workspace = _workspace(request, workspace_id)
    post = _post(workspace, post_id)
    try:
        services.reject_item(
            post,
            request.user,
            request.POST.get("reason", ""),
            platform_post_ids=request.POST.getlist("platform_post_ids"),
        )
    except ReviewError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, "Rejected.")
    return redirect(_item_url(workspace, post))


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


@login_required
@require_permission("approve_posts")
@require_GET
def rules(request, workspace_id):
    workspace = _workspace(request, workspace_id)
    show = request.GET.get("show", "active")
    qs = FeedbackRule.objects.filter(workspace=workspace).select_related("created_by")
    if show != "all":
        qs = qs.filter(active=True)
    producers = sorted(set(ReviewItem.objects.filter(workspace=workspace).values_list("producer", flat=True)))
    return render(
        request,
        "review/rules.html",
        {
            "workspace": workspace,
            "rules": qs,
            "show": show,
            "types": sorted(CONTENT_TYPE_LABELS.items(), key=lambda kv: kv[1]),
            "producers": producers,
        },
    )


@login_required
@require_permission("approve_posts")
@require_POST
def rule_save(request, workspace_id, rule_id=None):
    workspace = _workspace(request, workspace_id)
    text = (request.POST.get("text") or "").strip()
    if not text:
        messages.error(request, "A rule needs some text.")
        return redirect("review:rules", workspace_id=workspace.id)
    content_type = (request.POST.get("content_type") or "").strip()
    producer = (request.POST.get("producer") or "").strip()
    try:
        content_type = services.validate_slug(content_type, "Type") if content_type else ""
        producer = services.validate_slug(producer, "Producer") if producer else ""
    except ReviewError as exc:
        messages.error(request, str(exc))
        return redirect("review:rules", workspace_id=workspace.id)
    if rule_id:
        rule = get_object_or_404(FeedbackRule, id=rule_id, workspace=workspace)
        rule.text, rule.content_type, rule.producer = text, content_type, producer
        if request.POST.get("active_present"):
            rule.active = request.POST.get("active") == "on"
        rule.save(update_fields=["text", "content_type", "producer", "active", "updated_at"])
        messages.success(request, "Rule saved.")
    else:
        FeedbackRule.objects.create(
            workspace=workspace, text=text, content_type=content_type, producer=producer, created_by=request.user
        )
        messages.success(request, "Rule added.")
    return redirect("review:rules", workspace_id=workspace.id)


@login_required
@require_permission("approve_posts")
@require_POST
def rule_deactivate(request, workspace_id, rule_id):
    workspace = _workspace(request, workspace_id)
    rule = get_object_or_404(FeedbackRule, id=rule_id, workspace=workspace)
    rule.active = False
    rule.save(update_fields=["active", "updated_at"])
    messages.success(request, "Rule turned off. Producers no longer receive it.")
    return redirect("review:rules", workspace_id=workspace.id)
