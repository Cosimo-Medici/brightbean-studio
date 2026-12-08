"""One claim call for every job the Mac review worker runs (EXE-282).

The worker's API key allows 1,000 calls an hour. One claim call every five
seconds is 720 an hour, so the worker can't afford a separate claim call for
each kind of job. ``claim_next`` claims the next job of any kind in one call:
a workspace chat message, a tweet to post or rewrite, a revision request on a
LinkedIn post, or the checks on a direct edit.

The kinds take turns. The worker sends the kind it received last, and the hub
starts looking at the kind after it, so one busy kind can't hold the others
back. Each kind's own claim keeps its order and its locks, so a job is claimed
once even when two claim calls run at the same time.
"""

from __future__ import annotations

from . import chat, edits, services, tweets

KINDS = ("chat", "tweet", "revision", "check")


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
):
    """Claim the next job. Returns ``(kind, claimed)`` or ``None``.

    ``claimed`` is what that kind's own claim returns: a ``WorkspaceChatRequest``,
    a ``(job kind, Tweet)`` pair, a ``RevisionRequest``, or an ``EditCheck``.
    """
    for kind in turn_order(after, kinds):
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
        else:
            claimed = edits.claim_next(
                workspace, allowed_account_ids=allowed_account_ids, claim_seconds=check_claim_seconds
            )
        if claimed is not None:
            return kind, claimed
    return None
