"""One claim call for every job the Mac review worker runs (EXE-282).

The worker's API key allows 1,000 calls an hour. One claim call every five
seconds is 720 an hour, so the worker can't afford a separate claim call for
each kind of job. ``claim_next`` claims the next job of any kind in one call:
a workspace chat message, a tweet to post or rewrite, a revision request on a
LinkedIn post, the checks on a direct edit, or a format to write from an idea
the owner picked (``write``: a tweet, EXE-282 phase 5). A Mac that doesn't
send ``write`` in its kinds never receives one, so an older Mac keeps working.
A Mac that sends ``shared_argument`` writes every format of an idea from one
argument file (phase 6), and gets no format that waits for that file.
A Mac that sends ``essays`` gets an essay to write as a ``write`` job (phase
7), and a change the owner asked for on an essay as the kind ``essay``. An
older hub answers 422 to the kind ``essay``, and an older Mac never sends it.
A Mac that sends ``essay_publish`` (its Substack and Medium settings) and the
kind ``publish`` gets the browser jobs that schedule an essay on Substack,
check its public page, and import it into Medium (phase 8). An older hub
answers 422 to the kind ``publish``. A Mac that sends the kind ``piece`` writes
one missing introduction piece of an essay again, from the essay's folder; an
older hub answers 422 to it. A Mac that sends the kind ``argument`` drafts an
essay's argument as soon as the owner picks the idea, and makes the changes he
asks for in the argument's chat (8 December 2026). The essay itself is a
``write`` job only after he approves the argument. An older hub answers 422 to
the kind ``argument``.

A Mac that sends ``scripts`` gets a Founder Thought's video script as a ``write`` job (EXE-329), a change the owner
asked for on a script as the kind ``script``, and a recording to edit as the kind ``video``. A Mac that doesn't send
``scripts`` never gets any of the three, and an older hub answers 422 to the kinds ``script`` and ``video``.

A Mac that names the kind ``answer`` picks the format of what the owner typed on the Questions page (EXE-331). A Mac
that names no kinds never gets one. The kind ``reply`` is a change the owner asked for on a reply (EXE-332), and a Mac
gets one only when it names the kind. A reply has no posting job: the owner posts it by hand.

The kinds take turns. The worker sends the kind it received last, and the hub
starts looking at the kind after it, so one busy kind can't hold the others
back. Each kind's own claim keeps its order and its locks, so a job is claimed
once even when two claim calls run at the same time.
"""

from __future__ import annotations

from . import (
    chat,
    edits,
    essay_arguments,
    essay_publishing,
    essays,
    founder_cards,
    ideas,
    replies,
    services,
    thoughts,
    tweets,
)

KINDS = (
    "chat",
    "tweet",
    "revision",
    "check",
    "write",
    "essay",
    "publish",
    "piece",
    "argument",
    "script",
    "video",
    "answer",
    "reply",
)
# The kinds only a Mac that sends ``scripts: true`` receives (EXE-329). A Mac without that flag never gets one,
# even when it asks for every kind.
SCRIPT_KINDS = ("script", "video")


def turn_order(after: str | None = None, kinds=None) -> list[str]:
    """The kinds to try, starting with the one after *after*, limited to *kinds* when given."""
    start = KINDS.index(after) + 1 if after in KINDS else 0
    order = [*KINDS[start:], *KINDS[:start]]
    wanted = set(kinds) if kinds else set(KINDS)
    return [k for k in order if k in wanted]


def claim_next(
    workspace,
    *,
    allowed_account_ids,
    kinds=None,
    after=None,
    producer=None,
    content_type=None,
    revision_claim_seconds=None,
    chat_claim_seconds=None,
    check_claim_seconds=None,
    write_claim_seconds=None,
    shared_argument=False,
    essays_enabled=False,
    essay_publish=None,
    scripts_enabled=False,
):
    """Claim the next job. Returns ``(kind, claimed)`` or ``None``.

    ``claimed`` is what that kind's own claim returns: a ``WorkspaceChatRequest``,
    a ``(job kind, Tweet)`` pair, a ``RevisionRequest``, an ``EditCheck``, an ``IdeaOutput``, an ``Essay``, or
    an ``EssayPublishJob``, an ``EssayPieceJob``, or an ``EssayArgument``. ``publish`` jobs go only to a Mac whose
    ``essay_publish`` names a Substack publication. ``script`` and ``video`` give a ``ThoughtScript``, and only to a
    Mac with *scripts_enabled*. ``answer`` gives a ``FounderAnswer``.
    """
    for kind in turn_order(after, kinds):
        if kind in SCRIPT_KINDS and not scripts_enabled:
            continue
        if kind in ("answer", "reply") and kind not in (kinds or ()):
            continue
        if kind == "chat":
            claimed = chat.claim_next(workspace, chat_claim_seconds)
        elif kind == "tweet":
            claimed = tweets.claim_next(workspace)
        elif kind == "revision":
            claimed = services.claim_next(
                workspace=workspace,
                allowed_account_ids=allowed_account_ids,
                producer=producer,
                content_type=content_type,
                claim_seconds=revision_claim_seconds,
            )
        elif kind == "write":
            claimed = ideas.claim_write(
                workspace,
                write_claim_seconds,
                shared_argument=shared_argument,
                essays=essays_enabled,
                scripts=scripts_enabled,
            )
        elif kind == "script":
            claimed = thoughts.claim_change(workspace)
        elif kind == "video":
            claimed = thoughts.claim_video(workspace)
        elif kind == "answer":
            claimed = founder_cards.claim(workspace)
        elif kind == "reply":
            claimed = replies.claim_next(workspace)
        elif kind == "essay":
            claimed = essays.claim_change(workspace)
        elif kind == "piece":
            claimed = essays.claim_piece(workspace)
        elif kind == "argument":
            claimed = essay_arguments.claim(workspace)
        elif kind == "publish":
            ready = isinstance(essay_publish, dict) and bool(essay_publish.get("substack_url"))
            claimed = essay_publishing.claim(workspace) if ready else None
        else:
            claimed = edits.claim_next(
                workspace, allowed_account_ids=allowed_account_ids, claim_seconds=check_claim_seconds
            )
        if claimed is not None:
            return kind, claimed
    return None
