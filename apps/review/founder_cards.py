"""The Questions page of Founder Thoughts: one question at a time, and the owner's answer written as a post (EXE-331).

Two kinds of question are mixed at random:

* The 40 founder prompts (``founder_prompts.PROMPTS``) stay in rotation. None repeats until all 40 have been shown.
  Then the cycle starts again, so a skipped or answered prompt comes back with the next cycle.
* Questions made from the owner's recent calls. The Mac sends them (``submit_calls``). Each closes when he skips or
  answers it, or after ``CALL_CARD_DAYS`` days.

The question on the page stays there until he skips or answers it, and what he types is saved as its draft. **Write
it** stores his exact words as a ``FounderAnswer`` with the question, its source, and its date. The Mac claims the
answer (the job kind ``answer``), picks the format it suits, and reports it (``placed``): a funny story is a Founder
Thought, a lesson is a LinkedIn post, and one observation is a tweet. The hub then makes an idea from the answer, in
**Write these**, and queues its writing as any other pick (``ideas.start_writing``). Nothing is scheduled or posted.

His words are the only evidence for a first-person claim. The question goes with them as context (``question_context``),
and nothing in it is a fact about him.
"""

from __future__ import annotations

import datetime as dt
import random
import uuid

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.composer.models import Idea
from apps.workspaces.models import Workspace

from . import ideas
from .founder_prompts import PROMPTS
from .models import FounderAnswer, FounderQuestion, ReviewIdea
from .services import ReviewError

Kind = FounderQuestion.Kind
Closed = FounderQuestion.Closed
S = FounderAnswer.Status

CALL_CARD_DAYS = 21
CLAIM_SECONDS = 30 * 60
ANSWER_FORMATS = (ideas.THOUGHT, ideas.LINKEDIN, ideas.TWEET)
RECENT_ANSWERS = 8
QUESTION_USE = "Context only: what the owner was asked. It is not evidence, and nothing in it is a fact about him."


# ---------------------------------------------------------------------------
# The rotation
# ---------------------------------------------------------------------------


def _lock(workspace) -> None:
    """One change to a workspace's questions at a time, so two open pages never pick two questions."""
    Workspace.objects.select_for_update().get(id=workspace.id)


def _prompts(workspace):
    return FounderQuestion.objects.filter(workspace=workspace, kind=Kind.PROMPT, key__in=[k for k, _, _ in PROMPTS])


def _ensure_prompts(workspace) -> None:
    """Every prompt has a row with its present words."""
    rows = {q.key: q for q in _prompts(workspace)}
    for key, name, text in PROMPTS:
        row = rows.get(key)
        if row is None:
            FounderQuestion.objects.create(workspace=workspace, kind=Kind.PROMPT, key=key, name=name, text=text)
        elif (row.name, row.text) != (name, text):
            row.name, row.text = name, text
            row.save(update_fields=["name", "text", "updated_at"])


def _open_calls(workspace, now):
    """The call questions he can still get."""
    return FounderQuestion.objects.filter(workspace=workspace, kind=Kind.CALL, closed_as="").filter(
        Q(expires_at__isnull=True) | Q(expires_at__gt=now)
    )


def _pick(workspace, leaving: FounderQuestion | None = None) -> FounderQuestion:
    """A random next question. With call questions waiting, each kind has an even chance."""
    calls = list(_open_calls(workspace, timezone.now()))
    if calls and random.random() < 0.5:
        return random.choice(calls)
    prompts = list(_prompts(workspace).filter(seen=False))
    if not prompts:
        # All of them were shown. The next cycle starts, without the question he just left.
        _prompts(workspace).update(seen=False)
        prompts = [q for q in _prompts(workspace) if leaving is None or q.id != leaving.id]
    return random.choice(prompts)


def _show_next(workspace, leaving: FounderQuestion | None = None) -> FounderQuestion:
    FounderQuestion.objects.filter(workspace=workspace, showing=True).update(showing=False)
    question = _pick(workspace, leaving)
    question.showing = True
    question.seen = question.kind == Kind.PROMPT
    question.save(update_fields=["showing", "seen", "updated_at"])
    return question


def current(workspace) -> FounderQuestion:
    """The question on the page. It stays until he skips or answers it. There is always one."""
    with transaction.atomic():
        _lock(workspace)
        _ensure_prompts(workspace)
        now = timezone.now()
        question = FounderQuestion.objects.filter(workspace=workspace, showing=True).first()
        if question and question.expires_at and question.expires_at <= now and not question.draft.strip():
            _close(question, Closed.EXPIRED)
            question = None
        return question or _show_next(workspace)


def _close(question: FounderQuestion, how: str) -> None:
    """A call question is gone for good. A prompt only leaves the page."""
    question.showing = False
    if question.kind == Kind.CALL:
        question.closed_as, question.closed_at = how, timezone.now()
    question.save(update_fields=["showing", "closed_as", "closed_at", "draft", "updated_at"])


def _showing(workspace, question_id) -> FounderQuestion | None:
    """The question when it is still the one on the page. A second press, or an old tab, finds ``None``."""
    return FounderQuestion.objects.filter(workspace=workspace, id=question_id, showing=True).first()


# ---------------------------------------------------------------------------
# What he does on the page
# ---------------------------------------------------------------------------


def save_draft(workspace, question_id, text: str) -> FounderQuestion:
    """Keep what he typed so far, exactly."""
    with transaction.atomic():
        _lock(workspace)
        question = _showing(workspace, question_id)
        if question is None:
            raise ReviewError("This question is no longer on the page. Reload to get the present one.", status=410)
        question.draft = str(text or "").replace("\r\n", "\n")
        question.save(update_fields=["draft", "updated_at"])
    return question


def skip(workspace, question_id) -> None:
    with transaction.atomic():
        _lock(workspace)
        question = _showing(workspace, question_id)
        if question is None:
            return
        _close(question, Closed.SKIPPED)
        _show_next(workspace, question)


def choose(workspace, question_id, key: str) -> None:
    """Open a chosen content type without discarding the current question or its draft."""
    with transaction.atomic():
        _lock(workspace)
        if _showing(workspace, question_id) is None:
            raise ReviewError("This question changed in another tab. Reload to see it.", status=409)
        question = _prompts(workspace).filter(key=key).first()
        if question is None:
            raise ReviewError("Choose one of the founder content types.")
        FounderQuestion.objects.filter(workspace=workspace, showing=True).update(showing=False)
        question.showing = question.seen = True
        question.save(update_fields=["showing", "seen", "updated_at"])


def answer(workspace, question_id, user) -> FounderAnswer | None:
    """Store the saved draft as his answer, queue it for the Mac, and show the next question."""
    with transaction.atomic():
        _lock(workspace)
        question = _showing(workspace, question_id)
        if question is None:
            return None
        if not question.draft.strip():
            raise ReviewError("Type or dictate a few words first.")
        saved = FounderAnswer.objects.create(
            workspace=workspace,
            question=question,
            question_kind=question.kind,
            question_name=question.name,
            question_text=question.text,
            source=question.source,
            call_date=question.call_date,
            words=question.draft,
            created_by=user,
        )
        question.draft = ""
        _close(question, Closed.ANSWERED)
        _show_next(workspace, question)
    return saved


def retry(workspace, answer_id, user, page_path: str = "") -> None:
    """Try again: pick the format again, or write again each format that failed."""
    saved = FounderAnswer.objects.filter(workspace=workspace, id=answer_id).select_related("idea").first()
    if saved is None:
        raise ReviewError("That answer isn't on the hub.", status=404)
    if saved.status == S.FAILED:
        saved.status, saved.failure_reason = S.QUEUED, ""
        saved.save(update_fields=["status", "failure_reason", "updated_at"])
        return
    failed = list(saved.idea.outputs.filter(status=ideas.OUT.FAILED)) if saved.idea else []
    if not failed:
        raise ReviewError("Only an answer that wasn't written can be tried again.", status=409)
    for out in failed:
        # A retry after a failed argument queues the other formats with it.
        if saved.idea.outputs.filter(id=out.id, status=ideas.OUT.FAILED).exists():
            ideas.retry(saved.idea, out.format, user, page_path)


# ---------------------------------------------------------------------------
# The questions the Mac makes from calls
# ---------------------------------------------------------------------------


def submit_calls(workspace, cards) -> int:
    """Add questions from calls. A key or a question already here adds nothing. Returns how many are new."""
    rows = []
    for n, card in enumerate(cards or [], start=1):
        key, text = (" ".join(str(card.get(k) or "").split()) for k in ("key", "question"))
        if not key or not text:
            raise ReviewError(f"Card {n} needs its key and its question.")
        day = ideas._iso_date(card.get("call_date"), "call_date", n)
        rows.append((f"call:{key}"[:255], text, day, " ".join(str(card.get("source") or "").split())[:255]))
    created = 0
    with transaction.atomic():
        _lock(workspace)
        for key, text, day, source in rows:
            if FounderQuestion.objects.filter(workspace=workspace).filter(Q(key=key) | Q(text__iexact=text)).exists():
                continue
            FounderQuestion.objects.create(
                workspace=workspace,
                kind=Kind.CALL,
                key=key,
                text=text,
                call_date=day,
                source=source,
                expires_at=timezone.now() + dt.timedelta(days=CALL_CARD_DAYS),
            )
            created += 1
    return created


def listing(workspace) -> list[dict]:
    """Every call question, the closed ones too, so the Mac doesn't make one twice."""
    return [
        {
            "key": q.key.removeprefix("call:"),
            "question": q.text,
            "call_date": q.call_date.isoformat() if q.call_date else None,
            "source": q.source,
            "closed_as": q.closed_as or None,
            "created_at": q.created_at.isoformat(),
        }
        for q in FounderQuestion.objects.filter(workspace=workspace, kind=Kind.CALL).order_by("-created_at")
    ]


# ---------------------------------------------------------------------------
# The answer's job: the Mac picks the format, and the hub queues the writing
# ---------------------------------------------------------------------------


def claim(workspace) -> FounderAnswer | None:
    """Claim the oldest answer that waits for its format, or one whose claim ran out."""
    now = timezone.now()
    with transaction.atomic():
        row = (
            FounderAnswer.objects.select_for_update(skip_locked=True)
            .filter(workspace=workspace)
            .filter(Q(status=S.QUEUED) | Q(status=S.PLACING, claim_expires_at__lt=now))
            .order_by("created_at", "id")
            .first()
        )
        if row is None:
            return None
        row.status, row.claim_token = S.PLACING, uuid.uuid4()
        row.claim_expires_at = now + dt.timedelta(seconds=CLAIM_SECONDS)
        row.claim_count += 1
        row.save(update_fields=["status", "claim_token", "claim_expires_at", "claim_count", "updated_at"])
    return row


def question_source(row: FounderAnswer) -> str:
    return "Founder prompt" if row.question_kind == Kind.PROMPT else "From your calls"


def payload(row: FounderAnswer) -> dict:
    return {
        "id": str(row.id),
        "status": row.status,
        "words": row.words,
        "question": row.question_text,
        "question_name": row.question_name,
        "question_source": question_source(row),
        "source": row.source,
        "call_date": row.call_date.isoformat() if row.call_date else None,
        "answered_at": row.created_at.isoformat(),
        "failure_reason": row.failure_reason,
        "idea_id": str(row.idea_id) if row.idea_id else None,
    }


def job_body(row: FounderAnswer) -> dict:
    return {"answer": {**payload(row), "claim_token": str(row.claim_token)}}


def _claimed(workspace, answer_id, claim_token) -> FounderAnswer:
    row = FounderAnswer.objects.select_for_update().filter(id=answer_id, workspace=workspace).first()
    if row is None:
        raise ReviewError("That answer isn't on the hub.", status=404)
    if row.claim_token is None or str(row.claim_token) != str(claim_token):
        raise ReviewError("This claim is no longer held.", status=409)
    return row


def _flat(text) -> str:
    return " ".join(str(text or "").split())


def _research(row: FounderAnswer, data: dict, notes: str) -> dict:
    """The idea's research record: his words as the supplied founder note, and the question as context only."""
    fmt = data["format"]
    topic = {
        "headline": _flat(data["title"]),
        "headliner": [],
        "surprise": _flat(data["observation"]),
        "surprise_quote": _flat(data["quote"]),
        "surprise_url": "eliot:notes",
        "angle": _flat(data.get("angle")) or _flat(data["observation"]),
        "why_it_matters": _flat(data.get("why_it_matters")),
        "sources": [],
        "owner_notes": notes,
        "question_context": {
            "question": row.question_text,
            "type": row.question_name,
            "source": question_source(row),
            "call_date": row.call_date.isoformat() if row.call_date else None,
            "answered_on": ideas.today(row.created_at).isoformat(),
            "use": QUESTION_USE,
        },
        "pipeline": fmt,
        "suggested_formats": [ideas.LINKEDIN, ideas.TWEET] if fmt == ideas.THOUGHT else [fmt],
        "formats_reason": _flat(data.get("reason"))[: ideas.MAX_FORMATS_REASON],
        "origin": "owner",
    }
    if fmt != ideas.THOUGHT:
        topic.update(
            content_lane="founder",
            founder_format=_flat(row.question_name).lower().replace(" ", "-") or "from-a-call",
            founder_source_id=f"{ideas.ANSWER_SOURCE}{row.id}",
        )
    return topic


def placed(workspace, answer_id, claim_token, data: dict) -> FounderAnswer:
    """The Mac picked the format: make the idea from his words, and queue its writing. A repeat changes nothing.

    ``notes`` is his answer as the writers receive it. It differs from his words only where the Mac took out the
    paying client's name. ``words`` on the answer never changes.
    """
    fmt = data.get("format")
    if fmt not in ANSWER_FORMATS:
        raise ReviewError(f"An answer is written as one of: {', '.join(ANSWER_FORMATS)}.")
    for key in ("title", "quote", "observation"):
        if not _flat(data.get(key)):
            raise ReviewError(f"Send the {key}.")
    with transaction.atomic():
        row = _claimed(workspace, answer_id, claim_token)
        if row.status == S.PLACED:
            return row
        notes = str(data.get("notes") or "").strip() or row.words
        if _flat(data["quote"]).casefold() not in _flat(notes).casefold():
            raise ReviewError("The quote isn't in his answer.")
        research = _research(row, data, notes)
        idea = Idea.objects.create(
            workspace=workspace,
            group=ideas.ensure_columns(workspace)[ideas.WRITE],
            title=research["headline"][:255],
            description=ideas.card_text(research),
            tags=["Your answer"],
            position=0,
        )
        ReviewIdea.objects.create(
            workspace=workspace,
            idea=idea,
            source_id=research.get("founder_source_id") or f"{ideas.ANSWER_SOURCE}{row.id}",
            batch="",
            number=0,
            research=research,
            origin="owner",
            suggested_formats=research["suggested_formats"],
            formats_reason=research["formats_reason"] or None,
            formats=[fmt],
            pipeline=fmt,
        )
        ideas.start_writing(idea, row.created_by, announce=False, formats=[fmt])
        row.idea, row.status, row.failure_reason = idea, S.PLACED, ""
        row.save(update_fields=["idea", "status", "failure_reason", "updated_at"])
    return row


def failed(workspace, answer_id, claim_token, reason: str) -> FounderAnswer:
    """The Mac couldn't pick a format. His words stay, and the page offers Try again."""
    if not _flat(reason):
        raise ReviewError("Say in plain words why it wasn't written.")
    with transaction.atomic():
        row = _claimed(workspace, answer_id, claim_token)
        if row.status == S.PLACED:
            raise ReviewError("That answer already has its format.", status=409)
        row.status, row.failure_reason = S.FAILED, _flat(reason)
        row.claim_token = row.claim_expires_at = None
        row.save(update_fields=["status", "failure_reason", "claim_token", "claim_expires_at", "updated_at"])
    return row


# ---------------------------------------------------------------------------
# What the page shows about his recent answers
# ---------------------------------------------------------------------------


def recent(workspace) -> list[dict]:
    """His latest answers, each with the pieces being written from it, in the words the idea cards use."""
    rows = (
        FounderAnswer.objects.filter(workspace=workspace)
        .select_related("idea__group", "idea__review_idea", "idea__workspace")
        .prefetch_related("idea__outputs", "idea__essays__piece_jobs")
        .order_by("-created_at")[:RECENT_ANSWERS]
    )
    out = []
    for row in rows:
        view = {"answer": row, "title": row.question_text, "link": "", "pieces": [], "working": False, "retry": False}
        if row.status in (S.QUEUED, S.PLACING):
            view.update(state="Choosing the format", working=True)
        elif row.status == S.FAILED:
            view.update(state="Not written", reason=row.failure_reason, retry=True)
        elif row.idea is None:
            view.update(state="Its idea was deleted")
        else:
            home = ideas.pipeline_of(row.idea)
            pieces = ideas.card_view(row.idea, home)["outputs"]
            statuses = {p["status"] for p in pieces}
            view.update(
                title=row.idea.title,
                state=_state(row.idea, home, statuses),
                type=ideas.PIPELINE_LABELS[home],
                link=ideas.thought_url(row.idea) or _piece_link(pieces) or ideas.board_url(workspace.id, home),
                pieces=pieces,
                working=bool(statuses & {ideas.OUT.QUEUED, ideas.OUT.WRITING}),
                retry=ideas.OUT.FAILED in statuses,
            )
        out.append(view)
    return out


def _state(idea, home: str, statuses: set) -> str:
    column = ideas.board_column(idea, home) or ideas.column_of(idea)
    if ideas.OUT.FAILED in statuses:
        return "Not written"
    return "Queued" if column == ideas.WRITE and statuses else column


def _piece_link(pieces) -> str:
    return next((p["link"] for p in pieces if p.get("link")), "")
