"""The Founder Thoughts pages: the list, and one thought with its three pieces, its teleprompter, and its recording
(EXE-329).

A page reads the LinkedIn post, the tweet, and the video script of one idea together. The post and the tweet keep one
implementation: the post's text shows here and its page does the editing and the scheduling, and the tweet's own card
is embedded, with its editor, its Schedule controls, and its change requests. The script has its own editor, which
saves by itself.

Every view here has the sign-in, permission, and method checks of its neighbors in ``views.py``. Seeing a page needs
``create_posts``. Anything that changes a piece or queues work for the Mac needs ``approve_posts``, and an upload also
needs ``upload_media``.
"""

from __future__ import annotations

import contextlib

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.safestring import mark_safe
from django.views.decorators.http import require_GET, require_POST

from apps.composer.models import Idea, Post
from apps.members.decorators import membership_permissions, require_permission

from . import edits, ideas, services, thoughts
from .models import IdeaOutput, ThoughtScript
from .services import ReviewError
from .views import _scheduled_lines, _tweet_view, _workspace

OUT = IdeaOutput.Status
E = ThoughtScript.Edit

SCRIPT_ACTIONS = ("save", "change", "retry", "retry-edit")
PARTS = ("post", "tweet", "script", "recording")
PIECE_WORDS = {ideas.LINKEDIN: "LinkedIn post", ideas.TWEET: "tweet", ideas.SCRIPT: "video script"}


def _idea(workspace, idea_id) -> Idea:
    idea = get_object_or_404(
        Idea.objects.select_related("group", "workspace", "review_idea").prefetch_related(
            "outputs", "essays__piece_jobs"
        ),
        id=idea_id,
        workspace=workspace,
    )
    if ideas.pipeline_of(idea) != ideas.THOUGHT:
        raise Http404()
    return idea


def _thought_url(workspace, idea) -> str:
    return reverse("review:thought", kwargs={"workspace_id": workspace.id, "idea_id": idea.id})


# ---------------------------------------------------------------------------
# What the page reads
# ---------------------------------------------------------------------------


def _piece(idea, fmt: str) -> dict:
    """One piece's state, in plain words, from its output."""
    out = next((o for o in idea.outputs.all() if o.format == fmt), None)
    if out is None and fmt == ideas.LINKEDIN and idea.post_id:
        out = IdeaOutput(idea=idea, format=fmt, post_id=idea.post_id, status=OUT.WRITTEN)
    if out is None:
        return {"out": None, "status": "none", "label": "Not picked yet", "reason": ""}
    labels = {OUT.QUEUED: "Queued", OUT.WRITING: "Being written", OUT.WRITTEN: "Written", OUT.FAILED: "Not written"}
    return {
        "out": out,
        "status": out.status,
        "label": labels[out.status],
        "reason": (out.failure_reason or "the Mac gave no reason.") if out.status == OUT.FAILED else "",
        "failed_at_argument": out.failed_step == ideas.ARGUMENT,
    }


def _post_part(request, workspace, idea) -> dict:
    piece = _piece(idea, ideas.LINKEDIN)
    out = piece["out"]
    post = (out.post if out and out.post_id else None) or (idea.post if idea.post_id else None)
    view = {**piece, "post": None}
    if post is None:
        return view
    post = Post.objects.prefetch_related("platform_posts__social_account").get(id=post.id)
    pps = list(post.platform_posts.all())
    column = services.board_column([pp.status for pp in pps], services.open_revisions(post).count())
    view.update(
        post=post,
        text=edits.post_text(post, pps),
        state=services.BOARD_LABELS[column],
        column=column,
        scheduled_lines=_scheduled_lines(post, pps),
        url=reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": post.id}),
        # A post still being written has no platform versions yet.
        in_production=ideas.in_production(post),
    )
    return view


def _tweet_part(request, workspace, idea) -> dict:
    piece = _piece(idea, ideas.TWEET)
    out = piece["out"]
    view = {**piece, "card": ""}
    if out is not None and out.tweet_id:
        tweet = out.tweet
        context = {"workspace": workspace, "can_review": membership_permissions(request).get("approve_posts", False)}
        view["tweet"] = tweet
        view["card"] = mark_safe(  # noqa: S308 - the tweet card template escapes its own values
            render_to_string(
                "review/partials/tweet_card.html",
                {**context, **_tweet_view(tweet), "in_thought": True},
                request=request,
            )
        )
    return view


def _script_part(request, workspace, idea) -> dict:
    piece = _piece(idea, ideas.SCRIPT)
    script = thoughts.script_of(idea)
    can_review = membership_permissions(request).get("approve_posts", False)
    view = {
        **piece,
        "script": script,
        "can_review": can_review,
        "editable": bool(script and can_review and not script.change_request),
        "label_waits": piece["status"] == OUT.QUEUED,
    }
    if script is not None:
        view.update(
            spoken=thoughts.spoken_label(script.body),
            seconds=thoughts.spoken_seconds(script.body),
            words=thoughts.word_count(script.body),
            changed_by_owner=script.body != script.written_body,
            teleprompter_url=reverse(
                "review:thought_teleprompter", kwargs={"workspace_id": workspace.id, "idea_id": idea.id}
            ),
        )
    return view


def _recording_part(request, workspace, idea) -> dict:
    script = thoughts.script_of(idea)
    view = {"script": script, "can_review": membership_permissions(request).get("approve_posts", False)}
    if script is None:
        return view
    post = None
    if script.video_post_id:
        post = Post.objects.prefetch_related("platform_posts__social_account").get(id=script.video_post_id)
    pps = list(post.platform_posts.all()) if post else []
    view.update(
        edit=script.edit_status,
        edit_label=thoughts.edit_label(script),
        working=script.edit_status in (E.QUEUED, E.EDITING),
        video_post=post,
        video_url=reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": post.id}) if post else "",
        video_platforms=sorted({pp.social_account.get_platform_display() for pp in pps}),
        video_state=services.BOARD_LABELS[services.board_column([pp.status for pp in pps])] if post else "",
        video_scheduled_lines=_scheduled_lines(post, pps) if post else [],
        recording_url=reverse(
            "composer:media_stream", kwargs={"workspace_id": workspace.id, "asset_id": script.recording_id}
        )
        if script.recording_id
        else "",
        upload_url=reverse("review:thought_recording", kwargs={"workspace_id": workspace.id, "idea_id": idea.id}),
        max_upload_mb=_max_video_mb(),
    )
    return view


def _max_video_mb() -> int:
    from apps.media_library.validators import MAX_FILE_SIZES

    return int(MAX_FILE_SIZES["video"] // (1024 * 1024))


def _context(request, workspace, idea) -> dict:
    return {
        "workspace": workspace,
        "idea": idea,
        "can_review": membership_permissions(request).get("approve_posts", False),
        "thought_url": _thought_url(workspace, idea),
        "board_url": ideas.board_url(workspace.id, ideas.THOUGHT),
        "post_part": _post_part(request, workspace, idea),
        "tweet_part": _tweet_part(request, workspace, idea),
        "script_part": _script_part(request, workspace, idea),
        "recording_part": _recording_part(request, workspace, idea),
        "column": ideas.board_column(idea, ideas.THOUGHT),
        "produce": ideas.related_view(idea, ideas.THOUGHT),
        "here": request.get_full_path(),
    }


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------


@login_required
@require_permission("create_posts")
@require_GET
def thoughts_page(request, workspace_id):
    """The Review tab: every Founder Thought that was picked, with the state of each of its three pieces."""
    workspace = _workspace(request, workspace_id)
    rows = []
    for idea in (
        Idea.objects.filter(workspace=workspace, review_idea__pipeline=ideas.THOUGHT)
        .select_related("group", "review_idea")
        .prefetch_related("outputs", "essays__piece_jobs")
        .order_by("-updated_at")[:200]
    ):
        if not ideas.has_work(idea):
            continue
        script = thoughts.script_of(idea)
        rows.append(
            {
                "idea": idea,
                "url": _thought_url(workspace, idea),
                "column": ideas.board_column(idea, ideas.THOUGHT),
                "pieces": [{"word": ideas.FORMAT_LABELS[f], **_piece(idea, f)} for f in ideas.THOUGHT_FORMATS],
                "recording": thoughts.edit_label(script) if script else "",
            }
        )
    context = {
        "workspace": workspace,
        "rows": rows,
        "board_url": ideas.board_url(workspace.id, ideas.THOUGHT),
    }
    return render(request, "review/thoughts.html", context)


@login_required
@require_permission("create_posts")
@require_GET
def thought_page(request, workspace_id, idea_id):
    workspace = _workspace(request, workspace_id)
    idea = _idea(workspace, idea_id)
    return render(request, "review/thought.html", _context(request, workspace, idea))


@login_required
@require_permission("create_posts")
@require_GET
def thought_part(request, workspace_id, idea_id, part):
    """HTMX poll target for one part of the page while the Mac writes it or edits the video."""
    workspace = _workspace(request, workspace_id)
    if part not in PARTS:
        raise Http404()
    idea = _idea(workspace, idea_id)
    return render(request, f"review/partials/thought_{part}.html", _context(request, workspace, idea))


@login_required
@require_permission("create_posts")
@require_GET
def thought_teleprompter(request, workspace_id, idea_id):
    """The script in large type for reading to the camera: start and pause, speed, and mirror. It works on a phone."""
    workspace = _workspace(request, workspace_id)
    idea = _idea(workspace, idea_id)
    script = thoughts.script_of(idea)
    if script is None:
        raise Http404()
    context = {
        "workspace": workspace,
        "script": script,
        "thought_url": _thought_url(workspace, idea),
        "spoken": thoughts.spoken_label(script.body),
        "seconds": thoughts.spoken_seconds(script.body),
    }
    return render(request, "review/teleprompter.html", context)


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------


@login_required
@require_permission("approve_posts")
@require_POST
def thought_script_action(request, workspace_id, idea_id, action):
    """Save an edit, ask GPT for a change, write a piece again, or edit the recording again.

    A save from the editor comes in with ``X-Autosave: 1`` and answers with the words and the length only: the
    editor itself is never replaced. Every other action goes back to the thought's page with a message.
    """
    workspace = _workspace(request, workspace_id)
    if action not in SCRIPT_ACTIONS:
        raise Http404()
    idea = _idea(workspace, idea_id)
    script = thoughts.script_of(idea)
    back = _thought_url(workspace, idea)
    autosave = action == "save" and request.headers.get("X-Autosave") == "1"
    try:
        if action == "retry":
            fmt = request.POST.get("format", "")
            if fmt not in ideas.THOUGHT_FORMATS:
                raise ReviewError("Say which piece to write again: the LinkedIn post, the tweet, or the video script.")
            ideas.retry(idea, fmt, request.user, request.path)
            messages.success(request, f"Writing the {PIECE_WORDS[fmt]} again. The page updates when it is written.")
            return redirect(back)
        if script is None:
            raise ReviewError("The script isn't written yet.", status=404)
        if action == "save":
            script = thoughts.save_edit(script, request.user, body=request.POST.get("body", ""))
            if autosave:
                response = render(request, "review/partials/autosave_script.html", _autosave_context(script))
                response["X-Autosave"] = "saved"
                return response
            messages.success(request, "Saved.")
        elif action == "change":
            thoughts.request_change(script, request.POST.get("body", ""), request.user)
            messages.success(request, "GPT makes the change on your Mac. The script waits for you after it.")
        else:
            thoughts.retry_edit(script)
            messages.success(request, "Editing the recording again. The page updates when it is done.")
    except ReviewError as exc:
        if autosave or request.headers.get("HX-Request") == "true":
            return HttpResponse(str(exc), status=exc.status, content_type="text/plain; charset=utf-8")
        messages.error(request, str(exc))
    return redirect(back)


def _autosave_context(script) -> dict:
    return {
        "script": script,
        "spoken": thoughts.spoken_label(script.body),
        "edited": script.body != script.written_body,
    }


@login_required
@require_permission("approve_posts")
@require_POST
def thought_recording(request, workspace_id, idea_id):
    """Upload the owner's recording of the script. The Mac edits it into a vertical video.

    The file goes through the hub's media upload and storage: it needs ``upload_media`` as well, it is checked by its
    real type, and the storage quota applies. A file that isn't a video is refused and removed.
    """
    from apps.composer.views import _store_composer_upload, _UploadRejectedError

    workspace = _workspace(request, workspace_id)
    idea = _idea(workspace, idea_id)
    script = thoughts.script_of(idea)
    wants_json = request.headers.get("X-Requested-With") == "fetch"
    back = _thought_url(workspace, idea)

    def refuse(message, status=400):
        if wants_json:
            return JsonResponse({"error": message}, status=status)
        messages.error(request, message)
        return redirect(back)

    if script is None:
        return refuse("The script isn't written yet, so there is nothing to record.", 404)
    uploaded = request.FILES.get("recording") or request.FILES.get("file")
    if not uploaded:
        return refuse("Choose a video to upload.")
    try:
        asset = _store_composer_upload(request, workspace, uploaded)
    except _UploadRejectedError as exc:
        return refuse(str(exc), exc.status)
    try:
        thoughts.add_recording(script, asset, request.user)
    except ReviewError as exc:
        with contextlib.suppress(Exception):
            asset.delete()
        return refuse(str(exc), exc.status)
    if wants_json:
        return JsonResponse({"ok": True, "state": "Editing", "url": back})
    messages.success(request, "Recording uploaded. Your Mac edits it into a vertical video and the page updates.")
    return redirect(back)
