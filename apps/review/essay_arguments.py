"""An essay's argument, which the owner approves before the essay is written (EXE-282, 8 December 2026).

An essay is written in two stages.

1. **The argument.** Picking an idea with Essay ticked queues its essay output and an ``EssayArgument``. The Mac
   claims the argument with the job kind ``argument`` (``action`` ``draft``) as soon as the idea is picked, on any
   day. GPT drafts it from the idea's research: the claim, the opening story, the points in order with the evidence
   for each and its source, the strongest counterargument and the answer to it, and the ending. The Mac checks each
   quote on its page and sends the text (``drafted``). The owner reads it on its own page under Essays. He edits the
   text in place, as he edits a post, or asks GPT for a change in its chat: the Mac claims that change as the kind
   ``argument`` with ``action`` ``revise``. Every draft, edit, and revision is a version he can restore.
2. **The essay.** Nothing is written until he presses "Approve argument". Then the essay output can be claimed as a
   ``write`` job, which carries the approved text, his edits included, as the essay's only brief.

A pick isn't approval, and approving the argument isn't approval to publish: the essay, its post, and its tweet
each post only after the owner presses Schedule on it. Posts and tweets that don't introduce an essay keep the
automatic shared argument of phase 6 (``ideas.argument_reported``).
"""

from __future__ import annotations

import datetime as dt
import json
import re
import uuid

from django.db import transaction
from django.db.models import Max, Q
from django.urls import reverse
from django.utils import timezone

from . import chat, posting_days
from .models import EssayArgument, EssayArgumentVersion, IdeaOutput
from .services import ReviewError

A = EssayArgument.Status
OUT = IdeaOutput.Status
V = EssayArgumentVersion.Source
MAX_TEXT_CHARS = 30000
MAX_CHANGE_CHARS = 4000
MAX_REASON_CHARS = 1000
# Drafting checks the sources and the quotes on their pages, which takes up to hours on the M1. A change is one
# GPT answer and its checks.
DRAFT_CLAIM_SECONDS = 4 * 60 * 60
REVISE_CLAIM_SECONDS = 60 * 60
# The step that failed when the draft wasn't made. The card's "Try again" drafts the argument again.
FAILED_STEP = "essay_argument"
# The sections the Mac writes, in the order the essay follows them. A direct edit that drops one gets a warning.
SECTIONS = ("The claim", "The opening", "The points", "The strongest counterargument", "The ending")

STATE_LABELS = {
    "drafting": "Argument being drafted",
    "ready": "Argument ready",
    "changing": "Being revised",
    "approved": "Argument approved, essay being written",
    "written": "Essay written",
    "essay_failed": "Essay not written",
    "failed": "Argument not drafted",
}


# ---------------------------------------------------------------------------
# States
# ---------------------------------------------------------------------------


def state(arg: EssayArgument) -> str:
    """``drafting``, ``ready``, ``changing``, ``approved`` (the essay is queued or being written), ``written``,
    ``essay_failed``, or ``failed``."""
    if arg.status != A.APPROVED:
        return arg.status
    status = arg.output.status
    if status == OUT.WRITTEN:
        return "written"
    if status == OUT.FAILED:
        return "essay_failed"
    return "approved"


def claimed(arg: EssayArgument, now: dt.datetime | None = None) -> bool:
    """True while the Mac holds a claim on the draft or the change."""
    now = now or timezone.now()
    return arg.claim_token is not None and arg.claim_expires_at is not None and arg.claim_expires_at > now


def of_idea(idea) -> EssayArgument | None:
    return EssayArgument.objects.filter(idea=idea).select_related("output").first()


def of_essay(essay) -> EssayArgument | None:
    """The argument an essay was written from, or ``None`` for an essay written before arguments."""
    return EssayArgument.objects.filter(output__essay=essay).select_related("output").first()


def url_for(arg: EssayArgument) -> str:
    return reverse("review:essay_argument", kwargs={"workspace_id": arg.workspace_id, "argument_id": arg.id})


# ---------------------------------------------------------------------------
# The pick queues the draft
# ---------------------------------------------------------------------------


def ensure(out: IdeaOutput) -> EssayArgument:
    """The argument of an essay output, made when the output is queued. A failed draft starts again; an approved
    argument stays approved, so Try again on an essay that wasn't written writes it from the same argument."""
    arg = EssayArgument.objects.filter(output=out).first()
    if arg is None:
        return EssayArgument.objects.create(workspace_id=out.workspace_id, output=out, idea_id=out.idea_id)
    if arg.status == A.FAILED:
        arg.status, arg.failure_reason = A.DRAFTING, ""
        arg.claim_token = arg.claim_expires_at = None
        arg.save(update_fields=["status", "failure_reason", "claim_token", "claim_expires_at", "updated_at"])
    return arg


def _adopt_queued(workspace) -> None:
    """Give an argument to each essay queued before arguments existed, so it is drafted and approved first."""
    for out in IdeaOutput.objects.filter(
        workspace=workspace, format=IdeaOutput.Format.ESSAY, status=OUT.QUEUED, essay_argument__isnull=True
    ):
        ensure(out)


# ---------------------------------------------------------------------------
# The Mac's jobs: claimed with the kind "argument"
# ---------------------------------------------------------------------------


def claim(workspace, claim_seconds=None) -> EssayArgument | None:
    """Claim the oldest argument to draft or change, or one whose claim ran out.

    Only an idea in **Write these** or **Writing** is drafted: a discarded idea never is.
    """
    from . import ideas

    _adopt_queued(workspace)
    now = timezone.now()
    with transaction.atomic():
        arg = (
            EssayArgument.objects.select_for_update(skip_locked=True, of=("self",))
            .filter(workspace=workspace, status__in=(A.DRAFTING, A.CHANGING))
            .filter(output__status=OUT.QUEUED, idea__group__name__in=(ideas.WRITE, ideas.WRITING))
            .filter(Q(claim_token__isnull=True) | Q(claim_expires_at__lt=now))
            .order_by("updated_at", "id")
            .first()
        )
        if arg is None:
            return None
        default = DRAFT_CLAIM_SECONDS if arg.status == A.DRAFTING else REVISE_CLAIM_SECONDS
        seconds = max(5 * 60, min(int(claim_seconds or default), DRAFT_CLAIM_SECONDS))
        arg.claim_token = uuid.uuid4()
        arg.claim_expires_at = now + dt.timedelta(seconds=seconds)
        arg.claim_count += 1
        arg.save(update_fields=["claim_token", "claim_expires_at", "claim_count", "updated_at"])
    return EssayArgument.objects.select_related("output", "idea__review_idea", "idea__group").get(id=arg.id)


def job_body(arg: EssayArgument) -> dict:
    """What a claimed ``argument`` job carries: the action, the argument with its claim, the essay output, and the
    idea with its research. A revision carries the present text, the owner's direct edits included, and the change."""
    from . import ideas

    return {
        "action": "draft" if arg.status == A.DRAFTING else "revise",
        "argument": {**payload(arg), "claim_token": str(arg.claim_token) if arg.claim_token else None},
        "change": arg.change_request or None,
        "output": ideas.output_payload(arg.output),
        "idea": ideas.payload(arg.idea),
    }


def _claimed(workspace, argument_id, claim_token) -> EssayArgument:
    arg = (
        EssayArgument.objects.select_for_update(of=("self",))
        .select_related("output", "idea", "workspace")
        .filter(id=argument_id, workspace=workspace)
        .first()
    )
    if arg is None:
        raise ReviewError("That argument isn't on the hub.", status=404)
    if arg.claim_token is None or str(arg.claim_token) != str(claim_token):
        raise ReviewError("This claim is no longer held.", status=409)
    return arg


def _clean_text(value) -> str:
    text = "\n".join(line.rstrip() for line in str(value or "").replace("\r\n", "\n").strip().split("\n"))
    if len(text) > MAX_TEXT_CHARS:
        raise ReviewError(f"The argument is longer than {MAX_TEXT_CHARS:,} characters.")
    return text


def _version(arg: EssayArgument, source: str, text: str, *, note: str = "", warnings=None, user=None):
    number = (arg.versions.aggregate(n=Max("number"))["n"] or 0) + 1
    return EssayArgumentVersion.objects.create(
        argument=arg, number=number, source=source, text=text, note=note, warnings=warnings or [], created_by=user
    )


def drafted(workspace, argument_id, claim_token, *, text: str, structured=None, context=None) -> EssayArgument:
    """Store the argument GPT drafted. It waits for the owner, and nothing is written until he approves it."""
    text = _clean_text(text)
    if not text:
        raise ReviewError("Send the argument's text.")
    with transaction.atomic():
        arg = _claimed(workspace, argument_id, claim_token)
        if arg.status != A.DRAFTING:
            raise ReviewError("This argument isn't waiting for a draft.", status=409)
        arg.text = arg.drafted_text = text
        arg.structured = structured if isinstance(structured, dict) else None
        arg.context = context if isinstance(context, dict) else {}
        arg.status, arg.failure_reason = A.READY, ""
        arg.claim_token = arg.claim_expires_at = None
        arg.save()
        _version(arg, V.DRAFT, text)
    chat.agent_message(
        workspace,
        f'The argument for the essay "{arg.idea.title}" is ready for you on the Essays page. Edit it, or ask for a '
        "change in its chat, then press Approve argument. Nothing is written until you approve it.",
        changed=True,
    )
    return arg


def draft_failed(workspace, argument_id, claim_token, reason: str) -> EssayArgument:
    """The Mac couldn't draft the argument. The card and the argument's page show the reason with Try again."""
    from . import ideas

    reason = " ".join(str(reason or "").split())[:MAX_REASON_CHARS]
    if not reason:
        raise ReviewError("Say in plain words why the argument wasn't drafted.")
    with transaction.atomic():
        arg = _claimed(workspace, argument_id, claim_token)
        if arg.status != A.DRAFTING:
            raise ReviewError("This argument isn't waiting for a draft.", status=409)
        arg.status, arg.failure_reason = A.FAILED, reason
        arg.claim_token = arg.claim_expires_at = None
        arg.save(update_fields=["status", "failure_reason", "claim_token", "claim_expires_at", "updated_at"])
        out = IdeaOutput.objects.select_for_update().get(id=arg.output_id)
        out.status, out.failure_reason, out.failed_step = OUT.FAILED, reason, FAILED_STEP
        out.claim_token = None
        out.save(update_fields=["status", "failure_reason", "failed_step", "claim_token", "updated_at"])
    ideas.settle(arg.idea)
    chat.agent_message(
        workspace,
        posting_days.sentence(f'The argument for the essay "{arg.idea.title}" wasn\'t drafted: {reason}')
        + " Press Try again on the card or on the argument's page.",
    )
    return arg


def revised(workspace, argument_id, claim_token, *, text: str, reply: str, structured=None) -> EssayArgument:
    """Store the argument GPT changed, with its reply that says what changed. It waits for the owner again."""
    text = _clean_text(text)
    reply = " ".join(str(reply or "").split())
    if not text:
        raise ReviewError("Send the argument's text.")
    if not reply:
        raise ReviewError("Send a reply that says what changed.")
    with transaction.atomic():
        arg = _claimed(workspace, argument_id, claim_token)
        if arg.status != A.CHANGING:
            raise ReviewError("This argument has no change waiting.", status=409)
        asked = arg.change_request
        arg.text = arg.drafted_text = text
        if isinstance(structured, dict):
            arg.structured = structured
        arg.status, arg.change_request, arg.change_reply, arg.change_note = A.READY, "", reply, ""
        arg.claim_token = arg.claim_expires_at = None
        arg.save()
        _version(arg, V.REVISION, text, note=reply or asked)
    chat.agent_message(workspace, f'The argument for the essay "{arg.idea.title}" is changed: {reply}', changed=True)
    return arg


def revise_failed(workspace, argument_id, claim_token, reason: str) -> EssayArgument:
    """GPT's change wasn't made. The argument keeps its text and waits for the owner."""
    reason = " ".join(str(reason or "").split())[:MAX_REASON_CHARS]
    if not reason:
        raise ReviewError("Say in plain words why the change wasn't made.")
    with transaction.atomic():
        arg = _claimed(workspace, argument_id, claim_token)
        if arg.status != A.CHANGING:
            raise ReviewError("This argument has no change waiting.", status=409)
        arg.status, arg.change_request, arg.change_note = A.READY, "", reason
        arg.claim_token = arg.claim_expires_at = None
        arg.save(
            update_fields=["status", "change_request", "change_note", "claim_token", "claim_expires_at", "updated_at"]
        )
    chat.agent_message(workspace, f'The change to the argument for "{arg.idea.title}" wasn\'t made: {reason}')
    return arg


def report_failed(workspace, argument_id, claim_token, reason: str) -> EssayArgument:
    """The Mac couldn't do the job it claimed: a draft fails the argument, and a change leaves it as it was."""
    arg = EssayArgument.objects.filter(id=argument_id, workspace=workspace).first()
    if arg is not None and arg.status == A.CHANGING:
        return revise_failed(workspace, argument_id, claim_token, reason)
    return draft_failed(workspace, argument_id, claim_token, reason)


# ---------------------------------------------------------------------------
# The owner's actions
# ---------------------------------------------------------------------------


def _locked(arg: EssayArgument) -> EssayArgument:
    return EssayArgument.objects.select_for_update(of=("self",)).select_related("output", "idea").get(id=arg.id)


def _ready(arg: EssayArgument, doing: str) -> None:
    if arg.status == A.READY:
        return
    if arg.status == A.CHANGING:
        raise ReviewError(f"GPT is changing this argument. {doing} after the change arrives.", status=409)
    if arg.status == A.APPROVED:
        raise ReviewError("This argument is approved, so it no longer changes.", status=409)
    if arg.status == A.FAILED:
        raise ReviewError("This argument wasn't drafted. Press Try again to draft it.", status=409)
    raise ReviewError("Your Mac is drafting this argument. It's ready for you when the chat says so.", status=409)


def save_edit(arg: EssayArgument, user, text: str) -> tuple[EssayArgument, EssayArgumentVersion | None]:
    """Save the owner's direct edit as a new version, with the hub's checks. An edit that changes nothing saves
    nothing. A warning never blocks approval."""
    text = _clean_text(text)
    if not text:
        raise ReviewError("The argument is empty. Write the argument before saving it.")
    with transaction.atomic():
        arg = _locked(arg)
        _ready(arg, "Edit it")
        if arg.text == text:
            return arg, None
        arg.text = text
        arg.save(update_fields=["text", "updated_at"])
        warnings = check_text(arg, text)
        version = _extendable_edit(arg, user)
        if version is not None:
            version.text, version.warnings = text, warnings
            version.save(update_fields=["text", "warnings"])
        else:
            version = _version(arg, V.EDIT, text, warnings=warnings, user=user)
    return arg, version


def _extendable_edit(arg: EssayArgument, user):
    """The newest version, when it is this user's direct edit under ``edits.COALESCE_WINDOW`` old, else ``None``.

    Autosave saves after each pause. A stretch of editing updates one version in place. A version GPT wrote or
    a restore is never overwritten: the edit adds a version after it.
    """
    from .edits import COALESCE_WINDOW

    newest = arg.versions.order_by("-number").first()
    if newest is None or user is None or newest.source != V.EDIT or newest.created_by_id != user.id:
        return None
    return newest if timezone.now() - newest.created_at < COALESCE_WINDOW else None


def restore(arg: EssayArgument, version_id, user) -> EssayArgument:
    """Make an earlier version the present text, as a new version."""
    with transaction.atomic():
        arg = _locked(arg)
        _ready(arg, "Restore a version")
        version = arg.versions.filter(id=version_id).first()
        if version is None:
            raise ReviewError("That version isn't on this argument.", status=404)
        if version.text == arg.text:
            raise ReviewError("That version is the present text.", status=409)
        arg.text = version.text
        arg.save(update_fields=["text", "updated_at"])
        _version(arg, V.RESTORE, version.text, note=f"Version {version.number}", user=user)
    return arg


def request_change(arg: EssayArgument, body: str, user=None) -> EssayArgument:
    """Send a change to GPT on the Mac. GPT gets the present text, the owner's direct edits included."""
    body = " ".join(str(body or "").split())
    if not body:
        raise ReviewError("Say what to change.")
    if len(body) > MAX_CHANGE_CHARS:
        raise ReviewError(f"Keep the change under {MAX_CHANGE_CHARS:,} characters.")
    with transaction.atomic():
        arg = _locked(arg)
        _ready(arg, "Ask for the next change")
        arg.status, arg.change_request, arg.change_note = A.CHANGING, body, ""
        arg.claim_token = arg.claim_expires_at = None
        arg.save(
            update_fields=["status", "change_request", "change_note", "claim_token", "claim_expires_at", "updated_at"]
        )
    return arg


def approve(arg: EssayArgument, user) -> EssayArgument:
    """Approve the argument: the essay can be written from it now, on any day. It schedules nothing."""
    with transaction.atomic():
        arg = _locked(arg)
        _ready(arg, "Approve it")
        if not arg.text.strip():
            raise ReviewError("The argument is empty. Write it before you approve it.", status=409)
        arg.status, arg.approved_at, arg.approved_by = A.APPROVED, timezone.now(), user
        arg.save(update_fields=["status", "approved_at", "approved_by", "updated_at"])
        # An essay queued before 8 December 2026 waited for a Monday. It waits for nothing now.
        IdeaOutput.objects.filter(id=arg.output_id).update(not_before=None, updated_at=timezone.now())
    return arg


def retry(arg: EssayArgument, user, page_path: str = ""):
    """Draft a failed argument again: the card's Try again does the same."""
    from . import ideas

    if arg.status != A.FAILED:
        raise ReviewError("Only an argument that wasn't drafted can be tried again.", status=409)
    return ideas.retry(arg.idea, ideas.ESSAY, user, page_path)


# ---------------------------------------------------------------------------
# The checks on a direct edit
# ---------------------------------------------------------------------------


def check_text(arg: EssayArgument, text: str) -> list[str]:
    """The warnings for the argument as the owner edited it. They need no model and never block approval."""
    from .essays import numbers

    warnings = []
    drafted = arg.drafted_text or ""
    gone = [
        s
        for s in SECTIONS
        if re.search(rf"(?mi)^#{{1,6}}\s+{re.escape(s)}", drafted)
        and not re.search(rf"(?mi)^#{{1,6}}\s+{re.escape(s)}", text)
    ]
    if gone:
        names = ", ".join(f'"{s}"' for s in gone)
        warnings.append(f"The argument has no {names} section any more. The essay follows the sections in order.")
    known = numbers(drafted) | numbers(json.dumps(arg.context or {}))
    new = sorted(numbers(text) - known, key=lambda n: (len(n), n))
    if new:
        warnings.append(
            "These numbers aren't in the argument GPT drafted or in its sources: "
            f"{', '.join(new)}. The essay uses them, so check each against a source before you approve."
        )
    return warnings


def check_state(arg: EssayArgument):
    """The label after the owner's last direct edit, or ``None`` when GPT wrote the present text."""
    from . import edits

    version = arg.versions.order_by("-number").first()
    if version is None or version.source != V.EDIT or version.text != arg.text:
        return None
    if version.warnings:
        return edits.CheckState("warnings", "The checks found these. You can still approve.", list(version.warnings))
    return edits.CheckState("pass", edits.PASS_LABEL)


# ---------------------------------------------------------------------------
# What the pages, the board, the chat, and the Mac read
# ---------------------------------------------------------------------------


def payload(arg: EssayArgument) -> dict:
    st = state(arg)
    return {
        "id": str(arg.id),
        "idea_id": str(arg.idea_id),
        "output_id": str(arg.output_id),
        "status": arg.status,
        "state": st,
        "state_label": STATE_LABELS[st],
        "text": arg.text,
        "structured": arg.structured,
        "context": arg.context or {},
        "change_request": arg.change_request or None,
        "change_note": arg.change_note or None,
        "failure_reason": arg.failure_reason or None,
        "approved_at": arg.approved_at.isoformat() if arg.approved_at else None,
        "edited": bool(arg.drafted_text) and arg.text != arg.drafted_text,
        "url": url_for(arg),
    }


def card_line(arg: EssayArgument, now: dt.datetime | None = None) -> dict:
    """The essay's line on its Ideas card while the argument is drafted, revised, or waits for the owner."""
    link = {"link": url_for(arg), "link_text": "Open the argument"}
    if arg.status == A.READY:
        return {"text": "Argument ready for you.", **link, "argument_ready": True}
    if arg.status == A.CHANGING:
        return {"text": "Your Mac is revising the argument.", **link}
    if arg.status == A.APPROVED:
        return {"text": "Argument approved. Your Mac starts the essay within a minute when it's on.", **link}
    if claimed(arg, now):
        return {"text": "Your Mac is drafting the argument. The chat says when it's ready for you.", **link}
    return {
        "text": "Your Mac drafts the argument within a minute when it's on. Nothing is written until you approve it.",
        **link,
    }


def listing(workspace) -> list[EssayArgument]:
    """Every argument whose essay isn't written yet, oldest first."""
    return list(
        EssayArgument.objects.filter(workspace=workspace)
        .exclude(output__status=OUT.WRITTEN)
        .select_related("output", "idea")
        .order_by("created_at")
    )


def waiting_count(workspace) -> int:
    """Arguments waiting for the owner."""
    return EssayArgument.objects.filter(workspace=workspace, status=A.READY).count()
