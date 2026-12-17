"""The Questions page of Founder Thoughts (EXE-331): one question, a text box, Skip, and Write it.

Seeing the page needs ``create_posts``. Skipping or answering needs ``approve_posts``, as a pick on the Ideas board
does.
"""

from __future__ import annotations

import contextlib

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from apps.members.decorators import require_permission

from . import founder_cards
from .founder_prompts import PROMPTS
from .services import ReviewError
from .views import _workspace


def _answers(workspace) -> dict:
    answers = founder_cards.recent(workspace)
    return {"workspace": workspace, "answers": answers, "working": any(a["working"] for a in answers)}


@login_required
@require_permission("create_posts")
@require_GET
@never_cache
def questions_page(request, workspace_id):
    workspace = _workspace(request, workspace_id)
    return render(
        request,
        "review/questions.html",
        {
            **_answers(workspace),
            "question": founder_cards.current(workspace),
            "content_types": [{"key": key, "name": name} for key, name, _ in PROMPTS],
        },
    )


@login_required
@require_permission("create_posts")
@require_GET
def answers_part(request, workspace_id):
    """His recent answers, which the page reads again while one is being written."""
    return render(request, "review/partials/question_answers.html", _answers(_workspace(request, workspace_id)))


@login_required
@require_permission("approve_posts")
@require_POST
def question_action(request, workspace_id, question_id, action):
    """``save`` keeps the typed text, ``skip`` shows the next question, and ``write`` sends the saved text."""
    workspace = _workspace(request, workspace_id)
    if action == "save":
        try:
            founder_cards.save_draft(workspace, question_id, request.POST.get("words", ""))
        except ReviewError as exc:
            return HttpResponse(str(exc), status=exc.status, content_type="text/plain; charset=utf-8")
        return HttpResponse("", headers={"X-Autosave": "saved"})
    if action == "choose":
        try:
            founder_cards.choose(workspace, question_id, request.POST.get("content_type", ""))
        except ReviewError as exc:
            messages.error(request, str(exc))
    elif action == "skip":
        founder_cards.skip(workspace, question_id)
    elif action == "write":
        try:
            founder_cards.answer(workspace, question_id, request.user)
        except ReviewError as exc:
            messages.error(request, str(exc))
    else:
        raise Http404()
    return redirect("review:questions", workspace_id=workspace.id)


@login_required
@require_permission("approve_posts")
@require_POST
def answer_retry(request, workspace_id, answer_id):
    workspace = _workspace(request, workspace_id)
    # Someone already pressed Try again: the page shows the present state.
    with contextlib.suppress(ReviewError):
        founder_cards.retry(workspace, answer_id, request.user, request.path)
    return redirect("review:questions", workspace_id=workspace.id)
