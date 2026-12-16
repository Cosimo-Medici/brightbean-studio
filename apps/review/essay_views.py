"""The Essays pages: the list, and one essay with its editor, preview, chat, and Schedule panel (EXE-282 phase 7).

Every form here posts and comes back to the essay's page with a message, so nothing depends on a script. The live
preview while the owner types and the Copy buttons are the only scripts: each sits in a ``<script>`` element with
the page's nonce, because the hosted hub blocks inline handlers.
"""

from __future__ import annotations

import datetime as dt
import uuid

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.members.decorators import membership_permissions, require_permission

from . import essay_arguments, essay_publishing, essays, markdown, posting_days
from .models import Essay, EssayArgument, EssayPublishJob, Tweet
from .services import ReviewError
from .views import _picked_time, _picker_values, _workspace

ESSAY_ACTIONS = ("save", "schedule", "unschedule", "change", "published", "retry", "dismiss", "medium", "piece")


def _essay(workspace, essay_id) -> Essay:
    return get_object_or_404(
        Essay.objects.select_related("workspace", "idea", "cartoon", "intro_post", "intro_tweet"),
        id=essay_id,
        workspace=workspace,
    )


def _essay_url(essay: Essay) -> str:
    return essays.url_for(essay)


def _sources(essay: Essay) -> list[dict]:
    """The sources the Mac sent, with only http and https addresses."""
    rows = []
    for s in (essay.context or {}).get("sources") or []:
        if not isinstance(s, dict):
            continue
        url = str(s.get("url") or "")
        if not url.startswith(("https://", "http://")):
            continue
        rows.append(
            {"name": str(s.get("name") or s.get("title") or url), "url": url, "quote": str(s.get("quote") or "")}
        )
    return rows


def _argument(essay: Essay) -> dict:
    """The argument as the essay page shows it: the claim, the facts with their quotes, and the opposing view."""
    arg = (essay.context or {}).get("argument")
    if not isinstance(arg, dict):
        return {}

    def url(value):
        value = str(value or "")
        return value if value.startswith(("https://", "http://")) else ""

    facts = [
        {"fact": str(f.get("fact") or ""), "quote": str(f.get("quote") or ""), "url": url(f.get("url"))}
        for f in arg.get("facts") or []
        if isinstance(f, dict)
    ]
    opposing = arg.get("opposing") if isinstance(arg.get("opposing"), dict) else {}
    common = arg.get("common_take")
    return {
        "claim": str(arg.get("claim") or ""),
        "point_of_view": str(arg.get("point_of_view") or ""),
        "common_take": str(common.get("text") if isinstance(common, dict) else common or ""),
        "facts": facts,
        "opposing": {
            "who": str(opposing.get("who") or ""),
            "quote": str(opposing.get("quote") or ""),
            "url": url(opposing.get("url")),
        }
        if opposing
        else {},
    }


def _schedule_panel(essay: Essay, now: dt.datetime) -> dict:
    """The essay's Schedule panel: the next open Wednesday in one click, or a day and time in New York."""
    slot = essays.default_slot(essay, now)
    notes = []
    if slot is not None:
        notes.append(
            posting_days.sentence(f"The next open Wednesday is {posting_days.when_label(slot)}, New York time")
        )
        notes.append("One essay goes out a Wednesday.")
    else:
        notes.append("No Wednesday in the next year is open. Pick a day and time.")
    return {
        "notes": notes,
        "default_button": f"Schedule for {posting_days.day_label(slot)} at 8:00 a.m." if slot else "",
        "open": False,
        "taken": "",
        **_picker_values(essay.scheduled_at if essay.status == Essay.Status.SCHEDULED else slot),
    }


def _post_state(pps) -> str:
    """The introduction post's state once the essay has its address."""
    statuses = {pp.status for pp in pps}
    scheduled = sorted(pp.scheduled_at for pp in pps if pp.status == "scheduled" and pp.scheduled_at)
    if scheduled:
        return f"Scheduled for {posting_days.when_label(scheduled[0])}"
    if "published" in statuses:
        return "Posted"
    if "publishing" in statuses:
        return "Posting"
    if "failed" in statuses:
        return "Not posted"
    return essays.NOT_SCHEDULED


def _tweet_state(tweet: Tweet) -> str:
    """The introduction tweet's state once the essay has its address."""
    if tweet.status == Tweet.Status.SCHEDULED and tweet.scheduled_at:
        return f"Scheduled for {posting_days.when_label(tweet.scheduled_at)}"
    if tweet.status == Tweet.Status.REVIEW:
        return essays.NOT_SCHEDULED
    return tweet.get_status_display()


def essay_piece_written(essay: Essay, which: str) -> bool:
    return bool(essay.intro_post_id if which == "post" else essay.intro_tweet_id)


def _intro_rows(essay: Essay, now: dt.datetime) -> list[dict]:
    """The LinkedIn post and the tweet that introduce the essay, each with its link and its state.

    Before the essay has its address a piece is "Not scheduled" or "Scheduled: waits for the essay's address".
    After it, the piece's own state: "Scheduled for <time>", "Posted", or "Not scheduled". Each piece is
    scheduled on its own page: publishing the essay approves neither.
    """
    rows = []
    held = essays.held(essay)
    pieces = []
    if essay.intro_post_id:
        pps = list(essay.intro_post.platform_posts.all())
        url = reverse("review:item", kwargs={"workspace_id": essay.workspace_id, "post_id": essay.intro_post_id})
        gone = bool(pps) and all(pp.status == "rejected" for pp in pps)
        pieces.append(("post", "LinkedIn post", "Open the LinkedIn post", url, _post_state(pps), gone))
    if essay.intro_tweet_id:
        tweet = essay.intro_tweet
        url = reverse("review:tweets", kwargs={"workspace_id": essay.workspace_id}) + f"#tweet-{tweet.id}"
        gone = tweet.status == Tweet.Status.DISCARDED
        pieces.append(("tweet", "Tweet", "Open the tweet", url, _tweet_state(tweet), gone))
    for which, label, link, url, after, gone in pieces:
        detail = ""
        if gone:
            state = "Discarded"
        elif not held:
            state = after
        elif essays.intro_scheduled(essay, which):
            state, detail = essays.SCHEDULED_HELD, essays.intro_when(essay, which, now)
        else:
            state = essays.NOT_SCHEDULED
            detail = posting_days.sentence(
                f"It posts nothing until you press Schedule on its page. Its default time is "
                f"{essays.DEFAULT_WORDS[which]}"
            )
        rows.append(
            {
                "which": which,
                "label": label,
                "link": link,
                "url": url,
                "state": state,
                "detail": detail,
                "early": bool(held and essays.intro_scheduled(essay, which) and essays.intro_early(essay, which)),
            }
        )
    # A piece the owner asked for and the Mac is writing, or couldn't write: "Tweet: not written. <reason>", with
    # Try again (EXE-282). A piece never asked for shows nothing here: Produce offers it (EXE-328).
    for which in essays.PIECES:
        line = essays.missing_line(essay, which)
        if not line and essays.open_piece_job(essay, which) is not None and not essay_piece_written(essay, which):
            line = "being written. Your Mac writes it from the essay's folder, and the chat says when it's ready."
        if line:
            rows.append(
                {
                    "which": which,
                    "label": "LinkedIn post" if which == "post" else "Tweet",
                    "missing": line,
                    "retry": essays.open_piece_job(essay, which) is None and essay.status != Essay.Status.DISCARDED,
                }
            )
    return rows


def handoff_view(essay: Essay) -> dict:
    """The paste-ready view: the essay as rich text and as Markdown, the cartoon, and the "Published at" form."""
    return {
        "essay": essay,
        "html": markdown.render(essay.body),
        "markdown": f"# {essay.title}\n\n_{essay.subtitle}_\n\n{essay.body}" if essay.subtitle else essay.body,
        "cartoon_url": essay.cartoon.file.url if essay.cartoon_id and essay.cartoon.file else "",
        "cartoon_download": reverse(
            "review:essay_cartoon", kwargs={"workspace_id": essay.workspace_id, "essay_id": essay.id}
        )
        if essay.cartoon_id
        else "",
        "action_url": reverse(
            "review:essay_action",
            kwargs={"workspace_id": essay.workspace_id, "essay_id": essay.id, "action": "published"},
        ),
        "page_url": _essay_url(essay),
        "when": posting_days.when_label(essays.publish_time(essay)) if essays.publish_time(essay) else "",
    }


def ready_views(workspace) -> list[dict]:
    """Each essay whose time has come and has no address yet, as the Scheduled page shows it. An essay Substack
    holds shows none while the Mac checks its public page, so it isn't published twice (phase 8)."""
    now = timezone.now()
    rows = Essay.objects.filter(
        workspace=workspace, status=Essay.Status.SCHEDULED, scheduled_at__lte=now
    ).select_related("cartoon")
    return [handoff_view(e) for e in rows.order_by("scheduled_at") if not essay_publishing.on_substack(e, now)]


def alert_views(workspace, essay: Essay | None = None) -> list[dict]:
    """The Substack and Medium alerts, as the Scheduled page and the essay's page show them (phase 8)."""
    return [essay_publishing.alert_view(a, workspace) for a in essay_publishing.alerts(workspace, essay=essay)]


def essay_context(request, workspace, essay: Essay) -> dict:
    now = timezone.now()
    st = essays.state(essay, now)
    can_review = membership_permissions(request).get("approve_posts", False)
    editable = st in ("review", "scheduled", "ready")
    return {
        "workspace": workspace,
        "e": essay,
        "state": st,
        "state_label": essays.STATE_LABELS[st],
        "can_review": can_review,
        "editable": bool(can_review and editable),
        "preview": markdown.render(essay.body),
        "words": f"{len(markdown.plain_words(essay.body)):,}",
        "word_rule": essays.WORD_RULE,
        "check": essays.check_state(essay),
        "edited": (essay.title, essay.subtitle, essay.body)
        != (essay.written_title, essay.written_subtitle, essay.written_body),
        "panel": _schedule_panel(essay, now) if can_review else {},
        "scheduled_label": posting_days.sentence(f"Scheduled for {posting_days.when_label(essay.scheduled_at)}")
        if essay.status == Essay.Status.SCHEDULED and essay.scheduled_at
        else "",
        "intro": _intro_rows(essay, now),
        # "Produce LinkedIn post" and "Produce tweet": the pieces never asked for. They stay after scheduling.
        "produce": essays.produce_options(essay) if can_review and essay.status != Essay.Status.DISCARDED else [],
        "held": essays.held(essay),
        "handoff": handoff_view(essay) if st in ("ready", "published") else None,
        # Phase 8: Substack and Medium. The paste-ready view stays on the page in every other state, folded, as the
        # fallback when the Mac can't publish it.
        "substack": essay_publishing.substack_status(essay, now),
        "medium": essay_publishing.medium_status(essay, now),
        "publishing_alerts": alert_views(workspace, essay),
        "fallback": handoff_view(essay) if st in ("scheduled", "publishing", "review") else None,
        "sources": _sources(essay),
        "argument": _argument(essay),
        "idea": essay.idea,
        # The argument the owner approved before the essay was written, folded (8 December 2026).
        "approved": _approved_view(essay),
    }


def _approved_view(essay: Essay) -> dict | None:
    arg = essay_arguments.of_essay(essay)
    if arg is None or not arg.text:
        return None
    return {
        "html": markdown.render(arg.text),
        "url": essay_arguments.url_for(arg),
        "approved_at": arg.approved_at,
    }


@login_required
@require_permission("create_posts")
@require_GET
def essays_page(request, workspace_id):
    """Every essay: being written, ready for review, scheduled, and published."""
    workspace = _workspace(request, workspace_id)
    now = timezone.now()
    rows = essays.listing(workspace)
    # Each essay before it is written: its argument being drafted, waiting for the owner, or approved.
    writing = [
        {
            "arg": arg,
            "title": arg.idea.title,
            "url": essay_arguments.url_for(arg),
            "state": essay_arguments.state(arg),
            "state_label": essay_arguments.STATE_LABELS[essay_arguments.state(arg)],
        }
        for arg in essay_arguments.listing(workspace)
    ]
    groups = [
        ("review", "Ready for review", [e for e in rows if e.status == Essay.Status.REVIEW]),
        ("scheduled", "Scheduled", [e for e in rows if e.status == Essay.Status.SCHEDULED]),
        ("published", "Published", [e for e in rows if e.status == Essay.Status.PUBLISHED]),
    ]
    context = {
        "workspace": workspace,
        "writing": writing,
        "groups": [
            {
                "key": key,
                "title": title,
                "rows": [
                    {
                        "e": e,
                        "url": _essay_url(e),
                        "state": essays.state(e, now),
                        "state_label": essays.STATE_LABELS[essays.state(e, now)],
                        "when": posting_days.when_label(
                            e.published_at if e.status == Essay.Status.PUBLISHED else e.scheduled_at
                        )
                        if (e.published_at if e.status == Essay.Status.PUBLISHED else e.scheduled_at)
                        else "",
                    }
                    for e in items
                ],
            }
            for key, title, items in groups
        ],
    }
    return render(request, "review/essays.html", context)


@login_required
@require_permission("create_posts")
@require_GET
def essay_page(request, workspace_id, essay_id):
    workspace = _workspace(request, workspace_id)
    essay = _essay(workspace, essay_id)
    return render(request, "review/essay.html", essay_context(request, workspace, essay))


@login_required
@require_permission("create_posts")
@require_POST
def essay_preview(request, workspace_id, essay_id):
    """The Markdown the owner is typing, rendered and sanitized, for the preview beside the editor."""
    workspace = _workspace(request, workspace_id)
    _essay(workspace, essay_id)
    body = str(request.POST.get("body") or "")[: essays.MAX_BODY_CHARS]
    context = {
        "title": " ".join(str(request.POST.get("title") or "").split())[:300],
        "subtitle": " ".join(str(request.POST.get("subtitle") or "").split())[:300],
        "preview": markdown.render(body),
        "words": f"{len(markdown.plain_words(body)):,}",
        "word_rule": essays.WORD_RULE,
    }
    return render(request, "review/partials/essay_preview_body.html", context)


@login_required
@require_permission("approve_posts")
@require_POST
def essay_action(request, workspace_id, essay_id, action):
    """Save an edit, schedule, unschedule, ask GPT for a change, or save the published address. Comes back to
    the essay's page with a message. The introduction pieces are scheduled on their own pages."""
    workspace = _workspace(request, workspace_id)
    if action not in ESSAY_ACTIONS:
        raise Http404()
    essay = _essay(workspace, essay_id)
    back = _essay_url(essay)
    autosave = action == "save" and request.headers.get("X-Autosave") == "1"
    try:
        if action == "save":
            essay, check = essays.save_edit(
                essay,
                request.user,
                title=request.POST.get("title", ""),
                subtitle=request.POST.get("subtitle", ""),
                body=request.POST.get("body", ""),
            )
            if autosave:
                # The editor stays as it is. The answer carries the check label and the "Edited by you" chip only.
                response = render(
                    request,
                    "review/partials/autosave_essay.html",
                    {
                        "check": essays.check_state(essay),
                        "edited": (essay.title, essay.subtitle, essay.body)
                        != (essay.written_title, essay.written_subtitle, essay.written_body),
                    },
                )
                response["X-Autosave"] = "saved"
                return response
            if check is None:
                messages.info(request, "Nothing changed.")
            elif essay.status == Essay.Status.SCHEDULED:
                messages.success(
                    request, f"Saved. It stays scheduled for {posting_days.when_label(essay.scheduled_at)}"
                )
            else:
                messages.success(request, "Saved.")
        elif action == "schedule":
            at = _picked_time(request.POST) if request.POST.get("when") == "pick" else None
            essay = essays.schedule(essay, request.user, at=at)
            messages.success(
                request, posting_days.sentence(f"Scheduled for {posting_days.when_label(essay.scheduled_at)}")
            )
        elif action == "unschedule":
            essays.unschedule(essay)
            messages.success(request, "Back in review with no time. Its Wednesday is open for another essay.")
        elif action == "change":
            essays.request_change(essay, request.POST.get("body", ""), request.user)
            messages.success(request, "GPT makes the change on your Mac. The essay waits for review after it.")
        elif action in ("retry", "dismiss"):
            try:
                job_id = uuid.UUID(request.POST.get("job", ""))
            except ValueError:
                job_id = None
            job = EssayPublishJob.objects.filter(id=job_id, essay=essay).first() if job_id else None
            if job is None:
                raise ReviewError("That alert isn't on this essay.", status=404)
            if action == "retry":
                essay_publishing.retry(job, request.user)
                messages.success(request, "Your Mac tries again within a minute when it's on.")
            else:
                essay_publishing.dismiss(job)
                messages.info(request, "Dismissed.")
            if request.POST.get("next") == "calendar":
                back = reverse("calendar:calendar", kwargs={"workspace_id": workspace.id})
        elif action == "piece":
            # Try again on a piece the Mac couldn't write: the Mac writes only that piece (EXE-282).
            piece = request.POST.get("piece", "")
            asked = bool(essays.missing_reason(essay, piece))
            essays.retry_piece(essay, piece, request.user)
            word = essays.PIECE_WORDS.get(piece, piece)
            messages.success(
                request,
                f"Your Mac writes the {word} {'again ' if asked else ''}within a minute when it's on. "
                "It reuses the essay and its cartoon, and nothing is scheduled.",
            )
        elif action == "medium":
            on = request.POST.get("on") == "1"
            messages.success(request, essay_publishing.set_medium(essay, on, user=request.user))
        elif action == "published":
            _essay_done, outcomes = essays.published(
                essay,
                request.user,
                substack_url=request.POST.get("substack_url", ""),
                medium_url=request.POST.get("medium_url", ""),
            )
            messages.success(request, "Published. " + " ".join(outcomes))
            if request.POST.get("next") == "calendar":
                back = reverse("calendar:calendar", kwargs={"workspace_id": workspace.id})
    except ReviewError as exc:
        if autosave:
            return HttpResponse(str(exc), status=exc.status, content_type="text/plain; charset=utf-8")
        messages.error(request, str(exc))
    return redirect(back)


@login_required
@require_permission("create_posts")
@require_GET
def essay_cartoon(request, workspace_id, essay_id):
    """The essay's cartoon as a file to download, named for the essay."""
    workspace = _workspace(request, workspace_id)
    essay = _essay(workspace, essay_id)
    if not essay.cartoon_id or not essay.cartoon.file:
        raise Http404()
    try:
        with essay.cartoon.file.open("rb") as handle:
            data = handle.read()
    except OSError as exc:
        raise Http404("The cartoon file isn't in storage.") from exc
    name = (essay.cartoon.filename or essay.cartoon.file.name.rsplit("/", 1)[-1] or "cartoon.png").replace('"', "")
    response = HttpResponse(data, content_type=essay.cartoon.mime_type or "image/png")
    response["Content-Disposition"] = f'attachment; filename="{name}"'
    return response


# ---------------------------------------------------------------------------
# An essay's argument: drafted by GPT, edited or changed, approved before the essay is written (8 December 2026)
# ---------------------------------------------------------------------------

ARGUMENT_ACTIONS = ("save", "change", "approve", "restore", "retry")


def _essay_argument(workspace, argument_id) -> EssayArgument:
    return get_object_or_404(
        EssayArgument.objects.select_related("workspace", "idea", "output__essay"),
        id=argument_id,
        workspace=workspace,
    )


def argument_context(request, workspace, arg: EssayArgument) -> dict:
    st = essay_arguments.state(arg)
    can_review = membership_permissions(request).get("approve_posts", False)
    essay = arg.output.essay if arg.output.essay_id else None
    return {
        "workspace": workspace,
        "arg": arg,
        "state": st,
        "state_label": essay_arguments.STATE_LABELS[st],
        "can_review": can_review,
        "editable": bool(can_review and arg.status == EssayArgument.Status.READY),
        "drafting_now": essay_arguments.claimed(arg),
        "preview": markdown.render(arg.text),
        "check": essay_arguments.check_state(arg),
        "edited": bool(arg.drafted_text) and arg.text != arg.drafted_text,
        "versions": _version_rows(arg),
        "sources": _argument_sources(arg),
        "essay": essay,
        "essay_url": essays.url_for(essay) if essay else "",
        "idea": arg.idea,
    }


def _version_rows(arg: EssayArgument) -> list[dict]:
    versions = arg.versions.select_related("created_by").order_by("-number")
    return [{"v": v, "label": v.get_source_display(), "current": v.text == arg.text} for v in versions]


def _argument_sources(arg: EssayArgument) -> list[dict]:
    rows = []
    for s in (arg.context or {}).get("sources") or []:
        if not isinstance(s, dict):
            continue
        url = str(s.get("url") or "")
        if url.startswith(("https://", "http://")):
            rows.append({"name": str(s.get("name") or url), "url": url, "quote": str(s.get("quote") or "")})
    return rows


@login_required
@require_permission("create_posts")
@require_GET
def argument_page(request, workspace_id, argument_id):
    workspace = _workspace(request, workspace_id)
    arg = _essay_argument(workspace, argument_id)
    return render(request, "review/essay_argument.html", argument_context(request, workspace, arg))


@login_required
@require_permission("create_posts")
@require_POST
def argument_preview(request, workspace_id, argument_id):
    """The argument the owner is typing, rendered and sanitized, for the preview beside the editor."""
    workspace = _workspace(request, workspace_id)
    _essay_argument(workspace, argument_id)
    text = str(request.POST.get("text") or "")[: essay_arguments.MAX_TEXT_CHARS]
    return render(request, "review/partials/argument_preview.html", {"preview": markdown.render(text)})


@login_required
@require_permission("approve_posts")
@require_POST
def argument_action(request, workspace_id, argument_id, action):
    """Save an edit, ask GPT for a change, approve, restore a version, or draft a failed argument again. Comes back
    to the argument's page with a message."""
    workspace = _workspace(request, workspace_id)
    if action not in ARGUMENT_ACTIONS:
        raise Http404()
    arg = _essay_argument(workspace, argument_id)
    back = essay_arguments.url_for(arg)
    autosave = action == "save" and request.headers.get("X-Autosave") == "1"
    try:
        if action == "save":
            arg, version = essay_arguments.save_edit(arg, request.user, request.POST.get("text", ""))
            if autosave:
                # The editor stays as it is. The answer carries the check label, the chip, and the version list.
                response = render(
                    request,
                    "review/partials/autosave_argument.html",
                    {
                        "workspace": workspace,
                        "arg": arg,
                        "editable": True,
                        "check": essay_arguments.check_state(arg),
                        "edited": bool(arg.drafted_text) and arg.text != arg.drafted_text,
                        "versions": _version_rows(arg),
                    },
                )
                response["X-Autosave"] = "saved"
                return response
            if version is None:
                messages.info(request, "Nothing changed.")
            else:
                messages.success(request, "Saved.")
        elif action == "change":
            essay_arguments.request_change(arg, request.POST.get("body", ""), request.user)
            messages.success(request, "GPT makes the change on your Mac. The argument waits for you after it.")
        elif action == "approve":
            essay_arguments.approve(arg, request.user)
            messages.success(
                request,
                "Approved. Your Mac writes the essay from this argument within a minute when it's on. "
                "Nothing is scheduled.",
            )
        elif action == "restore":
            try:
                version_id = uuid.UUID(request.POST.get("version", ""))
            except ValueError:
                raise ReviewError("That version isn't on this argument.", status=404) from None
            essay_arguments.restore(arg, version_id, request.user)
            messages.success(request, "Restored. It's the present text, saved as a new version.")
        elif action == "retry":
            essay_arguments.retry(arg, request.user, back)
            messages.success(request, "Your Mac drafts the argument again within a minute when it's on.")
    except ReviewError as exc:
        if autosave:
            return HttpResponse(str(exc), status=exc.status, content_type="text/plain; charset=utf-8")
        messages.error(request, str(exc))
    return redirect(back)
