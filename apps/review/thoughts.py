"""Founder Thoughts: one idea, three pieces (EXE-329).

A Founder Thought is an idea with its own pipeline, ``thought``. Picking one queues a LinkedIn post, a tweet, and a
video script, all written from one shared research and argument on the Mac (``ideas.start_writing``). The post and
the tweet are ordinary items in the LinkedIn posts and Tweets Review tabs. This module holds what is new: the
script, the owner's recording, and the edited video.

The script, in this order:

* The Mac claims the script as a ``write`` job (a claim that sends ``scripts: true``), and sends it with
  ``POST /outputs/{id}/script`` (``script_written``).
* The owner edits the words in place (``save_edit``), asks for a change (``request_change``, claimed as the job kind
  ``script``), reads them from the teleprompter, and films them.
* He uploads the recording (``add_recording``). That queues an edit job, claimed as the job kind ``video``
  (``claim_video``), in the shape of the Show board's ``produce`` job. The Mac downloads the recording from
  ``GET /thought-scripts/{id}/recording`` and edits it into a vertical video.
* The Mac returns the video through the hub's video submission, ``POST /items``, with the source ID
  ``thought-video:<script id>`` (``video_submitted``). The video is a ``composer.Post`` he reviews and schedules to
  TikTok, YouTube Shorts, and Instagram with the same controls as any other video. If the edit fails, the Mac says
  why (``video_failed``) and the page offers Try again.

Nothing here waits on the video: the post and the tweet never do. Nothing posts until the owner presses Schedule on
a piece.
"""

from __future__ import annotations

import datetime as dt
import uuid

from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import Post

from . import chat
from .models import IdeaOutput, ThoughtScript
from .services import ReviewError

S = ThoughtScript.Status
E = ThoughtScript.Edit

WORDS_PER_MINUTE = 150
MAX_BODY_CHARS = 60000
MAX_TITLE_CHARS = 300
MAX_HOOK_CHARS = 2000
MAX_NOTES = 80
MAX_NOTE_CHARS = 400
MAX_CHANGE_CHARS = 4000
MAX_REASON_CHARS = 1000
CLAIM_SECONDS = 60 * 60
MAX_CLAIM_SECONDS = 2 * 60 * 60
VIDEO_CLAIM_SECONDS = 2 * 60 * 60
MAX_VIDEO_CLAIM_SECONDS = 6 * 60 * 60
VIDEO_SOURCE_PREFIX = "thought-video:"


# ---------------------------------------------------------------------------
# Words and time
# ---------------------------------------------------------------------------


def word_count(text: str) -> int:
    return len(str(text or "").split())


def spoken_seconds(text: str) -> int:
    """How long the words take to say, at 150 words a minute, to the nearest second."""
    return round(word_count(text) * 60 / WORDS_PER_MINUTE)


def clock(seconds: int) -> str:
    seconds = max(int(seconds or 0), 0)
    return f"{seconds // 60}:{seconds % 60:02d}"


def spoken_label(text: str) -> str:
    """ "0:42 spoken, 105 words at 150 words a minute"."""
    words = word_count(text)
    return f"{clock(spoken_seconds(text))} spoken, {words:,} {'word' if words == 1 else 'words'} at {WORDS_PER_MINUTE} words a minute"


# ---------------------------------------------------------------------------
# Cleaning what the Mac sends
# ---------------------------------------------------------------------------


def _one_line(value, what: str, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        raise ReviewError(f"The script's {what} is longer than {limit:,} characters.")
    return text


def _text(value, what: str, limit: int) -> str:
    text = "\n".join(line.rstrip() for line in str(value or "").replace("\r\n", "\n").strip().split("\n"))
    if len(text) > limit:
        raise ReviewError(f"The script's {what} is longer than {limit:,} characters.")
    return text


def _notes(value) -> list[str]:
    if value in (None, ""):
        return []
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise ReviewError("Send the on-screen notes as a list of short lines.")
    notes = [" ".join(str(v).split())[:MAX_NOTE_CHARS] for v in value if str(v).strip()]
    return notes[:MAX_NOTES]


def _sources(value) -> list[dict]:
    rows = []
    for row in value or []:
        if isinstance(row, str):
            row = {"url": row}
        if not isinstance(row, dict):
            continue
        url = str(row.get("url") or "").strip()
        label = " ".join(str(row.get("label") or "").split())[:200]
        if url.startswith(("https://", "http://")) or label:
            rows.append({"label": label, "url": url if url.startswith(("https://", "http://")) else ""})
    return rows[:40]


# ---------------------------------------------------------------------------
# The script the Mac wrote
# ---------------------------------------------------------------------------


def script_written(workspace, output_id, claim_token, data: dict, written_from: str | None = None) -> IdeaOutput:
    """Put the script the Mac wrote from a Founder Thought on its page, and mark the output written.

    *data* holds ``script``: ``title``, ``hook``, ``body`` (the complete words he reads, the hook included),
    optional ``on_screen`` (notes for text on screen), ``estimated_seconds``, ``sources`` (``{label, url}``), and
    ``context``. A repeat of the same call returns the same output. A thought discarded while its script was written
    gets no script.
    """
    from . import ideas

    if not isinstance(data, dict):
        raise ReviewError("Send the script as an object with its title, hook, and body.")
    title = _one_line(data.get("title"), "title", MAX_TITLE_CHARS)
    body = _text(data.get("body"), "body", MAX_BODY_CHARS)
    if not title:
        raise ReviewError("The script has no title.")
    if not body:
        raise ReviewError("The script has no words to read. Send them in body.")
    hook = _text(data.get("hook"), "hook", MAX_HOOK_CHARS)
    estimated = data.get("estimated_seconds")
    if estimated is not None:
        try:
            estimated = max(int(estimated), 0)
        except (TypeError, ValueError):
            raise ReviewError("Send estimated_seconds as a whole number of seconds.") from None
    context = data.get("context") if isinstance(data.get("context"), dict) else {}
    with transaction.atomic():
        out = ideas._claimed_output(workspace, output_id, claim_token)
        if out.format != ideas.SCRIPT:
            raise ReviewError("That output isn't a video script.", status=409)
        if out.status == ideas.OUT.WRITTEN:
            return out
        idea = out.idea
        if ideas.column_of(idea) == ideas.DISCARDED and ideas.pipeline_of(idea) == ideas.THOUGHT:
            out.delete()
            raise ReviewError("The idea was discarded while its script was written, so the script wasn't added.", 409)
        script = ThoughtScript.objects.select_for_update().filter(
            workspace=workspace, idea=idea
        ).first() or ThoughtScript(workspace=workspace, idea=idea, source_id=f"idea:{idea.id}:script")
        script.title, script.hook = title, hook
        script.body = script.written_body = body
        script.on_screen = _notes(data.get("on_screen"))
        script.estimated_seconds = estimated
        script.sources = _sources(data.get("sources"))
        script.context = context
        script.status = S.REVIEW
        script.save()
        out.status, out.failure_reason = ideas.OUT.WRITTEN, ""
        out.completed_at = timezone.now()
        out.written_from = ideas._written_from(written_from)
        out.save(update_fields=["status", "failure_reason", "completed_at", "written_from", "updated_at"])
    ideas.settle(idea)
    chat.agent_message(
        workspace, f'The video script from the idea "{idea.title}" is ready to read and film.', changed=True
    )
    return out


def script_of(idea) -> ThoughtScript | None:
    return ThoughtScript.objects.filter(idea_id=idea.id).exclude(status=S.DISCARDED).first()


# ---------------------------------------------------------------------------
# The owner's edit and the change he asks for
# ---------------------------------------------------------------------------


def _locked(script: ThoughtScript) -> ThoughtScript:
    return ThoughtScript.objects.select_for_update().get(id=script.id)


def _editable(script: ThoughtScript) -> None:
    if script.status == S.DISCARDED:
        raise ReviewError("This script is discarded, so it can't change.", status=409)
    if script.change_request:
        raise ReviewError("GPT is changing this script. Edit it after the change arrives.", status=409)


def save_edit(script: ThoughtScript, user, *, body: str) -> ThoughtScript:
    """Save the owner's direct edit of the words he reads. An edit that changes nothing saves nothing."""
    body = _text(body, "body", MAX_BODY_CHARS)
    if not body:
        raise ReviewError("The script is empty. Write the words before saving.")
    with transaction.atomic():
        script = _locked(script)
        _editable(script)
        if script.body == body:
            return script
        script.body = body
        script.save(update_fields=["body", "updated_at"])
    return script


def request_change(script: ThoughtScript, body: str, user=None) -> ThoughtScript:
    """Send a change to GPT on the Mac. The Mac claims it as the job kind ``script``."""
    body = " ".join(str(body or "").split())
    if not body:
        raise ReviewError("Say what to change.")
    if len(body) > MAX_CHANGE_CHARS:
        raise ReviewError(f"Keep the change under {MAX_CHANGE_CHARS:,} characters.")
    with transaction.atomic():
        script = _locked(script)
        if script.status == S.DISCARDED:
            raise ReviewError("This script is discarded, so it can't change.", status=409)
        if script.change_request:
            raise ReviewError("GPT is already changing this script. Ask for the next change after it arrives.", 409)
        script.change_request, script.change_note = body, ""
        script.claim_token = script.claim_expires_at = None
        script.save(update_fields=["change_request", "change_note", "claim_token", "claim_expires_at", "updated_at"])
    return script


def claim_change(workspace, claim_seconds=None) -> ThoughtScript | None:
    """Claim the oldest script with a change waiting, or one whose claim ran out."""
    seconds = max(5 * 60, min(int(claim_seconds or CLAIM_SECONDS), MAX_CLAIM_SECONDS))
    now = timezone.now()
    with transaction.atomic():
        script = (
            ThoughtScript.objects.select_for_update(skip_locked=True)
            .filter(workspace=workspace)
            .exclude(change_request="")
            .filter(Q(claim_token__isnull=True) | Q(claim_expires_at__lt=now))
            .order_by("updated_at", "id")
            .first()
        )
        if script is None:
            return None
        script.claim_token = uuid.uuid4()
        script.claim_expires_at = now + dt.timedelta(seconds=seconds)
        script.claim_count += 1
        script.save(update_fields=["claim_token", "claim_expires_at", "claim_count", "updated_at"])
    return script


def _claimed(workspace, script_id, claim_token) -> ThoughtScript:
    script = ThoughtScript.objects.select_for_update().filter(id=script_id, workspace=workspace).first()
    if script is None:
        raise ReviewError("That script isn't on the hub.", status=404)
    if script.claim_token is None or str(script.claim_token) != str(claim_token):
        raise ReviewError("This claim is no longer held.", status=409)
    return script


def changed(workspace, script_id, claim_token, *, title: str | None, hook: str | None, body: str, reply: str):
    """Store the script GPT changed, with its reply that says what changed."""
    reply = " ".join(str(reply or "").split())
    if not reply:
        raise ReviewError("Send a reply that says what changed.")
    body = _text(body, "body", MAX_BODY_CHARS)
    if not body:
        raise ReviewError("The changed script has no words to read.")
    with transaction.atomic():
        script = _claimed(workspace, script_id, claim_token)
        if title is not None:
            script.title = _one_line(title, "title", MAX_TITLE_CHARS) or script.title
        if hook is not None:
            script.hook = _text(hook, "hook", MAX_HOOK_CHARS)
        script.body = script.written_body = body
        script.change_request, script.change_reply, script.change_note = "", reply, ""
        script.claim_token = script.claim_expires_at = None
        script.save()
    chat.agent_message(workspace, f'The video script "{script.title}" is changed: {reply}', changed=True)
    return script


def change_failed(workspace, script_id, claim_token, reason: str) -> ThoughtScript:
    """Record why GPT's change wasn't made. The script keeps its text."""
    reason = " ".join(str(reason or "").split())[:MAX_REASON_CHARS]
    if not reason:
        raise ReviewError("Say in plain words why the change wasn't made.")
    with transaction.atomic():
        script = _claimed(workspace, script_id, claim_token)
        script.change_request, script.change_note = "", reason
        script.claim_token = script.claim_expires_at = None
        script.save(update_fields=["change_request", "change_note", "claim_token", "claim_expires_at", "updated_at"])
    chat.agent_message(workspace, f'The change to the video script "{script.title}" wasn\'t made: {reason}')
    return script


def change_job_body(script: ThoughtScript) -> dict:
    """What a claimed ``script`` job carries: the script with its claim and context, and the change asked for."""
    row = getattr(script.idea, "review_idea", None) if script.idea_id else None
    return {
        "script": {**payload(script), "claim_token": str(script.claim_token) if script.claim_token else None},
        "change": script.change_request,
        "topic_folder": (row.topic_folder or None) if row else None,
    }


# ---------------------------------------------------------------------------
# The recording and the edited video
# ---------------------------------------------------------------------------


def add_recording(script: ThoughtScript, asset, user=None) -> ThoughtScript:
    """Attach the owner's uploaded recording and queue the edit. A new recording replaces the last one."""
    if asset.media_type != "video":
        raise ReviewError("Upload a video file.")
    with transaction.atomic():
        script = _locked(script)
        if script.status == S.DISCARDED:
            raise ReviewError("This script is discarded, so it takes no recording.", status=409)
        script.recording = asset
        script.recorded_at = timezone.now()
        script.edit_status, script.edit_reason = E.QUEUED, ""
        script.edit_claim_token = script.edit_claim_expires_at = None
        script.save(
            update_fields=[
                "recording",
                "recorded_at",
                "edit_status",
                "edit_reason",
                "edit_claim_token",
                "edit_claim_expires_at",
                "updated_at",
            ]
        )
    return script


def retry_edit(script: ThoughtScript) -> ThoughtScript:
    """Queue the edit again for a recording the Mac couldn't edit."""
    with transaction.atomic():
        script = _locked(script)
        if script.edit_status != E.FAILED or not script.recording_id:
            raise ReviewError("Only a recording that wasn't edited can be edited again.", status=409)
        script.edit_status, script.edit_reason = E.QUEUED, ""
        script.edit_claim_token = script.edit_claim_expires_at = None
        script.save(
            update_fields=["edit_status", "edit_reason", "edit_claim_token", "edit_claim_expires_at", "updated_at"]
        )
    return script


def claim_video(workspace, claim_seconds=None) -> ThoughtScript | None:
    """Claim the oldest recording waiting for its edit, or one whose claim ran out."""
    seconds = max(60, min(int(claim_seconds or VIDEO_CLAIM_SECONDS), MAX_VIDEO_CLAIM_SECONDS))
    now = timezone.now()
    with transaction.atomic():
        script = (
            ThoughtScript.objects.select_for_update(skip_locked=True)
            .filter(workspace=workspace, recording__isnull=False)
            .filter(Q(edit_status=E.QUEUED) | Q(edit_status=E.EDITING, edit_claim_expires_at__lt=now))
            .order_by("recorded_at", "id")
            .first()
        )
        if script is None:
            return None
        script.edit_status = E.EDITING
        script.edit_claim_token = uuid.uuid4()
        script.edit_claim_expires_at = now + dt.timedelta(seconds=seconds)
        script.edit_claim_count += 1
        script.save(
            update_fields=["edit_status", "edit_claim_token", "edit_claim_expires_at", "edit_claim_count", "updated_at"]
        )
    return ThoughtScript.objects.select_related("recording", "idea").get(id=script.id)


def recording_path(script: ThoughtScript) -> str:
    """The API route the Mac downloads the recording from. It needs the Mac's API key."""
    return f"/api/v1/review/thought-scripts/{script.id}/recording"


def video_job_body(script: ThoughtScript) -> dict:
    """What a claimed ``video`` job carries, in the shape of the Show board's ``produce`` job: its ``kind``, its
    ``claim_token``, and the script. ``recording`` says how to download the file. ``submit`` names the source ID the
    Mac sends the finished video under, through the hub's video submission."""
    asset = script.recording
    return {
        "video": {
            "id": str(script.id),
            "kind": "produce",
            "claim_token": str(script.edit_claim_token) if script.edit_claim_token else None,
            "script": payload(script),
            "recording": {
                "filename": asset.filename if asset else "",
                "mime_type": (asset.mime_type if asset else "") or "",
                "size_bytes": asset.file_size if asset else None,
                "download_path": recording_path(script),
            },
            "submit": {"type": "video", "source_id": video_source_id(script)},
        }
    }


def video_source_id(script: ThoughtScript) -> str:
    return f"{VIDEO_SOURCE_PREFIX}{script.id}"


def video_failed(workspace, script_id, claim_token, reason: str) -> ThoughtScript:
    """The Mac couldn't edit the recording. The page shows the reason and offers Try again."""
    reason = " ".join(str(reason or "").split())[:MAX_REASON_CHARS]
    if not reason:
        raise ReviewError("Say in plain words why the recording wasn't edited.")
    with transaction.atomic():
        script = ThoughtScript.objects.select_for_update().filter(id=script_id, workspace=workspace).first()
        if script is None:
            raise ReviewError("That script isn't on the hub.", status=404)
        if (
            script.edit_status != E.EDITING
            or script.edit_claim_token is None
            or str(script.edit_claim_token) != str(claim_token)
        ):
            raise ReviewError("This claim is no longer held.", status=409)
        script.edit_status, script.edit_reason = E.FAILED, reason
        script.edit_claim_token = script.edit_claim_expires_at = None
        script.save(
            update_fields=["edit_status", "edit_reason", "edit_claim_token", "edit_claim_expires_at", "updated_at"]
        )
    chat.agent_message(workspace, f'The recording for "{script.title}" wasn\'t edited: {reason}')
    return script


def video_submitted(workspace, post: Post, source_id: str) -> ThoughtScript | None:
    """Call after the Mac submits an item. A source ID ``thought-video:<script id>`` is the edited video of that
    script: the script links the post and shows "Ready to review". Any other item is not a Founder Thought video."""
    if not str(source_id or "").startswith(VIDEO_SOURCE_PREFIX):
        return None
    try:
        script_id = uuid.UUID(source_id[len(VIDEO_SOURCE_PREFIX) :])
    except ValueError:
        return None
    with transaction.atomic():
        script = ThoughtScript.objects.select_for_update().filter(id=script_id, workspace=workspace).first()
        if script is None or not script.recording_id:
            return None
        script.video_post = post
        script.edit_status, script.edit_reason = E.DONE, ""
        script.edit_claim_token = script.edit_claim_expires_at = None
        script.save(
            update_fields=[
                "video_post",
                "edit_status",
                "edit_reason",
                "edit_claim_token",
                "edit_claim_expires_at",
                "updated_at",
            ]
        )
    chat.agent_message(workspace, f'The video for "{script.title}" is ready to review.', changed=True)
    return script


# ---------------------------------------------------------------------------
# What the API and the pages read
# ---------------------------------------------------------------------------

EDIT_LABELS = {
    E.NONE: "No recording",
    E.QUEUED: "Editing",
    E.EDITING: "Editing",
    E.DONE: "Ready to review",
    E.FAILED: "Not edited",
}


def edit_label(script: ThoughtScript) -> str:
    return EDIT_LABELS[script.edit_status]


def _iso(value):
    return value.isoformat() if value else None


def payload(script: ThoughtScript) -> dict:
    return {
        "id": str(script.id),
        "idea_id": str(script.idea_id) if script.idea_id else None,
        "title": script.title,
        "hook": script.hook,
        "body": script.body,
        "on_screen": script.on_screen or [],
        "estimated_seconds": script.estimated_seconds,
        "spoken_seconds": spoken_seconds(script.body),
        "words": word_count(script.body),
        "sources": script.sources or [],
        "context": script.context or {},
        "status": script.status,
        "change_request": script.change_request,
        "edit_status": script.edit_status,
        "edit_label": edit_label(script),
        "edit_reason": script.edit_reason,
        "has_recording": bool(script.recording_id),
        "video_post_id": str(script.video_post_id) if script.video_post_id else None,
        "created_at": _iso(script.created_at),
        "updated_at": _iso(script.updated_at),
    }


def url_for(idea) -> str:
    return reverse("review:thought", kwargs={"workspace_id": idea.workspace_id, "idea_id": idea.id})


def chat_listing(workspace) -> list[dict]:
    """The scripts for the chat, newest first, so "change the Founder Thought script about X" names one."""
    rows = ThoughtScript.objects.filter(workspace=workspace).exclude(status=S.DISCARDED).select_related("idea")
    return [
        {
            "id": str(s.id),
            "idea_id": str(s.idea_id) if s.idea_id else None,
            "title": s.title,
            "words": word_count(s.body),
            "spoken_seconds": spoken_seconds(s.body),
            "change_requested": bool(s.change_request),
            "recording": edit_label(s),
            "video_post_id": str(s.video_post_id) if s.video_post_id else None,
        }
        for s in rows.order_by("-created_at")[:40]
    ]
