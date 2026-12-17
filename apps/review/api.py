"""``/api/v1/review/*`` — the producer side of review and rework.

Producers on the owner's Mac submit items, claim revision requests, and
answer them. Scopes:

* ``submit_content`` — ``POST /items``.
* ``claim_revisions`` — ``POST /revisions/claim``, ``/complete``, ``/fail``.
* Either scope — ``GET /rules``, ``GET`` and ``POST /items/{id}/thread``.
* ``claim_revisions`` — the workspace chat: ``POST /chat/claim``, ``/complete``,
  ``/fail``, ``POST /chat/messages``, ``GET /chat/calendar``, and the post
  actions ``POST /chat/posts/{id}/move``, ``/revise``, ``/approve``, ``/remove``,
  ``/schedule``, and ``/unschedule``. ``/approve`` schedules at the default.
  Each action names the chat request it carries out and runs as the person who
  sent it, with that person's permissions.
* ``submit_content`` — ``POST /ideas`` puts a research batch on the Ideas board,
  with its ``origin``: ``daily`` (the daily 10:00 a.m. research, EXE-330) or
  ``weekly`` (the retired Sunday research, the default). Each idea can carry
  ``suggested_formats`` and ``formats_reason`` (EXE-282 phase 5).
* Either scope — ``GET /ideas`` lists the ideas in the board's five columns, the
  ideas the daily clearing took off the boards in the last 30 days with
  ``cleared`` true (EXE-330), and ``formats``: the formats an idea can be written in. A Mac reads ``formats`` to
  tell this hub from one without the single ideas queue.
* ``claim_revisions`` — ``POST /chat/ideas/{id}/move`` moves an idea to a
  column, sets its formats, or links the post written from it. A move to
  "Write these" queues one writing job per selected format.
* ``claim_revisions`` — ``POST /outputs/{id}/tweet`` puts the tweet written for
  a claimed ``write`` job on the Tweets page, linked to its idea, and
  ``POST /outputs/{id}/fail`` marks a format not written, with the reason.
* ``claim_revisions`` — ``POST /ideas/{id}/argument`` records the Mac's report
  on the idea's shared research and argument: its topic folder and the argument
  gate's result. A failed gate fails every format written from it (phase 6).
  ``POST /chat/ideas/{id}/also`` writes a written idea in one more format.
* ``submit_content`` — ``POST /tweets`` adds written tweets to the Tweets page.
* Either scope — ``GET /tweets`` lists the tweets of the last two weeks.
* ``claim_revisions`` — ``POST /tweets/claim`` hands the Mac its next tweet
  job: an approved tweet to post, or a change the owner asked for. The Mac
  answers with ``/tweets/{id}/posted``, ``/post-failed``, ``/rewritten``, or
  ``/rewrite-failed``.
* ``submit_content`` — ``POST /replies/read-posts`` reads the recent original posts of a list of handles
  through the connected X account, within the hub's daily ceiling on post reads. ``POST /replies`` adds written
  replies to the Replies tab. Either scope — ``GET /replies`` lists the last two weeks. ``claim_revisions`` —
  ``POST /replies/claim`` hands the Mac a change the owner asked for, and ``/replies/{id}/rewritten`` and
  ``/rewrite-failed`` answer it (EXE-332). Nothing here posts to X.
* ``claim_revisions`` — ``POST /jobs/claim`` claims the next job of any kind
  (chat, tweet, revision, the checks on a direct edit, or ``write``: a tweet
  from a picked idea) in one call. The
  three claim calls above still work. The Mac answers a check with
  ``POST /checks/{id}/result`` or ``/checks/{id}/fail``.
* The Show board, the guest interviews and solo videos for the show:
  ``POST /show/cards`` (``submit_content``) puts cards in **Ideas**, and a card
  whose key is on the board stays as it is. ``GET /show/cards`` (either scope)
  lists every card and the stages. ``POST /show/cards/{id}/update`` (either
  scope) changes a card's stage, summary, details, links, draft, or note; a
  stage change follows the same job rules as a drag on the page. A guest card
  queues ``outreach`` at Reach out, ``followup`` at In conversation, ``prepare``
  at Booked, and ``share`` at Published; a solo card queues ``script`` at Reach
  out. Both kinds queue ``produce`` at Recorded. A move to Discarded or Ideas
  cancels the card's queued jobs.
  ``POST /show/jobs/claim`` and ``POST /show/jobs/{id}/done``
  (``claim_revisions``) hand the Mac a card's next job and take its result.

* ``publish_control_snapshot`` — ``POST /control/snapshot`` stores the control center snapshot the Mac builds every
  five minutes (``schemaVersion`` 1, at most 1 MB). It is the only route this scope opens, so a key with only this scope
  can post a snapshot and nothing else (EXE-298).
* ``apply_control_requests`` — ``GET /control/requests`` lists the changes the owner made (stall, goal target, and test) on the control center
  page and the Mac has not applied. ``POST /control/requests/{id}/result`` stores the Mac's answer, ``applied`` or
  ``rejected`` with a plain reason. These two routes are all this scope opens. A key with only the two control scopes
  can do nothing else.

Every account an item touches must be in the key's allowlist, as with
``/posts``. Upload media first with ``POST /media/`` and pass the IDs.
"""

from __future__ import annotations

import datetime as dt
import uuid

from django.http import Http404, HttpRequest
from ninja import Body, Router, Schema
from ninja.errors import HttpError

from apps.api.limits import enforce_http_rate_limits
from apps.api.middleware import log_audit_entry
from apps.api.routers.posts import _resolve_account
from apps.composer.models import Idea, Post

from . import (
    chat,
    control,
    edits,
    essay_arguments,
    essay_publishing,
    essays,
    founder_cards,
    ideas,
    jobs,
    replies,
    reply_reads,
    results,
    services,
    show,
    thoughts,
    tweets,
)
from .models import ReviewItem, RevisionRequest, WorkspaceChatRequest
from .services import ItemContent, PlatformVersionInput, ReviewError

router = Router(tags=["review"])


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class SourceIn(Schema):
    label: str = ""
    url: str = ""
    quote: str = ""


class PlatformVersionIn(Schema):
    account_id: uuid.UUID
    caption: str | None = None
    title: str | None = None
    media_ids: list[uuid.UUID] | None = None
    alt_texts: list[str] | None = None
    planned_at: dt.datetime | None = None


class SubmitItemIn(Schema):
    type: str
    producer: str
    source_id: str
    run_folder: str = ""
    title: str | None = None
    sources: list[SourceIn] = []
    platform_versions: list[PlatformVersionIn]
    captions_vtt: str | None = None
    thumbnail_media_id: uuid.UUID | None = None
    ready: bool = True
    # What the post was written from: "argument" for an idea's shared argument file (EXE-282 phase 6).
    written_from: str | None = None


class ClaimIn(Schema):
    producer: str | None = None
    type: str | None = None
    claim_seconds: int | None = None


class CompleteIn(Schema):
    claim_token: uuid.UUID
    reply: str
    title: str | None = None
    platform_versions: list[PlatformVersionIn] = []
    sources: list[SourceIn] | None = None
    captions_vtt: str | None = None
    thumbnail_media_id: uuid.UUID | None = None


class FailIn(Schema):
    claim_token: uuid.UUID
    reason: str


class ThreadIn(Schema):
    body: str
    producer: str | None = None
    parent_id: uuid.UUID | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _perms(request: HttpRequest) -> dict:
    membership = getattr(request, "workspace_membership", None)
    return membership.effective_permissions if membership else {}


def _require_any(request: HttpRequest, *keys: str) -> None:
    perms = _perms(request)
    if not any(perms.get(k, False) for k in keys):
        raise HttpError(403, f"Permission denied: {' or '.join(keys)}")


def _allowed_ids(request: HttpRequest) -> set:
    return {sa.id for sa in request.api_key.social_accounts.all()}  # type: ignore[attr-defined]


def _get_post(request: HttpRequest, post_id: uuid.UUID) -> Post:
    """An item in the key's workspace whose every platform version is in the key's allowlist."""
    post = (
        Post.objects.filter(id=post_id, workspace_id=request.api_key.workspace_id)  # type: ignore[attr-defined]
        .prefetch_related("platform_posts__social_account")
        .first()
    )
    if post is None:
        raise Http404()
    account_ids = {pp.social_account_id for pp in post.platform_posts.all()}
    if not account_ids or not account_ids.issubset(_allowed_ids(request)):
        raise Http404()
    return post


def _content(request: HttpRequest, payload, versions) -> ItemContent:
    return ItemContent(
        title=payload.title,
        platform_versions=[
            PlatformVersionInput(
                account=_resolve_account(request, v.account_id),
                caption=v.caption,
                title=v.title,
                media_ids=v.media_ids,
                alt_texts=v.alt_texts,
                planned_at=v.planned_at,
            )
            for v in versions
        ],
        sources=[s.model_dump() for s in payload.sources] if payload.sources is not None else None,
        run_folder=getattr(payload, "run_folder", None),
        captions_vtt=payload.captions_vtt,
        thumbnail_media_id=payload.thumbnail_media_id,
    )


def _iso(value):
    return value.isoformat() if value else None


def _public_url(platform: str, post_id: str) -> str | None:
    """The public address of a published post, for platforms where the post ID builds it."""
    if not post_id:
        return None
    if platform == "youtube":
        return f"https://www.youtube.com/watch?v={post_id}"
    if platform in ("twitter", "x"):
        return f"https://x.com/i/status/{post_id}"
    return None


def item_payload(post: Post) -> dict:
    item = ReviewItem.objects.filter(post=post).select_related("thumbnail").first()
    pps = list(post.platform_posts.select_related("social_account").order_by("created_at"))
    open_count = services.open_revisions(post).count()
    latest = post.versions.order_by("-version_number").first()
    media = []
    for pm in post.media_attachments.select_related("media_asset").order_by("position"):
        asset = pm.media_asset
        try:
            url = asset.file.url if asset.file else ""
        except Exception:  # noqa: BLE001 - storage backends raise varied errors
            url = ""
        media.append(
            {
                "id": str(asset.id),
                "position": pm.position,
                "alt_text": pm.alt_text,
                "media_type": asset.media_type,
                "filename": asset.filename,
                "url": url,
            }
        )
    return {
        "id": str(post.id),
        "source_id": item.source_id if item else None,
        "type": services.infer_content_type(post),
        "producer": item.producer if item else None,
        "run_folder": item.run_folder if item else "",
        "title": post.title,
        "status": services.board_column([pp.status for pp in pps], open_count),
        "sources": item.sources if item else [],
        "captions_vtt": item.captions_vtt if item else "",
        "thumbnail_media_id": str(item.thumbnail_id) if item and item.thumbnail_id else None,
        "media": media,
        "platform_versions": [
            {
                "id": str(pp.id),
                "account_id": str(pp.social_account_id),
                "platform": pp.social_account.platform,
                "account_name": pp.social_account.account_name,
                "status": pp.status,
                "title": pp.effective_title,
                "caption": pp.effective_caption,
                "media_ids": pp.platform_specific_media or [m["id"] for m in media],
                "planned_at": _iso(pp.planned_at),
                "scheduled_at": _iso(pp.scheduled_at),
                "published_at": _iso(pp.published_at),
                "platform_post_id": pp.platform_post_id or None,
                "results": pp.results,
                "public_url": _public_url(pp.social_account.platform, pp.platform_post_id)
                if pp.status == "published"
                else None,
            }
            for pp in pps
        ],
        "current_version": latest.version_number if latest else 0,
    }


def thread_payload(post: Post) -> list[dict]:
    out = []
    for c in services.thread(post):
        revisions = list(c.revision_requests.all())
        out.append(
            {
                "id": str(c.id),
                "author": c.author.display_name if c.author else "Unknown",
                "author_is_producer": services.is_producer_user(c.author),
                "body": c.body,
                "parent_id": str(c.parent_comment_id) if c.parent_comment_id else None,
                "revision_request_id": str(revisions[0].id) if revisions else None,
                "created_at": _iso(c.created_at),
            }
        )
    return out


def rule_payload(rule) -> dict:
    return {
        "id": str(rule.id),
        "type": rule.content_type or None,
        "producer": rule.producer or None,
        "text": rule.text,
        "created_at": _iso(rule.created_at),
    }


def revision_payload(revision: RevisionRequest) -> dict:
    return {
        "id": str(revision.id),
        "status": revision.status,
        "claim_token": str(revision.claim_token) if revision.claim_token else None,
        "claim_expires_at": _iso(revision.claim_expires_at),
        "target": revision.target,
        "target_label": revision.target_label,
        "body": revision.body,
        "platform_version_id": str(revision.platform_post_id) if revision.platform_post_id else None,
        "requested_by": revision.created_by.display_name if revision.created_by else None,
        "created_at": _iso(revision.created_at),
        "result_version": revision.result_version.version_number if revision.result_version else None,
        "failure_reason": revision.failure_reason,
    }


def _raise(exc: ReviewError):
    raise HttpError(exc.status, str(exc)) from exc


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.post("/items", response={200: dict, 201: dict}, summary="Submit or update an item by source ID")
def submit(request, payload: SubmitItemIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "submit_content")
    content = _content(request, payload, payload.platform_versions)
    try:
        post, created, version = services.submit_item(
            workspace=request.api_key.workspace,
            content_type=payload.type,
            producer=payload.producer,
            source_id=payload.source_id,
            content=content,
            ready=payload.ready,
        )
    except ReviewError as exc:
        _raise(exc)
    ideas.post_submitted(post, written_from=payload.written_from)
    # EXE-329. The edited video of a Founder Thought's script comes in under the source ID "thought-video:<script id>".
    thoughts.video_submitted(request.api_key.workspace, post, payload.source_id)
    status = 201 if created else 200
    log_audit_entry(request, action="review.item.submit", target_id=post.id, status_code=status)
    return status, {"created": created, "version": version.version_number, "item": item_payload(post)}


@router.post("/revisions/claim", response=dict, summary="Claim the oldest queued revision request")
def claim(request, payload: ClaimIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    revision = services.claim_next(
        workspace=request.api_key.workspace,
        allowed_account_ids=_allowed_ids(request),
        producer=payload.producer,
        content_type=payload.type,
        claim_seconds=payload.claim_seconds,
    )
    if revision is None:
        return {"revision": None}
    log_audit_entry(request, action="review.revision.claim", target_id=revision.id, status_code=200)
    return revision_claim_body(revision)


def revision_claim_body(revision: RevisionRequest) -> dict:
    """What a claimed revision request carries: the request, the item, its latest version, its thread, and the rules."""
    post = revision.post
    item = ReviewItem.objects.filter(post=post).first()
    latest = post.versions.order_by("-version_number").first()
    return {
        "revision": revision_payload(revision),
        "item": item_payload(post),
        "current_version": {
            "number": latest.version_number,
            "created_at": _iso(latest.created_at),
            "snapshot": latest.snapshot,
        }
        if latest
        else None,
        "thread": thread_payload(post),
        "rules": [
            rule_payload(r)
            for r in services.active_rules(
                post.workspace, item.content_type if item else None, item.producer if item else None
            )
        ],
    }


@router.post("/revisions/{revision_id}/complete", response=dict, summary="Answer a claimed revision request")
def complete(request, revision_id: uuid.UUID, payload: CompleteIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    revision = RevisionRequest.objects.filter(id=revision_id).select_related("post").first()
    if revision is None:
        raise Http404()
    _get_post(request, revision.post_id)
    content = _content(request, payload, payload.platform_versions)
    try:
        revision = services.complete_revision(
            workspace=request.api_key.workspace,
            revision_id=revision_id,
            claim_token=payload.claim_token,
            reply=payload.reply,
            content=content,
        )
    except ReviewError as exc:
        _raise(exc)
    post = Post.objects.get(id=revision.post_id)
    log_audit_entry(request, action="review.revision.complete", target_id=revision.id, status_code=200)
    return {"revision": revision_payload(revision), "item": item_payload(post)}


@router.post("/revisions/{revision_id}/fail", response=dict, summary="Report that a revision couldn't be made")
def fail(request, revision_id: uuid.UUID, payload: FailIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    revision = RevisionRequest.objects.filter(id=revision_id).first()
    if revision is None:
        raise Http404()
    _get_post(request, revision.post_id)
    try:
        revision = services.fail_revision(
            workspace=request.api_key.workspace,
            revision_id=revision_id,
            claim_token=payload.claim_token,
            reason=payload.reason,
        )
    except ReviewError as exc:
        _raise(exc)
    post = Post.objects.get(id=revision.post_id)
    log_audit_entry(request, action="review.revision.fail", target_id=revision.id, status_code=200)
    return {"revision": revision_payload(revision), "item": item_payload(post)}


@router.get("/rules", response=dict, summary="List active feedback rules")
def rules(request, type: str | None = None, producer: str | None = None):  # noqa: A002 - API field name
    enforce_http_rate_limits(request, is_write=False)
    _require_any(request, "submit_content", "claim_revisions")
    found = services.active_rules(request.api_key.workspace, type, producer)
    log_audit_entry(request, action="review.rules.read", target_id=None, status_code=200)
    return {"rules": [rule_payload(r) for r in found]}


@router.get("/results", response=dict, summary="List posted YouTube items with their results")
def read_results(request):
    """Title, platform, public address, published time, and the stored results of each posted item."""
    enforce_http_rate_limits(request, is_write=False)
    _require_any(request, "submit_content", "claim_revisions")
    items = results.listing(request.api_key.workspace, _allowed_ids(request))
    log_audit_entry(request, action="review.results.read", target_id=None, status_code=200)
    return {"items": items}


@router.get("/items/{post_id}/thread", response=dict, summary="Read an item's review thread")
def read_thread(request, post_id: uuid.UUID):
    enforce_http_rate_limits(request, is_write=False)
    _require_any(request, "submit_content", "claim_revisions")
    post = _get_post(request, post_id)
    log_audit_entry(request, action="review.thread.read", target_id=post.id, status_code=200)
    return {"item": item_payload(post), "thread": thread_payload(post)}


@router.post("/items/{post_id}/thread", response={201: dict}, summary="Reply in an item's thread as the producer")
def reply(request, post_id: uuid.UUID, payload: ThreadIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "submit_content", "claim_revisions")
    post = _get_post(request, post_id)
    item = ReviewItem.objects.filter(post=post).first()
    try:
        slug = services.validate_slug(payload.producer or (item.producer if item else ""), "producer")
        author = services.producer_user(post.workspace, slug)
        comment = services.post_reply(post, author, payload.body, parent_id=payload.parent_id)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.thread.reply", target_id=post.id, status_code=201)
    return 201, {"id": str(comment.id), "thread": thread_payload(post)}


# ---------------------------------------------------------------------------
# Workspace chat
# ---------------------------------------------------------------------------


class ChatClaimIn(Schema):
    claim_seconds: int | None = None


class ChatCompleteIn(Schema):
    claim_token: uuid.UUID
    reply: str
    changed: bool = False


class ChatMessageIn(Schema):
    # The chat request the message is about. Leave it out for a message no request
    # started, such as the daily research reporting that it stopped.
    request_id: uuid.UUID | None = None
    body: str
    changed: bool = False


class ChatActionIn(Schema):
    request_id: uuid.UUID


class ChatMoveIn(ChatActionIn):
    at: dt.datetime


class ChatReviseIn(ChatActionIn):
    body: str


class ChatRemoveIn(ChatActionIn):
    reason: str = ""


def chat_request_payload(request) -> dict:
    return {
        "id": str(request.id),
        "status": request.status,
        "claim_token": str(request.claim_token) if request.claim_token else None,
        "claim_expires_at": _iso(request.claim_expires_at),
        "body": request.body,
        "page_path": request.page_path,
        "requested_by": request.created_by.display_name if request.created_by else None,
        "created_at": _iso(request.created_at),
        "failure_reason": request.failure_reason,
        # Set when the owner moved this idea to "Write these": write a post from it.
        "idea": ideas.payload(request.idea) if request.idea_id else None,
        # The idea's LinkedIn output this request writes. The Mac reports a failed writer against it (EXE-282).
        "output": ideas.output_payload(output) if (output := request.idea_outputs.first()) else None,
    }


def chat_history_payload(workspace) -> list[dict]:
    return [
        {
            "role": m.role,
            "author": "Agent" if m.role == "agent" else (m.author.display_name if m.author else "Owner"),
            "body": m.body,
            "request_id": str(m.request_id) if m.request_id else None,
            "created_at": _iso(m.created_at),
        }
        for m in chat.history(workspace)
    ]


def _acting(request, request_id):
    try:
        return chat.acting_request(request.api_key.workspace, request_id)
    except ReviewError as exc:
        _raise(exc)


@router.post("/chat/claim", response=dict, summary="Claim the oldest queued workspace chat message")
def chat_claim(request, payload: ChatClaimIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    workspace = request.api_key.workspace
    claimed = chat.claim_next(workspace, payload.claim_seconds)
    if claimed is None:
        return {"request": None}
    log_audit_entry(request, action="review.chat.claim", target_id=claimed.id, status_code=200)
    return chat_claim_body(workspace, claimed)


def chat_claim_body(workspace, claimed) -> dict:
    return {
        "request": chat_request_payload(claimed),
        "history": chat_history_payload(workspace),
        "workspace": {"id": str(workspace.id), "name": workspace.name, "timezone": workspace.effective_timezone},
    }


@router.post("/chat/{request_id}/complete", response=dict, summary="Answer a claimed workspace chat message")
def chat_complete(request, request_id: uuid.UUID, payload: ChatCompleteIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    try:
        done = chat.complete(
            request.api_key.workspace, request_id, payload.claim_token, payload.reply, changed=payload.changed
        )
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.chat.complete", target_id=done.id, status_code=200)
    return {"request": chat_request_payload(done)}


@router.post(
    "/chat/{request_id}/fail", response=dict, summary="Report that a workspace chat message couldn't be handled"
)
def chat_fail(request, request_id: uuid.UUID, payload: FailIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    try:
        failed = chat.fail(request.api_key.workspace, request_id, payload.claim_token, payload.reason)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.chat.fail", target_id=failed.id, status_code=200)
    return {"request": chat_request_payload(failed)}


@router.post("/chat/messages", response={201: dict}, summary="Post a later agent message about a chat request")
def chat_message(request, payload: ChatMessageIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    workspace = request.api_key.workspace
    origin = None
    if payload.request_id is not None:
        origin = WorkspaceChatRequest.objects.filter(id=payload.request_id, workspace=workspace).first()
        if origin is None:
            raise Http404()
    try:
        message = chat.agent_message(workspace, payload.body, request=origin, changed=payload.changed)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.chat.message", target_id=origin.id if origin else None, status_code=201)
    return 201, {"id": str(message.id)}


@router.get("/chat/calendar", response=dict, summary="Read the calendar the workspace chat acts on")
def chat_calendar(request, days_back: int = 7, days_ahead: int = 60):
    enforce_http_rate_limits(request, is_write=False)
    _require_any(request, "claim_revisions")
    from django.utils import timezone

    now = timezone.now()
    start = now - dt.timedelta(days=max(0, min(days_back, 90)))
    end = now + dt.timedelta(days=max(1, min(days_ahead, 365)))
    data = chat.calendar(request.api_key.workspace, allowed_account_ids=_allowed_ids(request), start=start, end=end)
    data["ideas"] = ideas.listing(request.api_key.workspace)
    data["idea_formats"] = ideas.format_info()
    # The tweets as the Tweets page lists them, numbered from 1, so "turn tweet 3 into a post" names one (phase 6).
    data["tweets"] = tweets.chat_listing(request.api_key.workspace)
    # The essays, with those still being written, so "what essays are waiting" has an answer (phase 7).
    data["essays"] = essays.chat_listing(request.api_key.workspace)
    # The Founder Thoughts' video scripts, with their recording and video state (EXE-329).
    data["thoughts"] = thoughts.chat_listing(request.api_key.workspace)
    log_audit_entry(request, action="review.chat.calendar", target_id=None, status_code=200)
    return data


@router.post("/chat/posts/{post_id}/move", response=dict, summary="Move a post to another time")
def chat_move(request, post_id: uuid.UUID, payload: ChatMoveIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    _acting(request, payload.request_id)
    post = _get_post(request, post_id)
    try:
        outcome = chat.move_post(post, payload.at)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.chat.move", target_id=post.id, status_code=200)
    return {"outcome": outcome, "item": item_payload(Post.objects.get(id=post.id))}


@router.post("/chat/posts/{post_id}/revise", response=dict, summary="Send a change to a post's review chat")
def chat_revise(request, post_id: uuid.UUID, payload: ChatReviseIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    _, user, _ = _acting(request, payload.request_id)
    post = _get_post(request, post_id)
    try:
        revision, note = chat.revise_post(post, user=user, body=payload.body)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.chat.revise", target_id=post.id, status_code=200)
    return {"revision": revision_payload(revision), "note": note, "item": item_payload(Post.objects.get(id=post.id))}


@router.post("/chat/posts/{post_id}/approve", response=dict, summary="Approve a post and schedule it")
def chat_approve(request, post_id: uuid.UUID, payload: ChatActionIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    _, user, perms = _acting(request, payload.request_id)
    post = _get_post(request, post_id)
    try:
        outcomes = chat.approve_post(post, user=user, perms=perms)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.chat.approve", target_id=post.id, status_code=200)
    return {"outcomes": outcomes, "item": item_payload(Post.objects.get(id=post.id))}


class ChatScheduleIn(ChatActionIn):
    at: dt.datetime | None = None


@router.post("/chat/posts/{post_id}/schedule", response=dict, summary="Schedule a post, at the default or a time")
def chat_schedule(request, post_id: uuid.UUID, payload: ChatScheduleIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    _, user, perms = _acting(request, payload.request_id)
    post = _get_post(request, post_id)
    try:
        outcomes = chat.schedule_post(post, user=user, perms=perms, at=payload.at)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.chat.schedule", target_id=post.id, status_code=200)
    return {"outcomes": outcomes, "item": item_payload(Post.objects.get(id=post.id))}


@router.post("/chat/posts/{post_id}/unschedule", response=dict, summary="Take a post off the schedule")
def chat_unschedule(request, post_id: uuid.UUID, payload: ChatActionIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    _, user, _ = _acting(request, payload.request_id)
    post = _get_post(request, post_id)
    try:
        outcome = chat.unschedule_post(post, user=user)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.chat.unschedule", target_id=post.id, status_code=200)
    return {"outcome": outcome, "item": item_payload(Post.objects.get(id=post.id))}


@router.post("/chat/posts/{post_id}/remove", response=dict, summary="Take a post off the calendar")
def chat_remove(request, post_id: uuid.UUID, payload: ChatRemoveIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    _, user, _ = _acting(request, payload.request_id)
    post = _get_post(request, post_id)
    try:
        outcome = chat.remove_post(post, user=user, reason=payload.reason)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.chat.remove", target_id=post.id, status_code=200)
    return {"outcome": outcome, "item": item_payload(Post.objects.get(id=post.id))}


# ---------------------------------------------------------------------------
# Post ideas
# ---------------------------------------------------------------------------


class IdeaBatchIn(Schema):
    batch: str
    ideas: list[dict]
    announce: bool = True
    # The research run: "daily" (the 10:00 a.m. run, EXE-330) or "weekly" (the retired Sunday run). An older Mac sends none.
    origin: str = "weekly"


class ChatIdeaMoveIn(ChatActionIn):
    column: str = ""
    post_id: uuid.UUID | None = None
    # The types to write, such as ["tweet", "linkedin"] for "write 5 as a tweet and a post". Leave it out to write
    # the idea's own type (``pipeline``). An idea whose own type isn't named takes the first one named as its type.
    formats: list[str] | None = None


class OutputTweetIn(Schema):
    claim_token: uuid.UUID
    tweet: dict
    # What the Mac wrote it from: "argument" (the idea's shared argument file) or "research" (its research record).
    written_from: str | None = None


class ArgumentIn(Schema):
    # running, passed, failed, or missing.
    status: str
    # The idea's topic folder on the Mac.
    folder: str = ""
    # Why the gate failed, in plain words.
    reason: str = ""


class ChatAlsoIn(ChatActionIn):
    format: str


class OutputFailIn(Schema):
    claim_token: uuid.UUID | None = None
    # The chat request that wrote a LinkedIn output, for a writer that has no claim of its own.
    request_id: uuid.UUID | None = None
    reason: str


def _get_idea(request, idea_id) -> Idea:
    idea = (
        Idea.objects.select_related("group", "workspace", "review_idea")
        .prefetch_related("outputs")
        .filter(id=idea_id, workspace_id=request.api_key.workspace_id)
        .first()
    )
    if idea is None:
        raise Http404()
    return idea


@router.post("/ideas", response=dict, summary="Put a research batch on the Ideas board")
def ideas_submit(request, payload: IdeaBatchIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "submit_content")
    try:
        result = ideas.submit_batch(
            request.api_key.workspace, payload.batch, payload.ideas, origin=payload.origin, announce=payload.announce
        )
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.ideas.submit", target_id=None, status_code=200)
    return {
        "created": result["created"],
        "ideas": [ideas.payload(i) for i in result["ideas"]],
    }


@router.get("/ideas", response=dict, summary="List the ideas on the board")
def ideas_list(request):
    enforce_http_rate_limits(request, is_write=False)
    _require_any(request, "submit_content", "claim_revisions")
    return {
        # The researchers read this list to avoid repeats, so it includes the recently cleared ideas (EXE-330).
        "ideas": ideas.listing(request.api_key.workspace, cleared=True),
        "formats": ideas.format_info(),
        # The pipelines an idea can have (EXE-329): ``thought`` is written as a post, a tweet, and a video script.
        "pipelines": ideas.pipeline_info(),
    }


@router.post(
    "/chat/ideas/{idea_id}/move", response=dict, summary="Move an idea to a column, set its formats, or link its post"
)
def chat_idea_move(request, idea_id: uuid.UUID, payload: ChatIdeaMoveIn):
    """A move to "Write these" queues one writing job per selected format, and answers with them in ``outputs``."""
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    origin, user, _perms_ = _acting(request, payload.request_id)
    idea = _get_idea(request, idea_id)
    post = _get_post(request, payload.post_id) if payload.post_id else None
    try:
        ideas.move(idea, payload.column, post=post, user=user, formats=payload.formats)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.chat.idea_move", target_id=idea.id, status_code=200)
    idea = _get_idea(request, idea_id)
    body = ideas.payload(idea)
    return {"idea": body, "outputs": body["outputs"], "outcome": f"Moved to {ideas.column_of(idea)}."}


def _output_outcome(request, action, fn, *args, **kwargs):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    try:
        out = fn(request.api_key.workspace, *args, **kwargs)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action=f"review.outputs.{action}", target_id=out.id, status_code=200)
    idea = _get_idea(request, out.idea_id)
    body = {"output": ideas.output_payload(out), "idea": ideas.payload(idea)}
    if out.tweet_id:
        body["tweet"] = tweets.payload(out.tweet)
    return body


@router.post("/outputs/{output_id}/tweet", response=dict, summary="Add the tweet written from an idea")
def outputs_tweet(request, output_id: uuid.UUID, payload: OutputTweetIn):
    return _output_outcome(
        request, "tweet", ideas.tweet_written, output_id, payload.claim_token, payload.tweet, payload.written_from
    )


# ---------------------------------------------------------------------------
# Founder Thoughts: the video script, its changes, and its recording (EXE-329)
# ---------------------------------------------------------------------------


class OutputScriptIn(Schema):
    claim_token: uuid.UUID
    # {title, hook, body, on_screen?, estimated_seconds?, sources?, context?}. ``body`` is the complete words he reads.
    script: dict
    # What the Mac wrote it from: "argument" (the idea's shared argument file) or "research" (its research record).
    written_from: str | None = None


class ScriptChangedIn(Schema):
    claim_token: uuid.UUID
    body: str
    title: str | None = None
    hook: str | None = None
    # What GPT changed, in its words.
    reply: str


class ChatScriptChangeIn(ChatActionIn):
    body: str


def _get_script(request, script_id):
    from .models import ThoughtScript

    script = (
        ThoughtScript.objects.select_related("workspace", "idea", "recording")
        .filter(id=script_id, workspace_id=request.api_key.workspace_id)
        .first()
    )
    if script is None:
        raise Http404()
    return script


def _script_body(script) -> dict:
    from .models import ThoughtScript

    return {"script": thoughts.payload(ThoughtScript.objects.get(id=script.id))}


@router.post(
    "/outputs/{output_id}/script", response=dict, summary="Add the video script written from a Founder Thought"
)
def outputs_script(request, output_id: uuid.UUID, payload: OutputScriptIn):
    body = _output_outcome(
        request, "script", thoughts.script_written, output_id, payload.claim_token, payload.script, payload.written_from
    )
    script = thoughts.script_of(Idea.objects.get(id=body["idea"]["id"]))
    if script is not None:
        body["script"] = thoughts.payload(script)
    return body


@router.post("/thought-scripts/{script_id}/changed", response=dict, summary="Send the script GPT changed")
def thought_scripts_changed(request, script_id: uuid.UUID, payload: ScriptChangedIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    try:
        script = thoughts.changed(
            request.api_key.workspace,
            script_id,
            payload.claim_token,
            title=payload.title,
            hook=payload.hook,
            body=payload.body,
            reply=payload.reply,
        )
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.scripts.changed", target_id=script.id, status_code=200)
    return _script_body(script)


@router.post(
    "/thought-scripts/{script_id}/change-failed", response=dict, summary="Report that a change to a script wasn't made"
)
def thought_scripts_change_failed(request, script_id: uuid.UUID, payload: FailIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    try:
        script = thoughts.change_failed(request.api_key.workspace, script_id, payload.claim_token, payload.reason)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.scripts.change_failed", target_id=script.id, status_code=200)
    return _script_body(script)


@router.get("/thought-scripts/{script_id}/recording", summary="Download the owner's recording of a script")
def thought_scripts_recording(request, script_id: uuid.UUID):
    """The recording file, streamed. The Mac downloads it when it claims a ``video`` job."""
    from django.http import FileResponse

    enforce_http_rate_limits(request, is_write=False)
    _require_any(request, "claim_revisions")
    script = _get_script(request, script_id)
    asset = script.recording
    if asset is None or not asset.file:
        raise HttpError(404, "This script has no recording.")
    try:
        handle = asset.file.open("rb")
    except OSError as exc:
        raise HttpError(404, "The recording file isn't in storage.") from exc
    log_audit_entry(request, action="review.scripts.recording", target_id=script.id, status_code=200)
    response = FileResponse(handle, content_type=asset.mime_type or "application/octet-stream")
    response["Content-Disposition"] = f'attachment; filename="{asset.filename or "recording"}"'
    response["Content-Length"] = str(asset.file_size) if asset.file_size else response.get("Content-Length", "")
    return response


@router.post(
    "/thought-scripts/{script_id}/video-failed", response=dict, summary="Report that a recording wasn't edited"
)
def thought_scripts_video_failed(request, script_id: uuid.UUID, payload: FailIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    try:
        script = thoughts.video_failed(request.api_key.workspace, script_id, payload.claim_token, payload.reason)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.scripts.video_failed", target_id=script.id, status_code=200)
    return _script_body(script)


@router.post("/chat/thought-scripts/{script_id}/change", response=dict, summary="Send a change to a script to GPT")
def chat_script_change(request, script_id: uuid.UUID, payload: ChatScriptChangeIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    _, user, _ = _acting(request, payload.request_id)
    script = _get_script(request, script_id)
    try:
        script = thoughts.request_change(script, payload.body, user)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.chat.script_change", target_id=script.id, status_code=200)
    return {**_script_body(script), "outcome": "GPT makes the change on your Mac. The script waits for you after it."}


@router.post("/ideas/{idea_id}/argument", response=dict, summary="Report an idea's shared research and argument")
def ideas_argument(request, idea_id: uuid.UUID, payload: ArgumentIn):
    """The Mac reports the idea's topic folder and the argument gate's result (EXE-282 phase 6).

    ``failed`` fails every format written from the argument that isn't written yet, with the reason.
    """
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    idea = _get_idea(request, idea_id)
    try:
        ideas.argument_reported(
            request.api_key.workspace, idea, payload.status, folder=payload.folder, reason=payload.reason
        )
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.ideas.argument", target_id=idea.id, status_code=200)
    return {"idea": ideas.payload(_get_idea(request, idea_id))}


@router.post("/chat/ideas/{idea_id}/also", response=dict, summary="Produce a written idea as one more type")
def chat_idea_also(request, idea_id: uuid.UUID, payload: ChatAlsoIn):
    """ "Also produce the Apple post as a tweet": queues the type from the idea's shared argument (phase 6)."""
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    _origin, user, _perms_ = _acting(request, payload.request_id)
    idea = _get_idea(request, idea_id)
    try:
        ideas.produce(idea, payload.format, user, announce=False)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.chat.idea_also", target_id=idea.id, status_code=200)
    idea = _get_idea(request, idea_id)
    body = ideas.payload(idea)
    label = ideas.FORMAT_LABELS[payload.format].lower()
    return {"idea": body, "outputs": body["outputs"], "outcome": f"Queued the {label}. {ideas.also_note(idea)}"}


# ---------------------------------------------------------------------------
# Essays (EXE-282 phase 7)
# ---------------------------------------------------------------------------


class OutputEssayIn(Schema):
    claim_token: uuid.UUID
    # title, subtitle, body (Markdown), context, cartoon_media_id, cartoon_alt.
    essay: dict
    # The LinkedIn post that introduces the essay, which the Mac submitted to the Review board. Optional: an essay
    # arrives with both pieces, one, or neither (EXE-328). The owner produces a piece from the essay's page.
    intro_post_id: uuid.UUID | None = None
    # The tweet that introduces the essay: its text and context. Optional, as the post is.
    tweet: dict | None = None
    written_from: str | None = None
    # A piece the Mac was asked for and couldn't write, each as {"piece": "post" or "tweet", "reason": "..."}. The
    # essay is written without it, and its page offers Try again. A piece never asked for isn't listed.
    missing: list[dict] | None = None


class EssayPieceWrittenIn(Schema):
    claim_token: uuid.UUID
    # The tweet written again: its text and context. Or the ID of the post the Mac submitted to the Review board.
    tweet: dict | None = None
    intro_post_id: uuid.UUID | None = None


class EssayPieceFailedIn(Schema):
    claim_token: uuid.UUID
    reason: str


class ChatEssayPieceIn(ChatActionIn):
    piece: str


class EssayChangedIn(Schema):
    claim_token: uuid.UUID
    title: str
    subtitle: str = ""
    body: str
    reply: str


class EssayPublishedIn(Schema):
    substack_url: str
    medium_url: str = ""


class ChatEssayScheduleIn(ChatActionIn):
    at: dt.datetime | None = None


class ChatEssayChangeIn(ChatActionIn):
    body: str


def _get_essay(request, essay_id):
    from .models import Essay

    essay = (
        Essay.objects.select_related("workspace", "idea")
        .filter(id=essay_id, workspace_id=request.api_key.workspace_id)
        .first()
    )
    if essay is None:
        raise Http404()
    return essay


def _essay_body(essay) -> dict:
    from .models import Essay

    return {"essay": essays.payload(Essay.objects.get(id=essay.id))}


@router.post("/outputs/{output_id}/essay", response=dict, summary="Add the essay written from an idea")
def outputs_essay(request, output_id: uuid.UUID, payload: OutputEssayIn):
    """The essay, with the tweet and the LinkedIn post that introduce it when the Mac sends them. Both, one, or neither."""
    data = {
        "essay": payload.essay,
        "tweet": payload.tweet,
        "intro_post_id": payload.intro_post_id,
        "missing": payload.missing,
    }
    body = _output_outcome(request, "essay", essays.written, output_id, payload.claim_token, data, payload.written_from)
    from .models import IdeaOutput

    out = IdeaOutput.objects.select_related("essay").get(id=output_id)
    if out.essay_id:
        body["essay"] = essays.payload(out.essay)
    return body


@router.get("/essays", response=dict, summary="List the essays, with those being written")
def essays_list(request):
    enforce_http_rate_limits(request, is_write=False)
    _require_any(request, "submit_content", "claim_revisions")
    return {"essays": essays.chat_listing(request.api_key.workspace)}


@router.post("/essays/{essay_id}/changed", response=dict, summary="Send the essay GPT changed")
def essays_changed(request, essay_id: uuid.UUID, payload: EssayChangedIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    try:
        essay = essays.changed(
            request.api_key.workspace,
            essay_id,
            payload.claim_token,
            title=payload.title,
            subtitle=payload.subtitle,
            body=payload.body,
            reply=payload.reply,
        )
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.essays.changed", target_id=essay.id, status_code=200)
    return _essay_body(essay)


@router.post("/essays/{essay_id}/change-failed", response=dict, summary="Report that a change to an essay wasn't made")
def essays_change_failed(request, essay_id: uuid.UUID, payload: FailIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    try:
        essay = essays.change_failed(request.api_key.workspace, essay_id, payload.claim_token, payload.reason)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.essays.change_failed", target_id=essay.id, status_code=200)
    return _essay_body(essay)


def _publisher(essay):
    """Who a publish through the API acts as: the person who scheduled the essay, or the workspace's owner."""
    from apps.members.models import WorkspaceMembership

    if essay.decided_by_id:
        return essay.decided_by
    membership = (
        WorkspaceMembership.objects.filter(workspace_id=essay.workspace_id)
        .select_related("user")
        .order_by("workspace_role", "added_at")
        .filter(workspace_role=WorkspaceMembership.WorkspaceRole.OWNER)
        .first()
    )
    return membership.user if membership else None


@router.post(
    "/essays/{essay_id}/published",
    response=dict,
    summary="Save the essay's address and schedule the pieces the owner scheduled",
)
def essays_published(request, essay_id: uuid.UUID, payload: EssayPublishedIn):
    """The same step as "Published at" on the essay's page. Phase 8's Chrome step sends the address here."""
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    essay = _get_essay(request, essay_id)
    try:
        essay, outcomes = essays.published(
            essay, _publisher(essay), substack_url=payload.substack_url, medium_url=payload.medium_url
        )
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.essays.published", target_id=essay.id, status_code=200)
    return {**_essay_body(essay), "outcomes": outcomes}


class EssayJobDoneIn(Schema):
    claim_token: uuid.UUID
    # draft_url, scheduled_at (ISO 8601 with its zone), unscheduled, cartoon_missing, public_url, story_url,
    # edit_url, picture_missing, canonical.
    result: dict = {}


class EssayJobFailIn(Schema):
    claim_token: uuid.UUID
    reason: str
    step: str = ""
    result: dict = {}


class ChatEssayMediumIn(ChatActionIn):
    on: bool = True
    today: bool = False


def _essay_job_outcome(request, action, fn, *args, **kwargs):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    try:
        job = fn(request.api_key.workspace, *args, **kwargs)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action=f"review.essay_jobs.{action}", target_id=job.id, status_code=200)
    return {"job": {"id": str(job.id), "kind": job.kind, "status": job.status}, **_essay_body(job.essay)}


@router.post("/essay-jobs/{job_id}/done", response=dict, summary="Report that a Substack or Medium job finished")
def essay_jobs_done(request, job_id: uuid.UUID, payload: EssayJobDoneIn):
    """Phase 8. A Substack job reports the draft's address and the time it read back; the hub refuses a time that
    isn't the essay's time and records the job as failed. A check reports after ``/published``. Medium reports the
    story's address."""
    return _essay_job_outcome(request, "done", essay_publishing.done, job_id, payload.claim_token, payload.result)


@router.post("/essay-jobs/{job_id}/fail", response=dict, summary="Report that a Substack or Medium job didn't finish")
def essay_jobs_fail(request, job_id: uuid.UUID, payload: EssayJobFailIn):
    """Phase 8. ``step`` is where the job stopped. A check of the public page runs three times, ten minutes apart,
    before the alert."""
    return _essay_job_outcome(
        request,
        "fail",
        essay_publishing.failed,
        job_id,
        payload.claim_token,
        reason=payload.reason,
        step=payload.step,
        result=payload.result,
    )


@router.get("/essays/{essay_id}/cartoon", response=dict, summary="The essay's cartoon, for the Mac's browser step")
def essays_cartoon(request, essay_id: uuid.UUID):
    """The cartoon as base64, with its file name and type. The Mac saves it in the browser step's own folder and
    uploads it to the Substack draft."""
    import base64

    enforce_http_rate_limits(request, is_write=False)
    _require_any(request, "claim_revisions")
    essay = _get_essay(request, essay_id)
    if not essay.cartoon_id or not essay.cartoon.file:
        raise HttpError(404, "This essay has no cartoon.")
    try:
        with essay.cartoon.file.open("rb") as handle:
            data = handle.read()
    except OSError as exc:
        raise HttpError(404, "The cartoon file isn't in storage.") from exc
    name = essay.cartoon.filename or essay.cartoon.file.name.rsplit("/", 1)[-1] or "cartoon.png"
    return {
        "filename": name,
        "mime_type": essay.cartoon.mime_type or "image/png",
        "alt_text": essay.cartoon_alt,
        "base64": base64.b64encode(data).decode(),
    }


@router.post("/chat/essays/{essay_id}/publishing-retry", response=dict, summary="Try Substack or Medium again")
def chat_essay_publishing_retry(request, essay_id: uuid.UUID, payload: ChatActionIn):
    """ "Try Substack again": queue the essay's failed Substack job once more."""
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    _, user, _ = _acting(request, payload.request_id)
    essay = _get_essay(request, essay_id)
    try:
        essay_publishing.retry_latest(essay, user, family="substack")
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.chat.essay_publishing_retry", target_id=essay.id, status_code=200)
    return {**_essay_body(essay), "outcome": "Your Mac tries Substack again within a minute when it's on."}


@router.post("/chat/essays/{essay_id}/medium", response=dict, summary="Turn Medium on or off for an essay")
def chat_essay_medium(request, essay_id: uuid.UUID, payload: ChatEssayMediumIn):
    """ "Don't put this essay on Medium" (``on`` false), or "import the essay to Medium today" (``today``)."""
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    _, user, _ = _acting(request, payload.request_id)
    essay = _get_essay(request, essay_id)
    try:
        outcome = essay_publishing.set_medium(essay, payload.on, today=payload.today, user=user)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.chat.essay_medium", target_id=essay.id, status_code=200)
    return {**_essay_body(essay), "outcome": outcome}


@router.post("/essays/{essay_id}/pieces/{job_id}/written", response=dict, summary="Send a piece written again")
def essays_piece_written(request, essay_id: uuid.UUID, job_id: uuid.UUID, payload: EssayPieceWrittenIn):
    """The Mac wrote a missing introduction piece again: the tweet, or the post it submitted."""
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    data = {"tweet": payload.tweet, "intro_post_id": str(payload.intro_post_id) if payload.intro_post_id else None}
    try:
        essay = essays.piece_written(request.api_key.workspace, essay_id, job_id, payload.claim_token, data)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.essays.piece_written", target_id=job_id, status_code=200)
    return _essay_body(essay)


@router.post("/essays/{essay_id}/pieces/{job_id}/failed", response=dict, summary="Report a piece not written again")
def essays_piece_failed(request, essay_id: uuid.UUID, job_id: uuid.UUID, payload: EssayPieceFailedIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    try:
        essay = essays.piece_failed(request.api_key.workspace, essay_id, job_id, payload.claim_token, payload.reason)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.essays.piece_failed", target_id=job_id, status_code=200)
    return _essay_body(essay)


@router.post("/chat/essays/{essay_id}/piece", response=dict, summary="Produce an essay's post or tweet")
def chat_essay_piece(request, essay_id: uuid.UUID, payload: ChatEssayPieceIn):
    """ "Write a tweet for the essay": queue the piece for the Mac, never asked for or written again."""
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    _, user, _ = _acting(request, payload.request_id)
    essay = _get_essay(request, essay_id)
    try:
        essays.retry_piece(essay, payload.piece, user)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.chat.essay_piece", target_id=essay.id, status_code=200)
    word = essays.PIECE_WORDS.get(payload.piece, payload.piece)
    return {
        **_essay_body(essay),
        "outcome": f'Your Mac writes the {word} for "{essay.title}" within a minute when it\'s on. '
        "It reuses the essay and its cartoon.",
    }


@router.post("/chat/essays/{essay_id}/schedule", response=dict, summary="Schedule an essay, at the default or a time")
def chat_essay_schedule(request, essay_id: uuid.UUID, payload: ChatEssayScheduleIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    _, user, _ = _acting(request, payload.request_id)
    essay = _get_essay(request, essay_id)
    try:
        essay = essays.schedule(essay, user, at=payload.at)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.chat.essay_schedule", target_id=essay.id, status_code=200)
    when = essays.posting_days.when_label(essay.scheduled_at)
    return {**_essay_body(essay), "outcome": f'The essay "{essay.title}" is scheduled for {when}'}


@router.post("/chat/essays/{essay_id}/unschedule", response=dict, summary="Take an essay off the schedule")
def chat_essay_unschedule(request, essay_id: uuid.UUID, payload: ChatActionIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    _acting(request, payload.request_id)
    essay = _get_essay(request, essay_id)
    try:
        essay = essays.unschedule(essay)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.chat.essay_unschedule", target_id=essay.id, status_code=200)
    return {**_essay_body(essay), "outcome": f'The essay "{essay.title}" is back in review with no time.'}


@router.post("/chat/essays/{essay_id}/change", response=dict, summary="Send a change to an essay to GPT")
def chat_essay_change(request, essay_id: uuid.UUID, payload: ChatEssayChangeIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    _, user, _ = _acting(request, payload.request_id)
    essay = _get_essay(request, essay_id)
    try:
        essay = essays.request_change(essay, payload.body, user)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.chat.essay_change", target_id=essay.id, status_code=200)
    return {**_essay_body(essay), "outcome": "GPT makes the change on your Mac. The essay waits for review after it."}


# ---------------------------------------------------------------------------
# An essay's argument, approved before the essay is written (EXE-282, 8 December 2026)
# ---------------------------------------------------------------------------


class ArgumentDraftedIn(Schema):
    claim_token: uuid.UUID
    # The argument as Markdown: the text the owner reads, edits, and approves.
    text: str
    # GPT's argument as fields: claim, opening, points with their evidence, counterargument, answer, ending.
    structured: dict | None = None
    # The sources and the checks the Mac ran on the evidence.
    context: dict | None = None


class ArgumentRevisedIn(Schema):
    claim_token: uuid.UUID
    text: str
    reply: str
    structured: dict | None = None


class ChatArgumentChangeIn(ChatActionIn):
    body: str


def _get_argument(request, argument_id):
    from .models import EssayArgument

    arg = (
        EssayArgument.objects.select_related("output", "idea", "workspace")
        .filter(id=argument_id, workspace_id=request.api_key.workspace_id)
        .first()
    )
    if arg is None:
        raise Http404()
    return arg


def _argument_body(arg) -> dict:
    from .models import EssayArgument

    return {"argument": essay_arguments.payload(EssayArgument.objects.select_related("output").get(id=arg.id))}


def _argument_outcome(request, action, fn, *args, **kwargs):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    try:
        arg = fn(request.api_key.workspace, *args, **kwargs)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action=f"review.essay_arguments.{action}", target_id=arg.id, status_code=200)
    return _argument_body(arg)


@router.post("/essay-arguments/{argument_id}/drafted", response=dict, summary="Send the argument GPT drafted")
def essay_arguments_drafted(request, argument_id: uuid.UUID, payload: ArgumentDraftedIn):
    """The Mac drafted an essay's argument. It waits for the owner, and nothing is written until he approves it."""
    return _argument_outcome(
        request,
        "drafted",
        essay_arguments.drafted,
        argument_id,
        payload.claim_token,
        text=payload.text,
        structured=payload.structured,
        context=payload.context,
    )


@router.post("/essay-arguments/{argument_id}/revised", response=dict, summary="Send the argument GPT changed")
def essay_arguments_revised(request, argument_id: uuid.UUID, payload: ArgumentRevisedIn):
    return _argument_outcome(
        request,
        "revised",
        essay_arguments.revised,
        argument_id,
        payload.claim_token,
        text=payload.text,
        reply=payload.reply,
        structured=payload.structured,
    )


@router.post("/essay-arguments/{argument_id}/fail", response=dict, summary="Report that an argument job didn't finish")
def essay_arguments_fail(request, argument_id: uuid.UUID, payload: FailIn):
    """A draft that wasn't made fails the argument, with Try again. A change that wasn't made leaves it as it was."""
    return _argument_outcome(
        request, "fail", essay_arguments.report_failed, argument_id, payload.claim_token, payload.reason
    )


@router.post("/chat/essay-arguments/{argument_id}/approve", response=dict, summary="Approve an essay's argument")
def chat_argument_approve(request, argument_id: uuid.UUID, payload: ChatActionIn):
    """ "Approve the argument for 3": the essay is written from it now. Nothing is scheduled."""
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    _, user, _ = _acting(request, payload.request_id)
    arg = _get_argument(request, argument_id)
    try:
        arg = essay_arguments.approve(arg, user)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.chat.argument_approve", target_id=arg.id, status_code=200)
    return {
        **_argument_body(arg),
        "outcome": "Approved.",
    }


@router.post("/chat/essay-arguments/{argument_id}/change", response=dict, summary="Send a change to an argument")
def chat_argument_change(request, argument_id: uuid.UUID, payload: ChatArgumentChangeIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    _, user, _ = _acting(request, payload.request_id)
    arg = _get_argument(request, argument_id)
    try:
        arg = essay_arguments.request_change(arg, payload.body, user)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.chat.argument_change", target_id=arg.id, status_code=200)
    return {**_argument_body(arg), "outcome": "GPT changes the argument on your Mac. It waits for you after that."}


@router.post("/outputs/{output_id}/fail", response=dict, summary="Report that a format of an idea wasn't written")
def outputs_fail(request, output_id: uuid.UUID, payload: OutputFailIn):
    if payload.claim_token is None and payload.request_id is None:
        raise HttpError(422, "Send the claim_token of the write job, or the request_id of the chat request.")
    return _output_outcome(
        request,
        "fail",
        ideas.output_failed,
        output_id,
        payload.reason,
        claim_token=payload.claim_token,
        request_id=payload.request_id,
    )


# ---------------------------------------------------------------------------
# Tweets: written on the Mac, reviewed on the Tweets page, posted by the Mac
# ---------------------------------------------------------------------------


class TweetsIn(Schema):
    tweets: list[dict]
    announce: str = ""


class TweetPostedIn(Schema):
    claim_token: uuid.UUID
    url: str = ""


class TweetRewrittenIn(Schema):
    claim_token: uuid.UUID
    text: str
    context: dict | None = None
    image_base64: str | None = None


@router.post("/tweets", response=dict, summary="Add written tweets to the Tweets page")
def tweets_submit(request, payload: TweetsIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "submit_content")
    workspace = request.api_key.workspace
    try:
        result = tweets.submit(workspace, payload.tweets)
    except ReviewError as exc:
        _raise(exc)
    if payload.announce.strip() and result["created"]:
        chat.agent_message(workspace, payload.announce, changed=True)
    log_audit_entry(request, action="review.tweets.submit", target_id=None, status_code=200)
    return {"created": result["created"], "tweets": [tweets.payload(t) for t in result["tweets"]]}


@router.get("/tweets", response=dict, summary="List the tweets of the last two weeks")
def tweets_list(request):
    enforce_http_rate_limits(request, is_write=False)
    _require_any(request, "submit_content", "claim_revisions")
    return {"tweets": [tweets.payload(t) for t in tweets.listing(request.api_key.workspace)]}


@router.post("/tweets/claim", response=dict, summary="Claim the next tweet to post or rewrite")
def tweets_claim(request):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    claimed = tweets.claim_next(request.api_key.workspace)
    if claimed is None:
        return {"job": None}
    kind, tweet = claimed
    log_audit_entry(request, action=f"review.tweets.claim_{kind}", target_id=tweet.id, status_code=200)
    return {"job": tweet_job_body(kind, tweet)}


def tweet_job_body(kind: str, tweet) -> dict:
    return {"kind": kind, "claim_token": str(tweet.claim_token), "tweet": tweets.claim_payload(tweet)}


def _tweet_outcome(request, action, fn, *args):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    try:
        tweet = fn(request.api_key.workspace, *args)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action=f"review.tweets.{action}", target_id=tweet.id, status_code=200)
    return {"tweet": tweets.payload(tweet)}


@router.post("/tweets/{tweet_id}/posted", response=dict, summary="Report that a tweet is on X")
def tweets_posted(request, tweet_id: uuid.UUID, payload: TweetPostedIn):
    return _tweet_outcome(request, "posted", tweets.posted, tweet_id, payload.claim_token, payload.url)


@router.post("/tweets/{tweet_id}/post-failed", response=dict, summary="Report that a tweet wasn't posted")
def tweets_post_failed(request, tweet_id: uuid.UUID, payload: FailIn):
    return _tweet_outcome(request, "post_failed", tweets.post_failed, tweet_id, payload.claim_token, payload.reason)


@router.post("/tweets/{tweet_id}/rewritten", response=dict, summary="Answer a requested change with the new tweet")
def tweets_rewritten(request, tweet_id: uuid.UUID, payload: TweetRewrittenIn):
    return _tweet_outcome(
        request,
        "rewritten",
        tweets.rewritten,
        tweet_id,
        payload.claim_token,
        payload.text,
        payload.context,
        payload.image_base64,
    )


@router.post("/tweets/{tweet_id}/rewrite-failed", response=dict, summary="Report that a change wasn't made")
def tweets_rewrite_failed(request, tweet_id: uuid.UUID, payload: FailIn):
    return _tweet_outcome(
        request, "rewrite_failed", tweets.rewrite_failed, tweet_id, payload.claim_token, payload.reason
    )


# ---------------------------------------------------------------------------
# Replies: funny replies to larger accounts' posts, copied and posted by the owner (EXE-332)
# ---------------------------------------------------------------------------


class ReplyReadIn(Schema):
    # [{"name": "tier1", "handles": ["Hedgeweek", "iinews"]}], in the order to read them.
    groups: list[dict]
    # The most post reads this request may spend. The daily ceiling applies to all requests together.
    budget: int | None = None
    # Only posts after this time (ISO, within 7 days). Default: 18 hours ago.
    start_time: str | None = None
    # Posts an earlier slot already returned.
    seen_ids: list[str] | None = None


class RepliesIn(Schema):
    replies: list[dict]
    announce: str = ""


class ReplyRewrittenIn(Schema):
    claim_token: uuid.UUID
    text: str
    alternatives: list[str] | None = None
    context: dict | None = None


@router.post("/replies/read-posts", response=dict, summary="Read recent original posts of some handles")
def replies_read_posts(request, payload: ReplyReadIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "submit_content")
    try:
        result = reply_reads.read_recent(
            request.api_key.workspace,
            payload.groups,
            budget=payload.budget,
            start_time=payload.start_time,
            seen_ids=payload.seen_ids,
        )
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.replies.read_posts", target_id=None, status_code=200)
    return result


@router.post("/replies", response=dict, summary="Add written replies to the Replies tab")
def replies_submit(request, payload: RepliesIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "submit_content")
    workspace = request.api_key.workspace
    try:
        result = replies.submit(workspace, payload.replies)
    except ReviewError as exc:
        _raise(exc)
    if payload.announce.strip() and result["created"]:
        chat.agent_message(workspace, payload.announce, changed=True)
    log_audit_entry(request, action="review.replies.submit", target_id=None, status_code=200)
    return {
        "created": result["created"],
        "refused": result["refused"],
        "replies": [replies.payload(r) for r in result["replies"]],
    }


@router.get("/replies", response=dict, summary="List the replies of the last two weeks")
def replies_list(request):
    enforce_http_rate_limits(request, is_write=False)
    _require_any(request, "submit_content", "claim_revisions")
    return {"replies": [replies.payload(r) for r in replies.listing(request.api_key.workspace)]}


@router.post("/replies/claim", response=dict, summary="Claim the next reply to rewrite")
def replies_claim(request):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    reply = replies.claim_next(request.api_key.workspace)
    if reply is None:
        return {"job": None}
    log_audit_entry(request, action="review.replies.claim_rewrite", target_id=reply.id, status_code=200)
    return {"job": replies.job_body(reply)}


def _reply_outcome(request, action, fn, *args):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    try:
        reply = fn(request.api_key.workspace, *args)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action=f"review.replies.{action}", target_id=reply.id, status_code=200)
    return {"reply": replies.payload(reply)}


@router.post("/replies/{reply_id}/rewritten", response=dict, summary="Answer a requested change with the new reply")
def replies_rewritten(request, reply_id: uuid.UUID, payload: ReplyRewrittenIn):
    return _reply_outcome(
        request,
        "rewritten",
        replies.rewritten,
        reply_id,
        payload.claim_token,
        payload.text,
        payload.alternatives,
        payload.context,
    )


@router.post("/replies/{reply_id}/rewrite-failed", response=dict, summary="Report that a reply change wasn't made")
def replies_rewrite_failed(request, reply_id: uuid.UUID, payload: FailIn):
    return _reply_outcome(
        request, "rewrite_failed", replies.rewrite_failed, reply_id, payload.claim_token, payload.reason
    )


# ---------------------------------------------------------------------------
# The Questions page of Founder Thoughts (EXE-331)
# ---------------------------------------------------------------------------


class FounderCardsIn(Schema):
    # Each card: key, question, and optionally call_date (2026-12-14) and source.
    cards: list[dict]


class FounderAnswerPlacedIn(Schema):
    claim_token: uuid.UUID
    format: str
    title: str
    # Exact words from his answer that carry the point.
    quote: str
    observation: str
    angle: str = ""
    why_it_matters: str = ""
    reason: str = ""
    # His answer as the writers receive it, when the Mac took the paying client's name out of it.
    notes: str = ""


@router.post("/founder-cards", response=dict, summary="Add questions made from calls to the Questions page")
def founder_cards_submit(request, payload: FounderCardsIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "submit_content")
    try:
        created = founder_cards.submit_calls(request.api_key.workspace, payload.cards)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.founder_cards.submit", target_id=None, status_code=200)
    return {"created": created}


@router.get("/founder-cards", response=dict, summary="List the questions made from calls, with the closed ones")
def founder_cards_list(request):
    enforce_http_rate_limits(request, is_write=False)
    _require_any(request, "submit_content", "claim_revisions")
    return {"cards": founder_cards.listing(request.api_key.workspace)}


def _answer_outcome(request, action, fn, *args, **kwargs):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    try:
        answer = fn(request.api_key.workspace, *args, **kwargs)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action=f"review.founder_answers.{action}", target_id=answer.id, status_code=200)
    return {"answer": founder_cards.payload(answer)}


@router.post("/founder-answers/{answer_id}/placed", response=dict, summary="Queue the writing of an answer")
def founder_answers_placed(request, answer_id: uuid.UUID, payload: FounderAnswerPlacedIn):
    data = payload.dict()
    return _answer_outcome(request, "placed", founder_cards.placed, answer_id, data.pop("claim_token"), data)


@router.post("/founder-answers/{answer_id}/fail", response=dict, summary="Report that an answer got no format")
def founder_answers_fail(request, answer_id: uuid.UUID, payload: FailIn):
    return _answer_outcome(request, "failed", founder_cards.failed, answer_id, payload.claim_token, payload.reason)


# ---------------------------------------------------------------------------
# One claim call for every job, and the checks on a direct edit (EXE-282)
# ---------------------------------------------------------------------------


class JobClaimIn(Schema):
    # The kinds the worker takes now. Leave it out for every kind. The worker
    # leaves out "revision" while the daily ideas research holds its lock.
    kinds: list[str] | None = None
    # The kind the worker received last. The hub starts looking at the kind after it.
    after: str | None = None
    producer: str | None = None
    type: str | None = None
    claim_seconds: int | None = None
    chat_claim_seconds: int | None = None
    check_claim_seconds: int | None = None
    write_claim_seconds: int | None = None
    # True from a Mac that writes every format of an idea from one argument file (EXE-282 phase 6). Such a Mac
    # gets no format that waits for the file. An older Mac sends none.
    shared_argument: bool = False
    # True from a Mac that writes essays (EXE-282 phase 7). Only such a Mac gets an essay as a write job.
    essays: bool = False
    # The Mac's essay publishing settings (EXE-282 phase 8): substack_url, medium_account, config_file. Only a Mac
    # that names a Substack publication here gets a publish job. An empty substack_url keeps the manual handoff.
    essay_publish: dict | None = None
    # True from a Mac that writes a Founder Thought's video script and edits its recording (EXE-329). Only such a
    # Mac gets a script as a write job, and the kinds "script" and "video". An older Mac sends none.
    scripts: bool = False


class CheckResultIn(Schema):
    claim_token: uuid.UUID
    warnings: list[str] = []
    # False when the post's run folder isn't on the Mac, so only the length ran.
    sources_available: bool | None = None


@router.post("/jobs/claim", response=dict, summary="Claim the next job of any kind: chat, tweet, revision, or check")
def jobs_claim(request, payload: JobClaimIn):
    """One call per cycle for the Mac review worker. The kinds take turns, starting after ``after``.

    Answers ``{"job": null}`` when nothing is waiting, or ``{"job": {"kind": ..., ...}}`` with the
    body that kind's own claim call returns: ``chat`` carries ``request``, ``history``, and
    ``workspace``; ``tweet`` carries ``job``; ``revision`` carries ``revision``, ``item``,
    ``current_version``, ``thread``, and ``rules``; ``check`` carries ``check``; ``write`` carries
    ``output`` (with its ``claim_token``) and ``idea`` (with its research); ``script`` carries ``script`` (with its
    ``claim_token``), ``change``, and ``topic_folder``; ``video`` carries ``video`` (its ``id``, ``kind``
    ``produce``, ``claim_token``, ``script``, ``recording``, and ``submit``); ``essay`` carries ``essay`` (with its
    ``claim_token`` and ``context``), ``change``, and ``topic_folder``; ``piece`` carries ``job`` (the piece
    and its ``claim_token``), ``essay`` (with its cartoon), ``idea``, and ``topic_folder``; ``argument`` carries
    ``action`` (``draft`` or ``revise``), ``argument`` (with its ``claim_token`` and present text), ``change``,
    ``output``, and ``idea``; ``answer`` carries ``answer`` (his words and the question, with its ``claim_token``). A
    ``write`` job for an essay carries ``essay_argument``, the approved argument.
    """
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    unknown = sorted(set(payload.kinds or []) - set(jobs.KINDS))
    if unknown:
        raise HttpError(422, f"Unknown job kinds: {', '.join(unknown)}. The kinds are {', '.join(jobs.KINDS)}.")
    workspace = request.api_key.workspace
    if payload.essay_publish is not None:
        essay_publishing.record_setup(workspace, payload.essay_publish)
    claimed = jobs.claim_next(
        workspace,
        allowed_account_ids=_allowed_ids(request),
        kinds=payload.kinds,
        after=payload.after,
        producer=payload.producer,
        content_type=payload.type,
        revision_claim_seconds=payload.claim_seconds,
        chat_claim_seconds=payload.chat_claim_seconds,
        check_claim_seconds=payload.check_claim_seconds,
        write_claim_seconds=payload.write_claim_seconds,
        shared_argument=payload.shared_argument,
        essays_enabled=payload.essays,
        essay_publish=payload.essay_publish,
        scripts_enabled=payload.scripts,
    )
    if claimed is None:
        return {"job": None}
    kind, value = claimed
    if kind == "chat":
        body, target = chat_claim_body(workspace, value), value.id
    elif kind == "tweet":
        tweet_kind, tweet = value
        body, target = {"job": tweet_job_body(tweet_kind, tweet)}, tweet.id
    elif kind == "revision":
        body, target = revision_claim_body(value), value.id
    elif kind == "write":
        body, target = ideas.write_job_body(value), value.id
    elif kind == "essay":
        body, target = essays.change_job_body(value), value.id
    elif kind == "publish":
        body, target = essay_publishing.job_body(value), value.id
    elif kind == "piece":
        body, target = essays.piece_job_body(value), value.id
    elif kind == "argument":
        body, target = essay_arguments.job_body(value), value.id
    elif kind == "script":
        body, target = thoughts.change_job_body(value), value.id
    elif kind == "video":
        body, target = thoughts.video_job_body(value), value.id
    elif kind == "answer":
        body, target = founder_cards.job_body(value), value.id
    elif kind == "reply":
        body, target = {"job": replies.job_body(value)}, value.id
    else:
        body, target = {"check": edits.payload(value)}, value.id
    log_audit_entry(request, action=f"review.jobs.claim_{kind}", target_id=target, status_code=200)
    return {"job": {"kind": kind, **body}}


def _check_outcome(request, action, fn, *args, **kwargs):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    try:
        check = fn(request.api_key.workspace, *args, **kwargs)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action=f"review.checks.{action}", target_id=check.id, status_code=200)
    return {"check": edits.payload(check), "status": check.status}


@router.post("/checks/{check_id}/result", response=dict, summary="Report the checks on a direct edit")
def checks_result(request, check_id: uuid.UUID, payload: CheckResultIn):
    return _check_outcome(
        request,
        "result",
        edits.report,
        check_id,
        payload.claim_token,
        warnings=payload.warnings,
        sources_available=payload.sources_available,
    )


@router.post("/checks/{check_id}/fail", response=dict, summary="Report that the checks on a direct edit didn't run")
def checks_fail(request, check_id: uuid.UUID, payload: FailIn):
    return _check_outcome(request, "fail", edits.fail, check_id, payload.claim_token, payload.reason)


# ---------------------------------------------------------------------------
# The Show board: guest interviews and solo videos
# ---------------------------------------------------------------------------


class ShowCardsIn(Schema):
    # Each card: {key, kind: "guest" | "solo", title, summary, details, links?}.
    cards: list[dict]


class ShowCardUpdateIn(Schema):
    # A stage key ("reach_out") or its label ("Reach out"). Leave a field out to keep it.
    stage: str | None = None
    summary: str | None = None
    details: dict | str | None = None
    links: list[dict] | None = None
    draft: str | None = None
    note: str | None = None
    # Topic evidence and drafted title options. The owner picks the title on the hub; the Mac never sets that pick.
    title_plan: dict | None = None


class ShowJobClaimIn(Schema):
    claim_seconds: int | None = None


class ShowJobDoneIn(Schema):
    ok: bool
    note: str = ""
    # The claim_token from the claim. When it is sent, a job claimed again by another run refuses the result.
    claim_token: uuid.UUID | None = None


@router.post("/show/cards", response=dict, summary="Put cards in the Ideas column of the Show board")
def show_cards_submit(request, payload: ShowCardsIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "submit_content")
    try:
        result = show.submit(request.api_key.workspace, payload.cards)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.show.submit", target_id=None, status_code=200)
    return {
        "created": result["created"],
        "existing": result["existing"],
        "cards": [show.payload(c) for c in result["cards"]],
    }


@router.get("/show/cards", response=dict, summary="List the cards on the Show board")
def show_cards_list(request):
    enforce_http_rate_limits(request, is_write=False)
    _require_any(request, "submit_content", "claim_revisions")
    cards = show.listing(request.api_key.workspace)
    return {"cards": [show.payload(c) for c in cards], "stages": show.stages()}


@router.post("/show/cards/{card_id}/update", response=dict, summary="Change a card on the Show board, or move it")
def show_card_update(request, card_id: uuid.UUID, payload: ShowCardUpdateIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "submit_content", "claim_revisions")
    workspace = request.api_key.workspace
    try:
        card = show.update(show.get(workspace, card_id), payload.dict(exclude_unset=True))
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.show.update", target_id=card.id, status_code=200)
    return {"card": show.payload(show.get(workspace, card.id))}


@router.post("/show/jobs/claim", response=dict, summary="Claim the next job for a card on the Show board")
def show_jobs_claim(request, payload: ShowJobClaimIn | None = None):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    job = show.claim_next(request.api_key.workspace, payload.claim_seconds if payload else None)
    if job is None:
        return {"job": None}
    log_audit_entry(request, action=f"review.show.claim_{job.kind}", target_id=job.id, status_code=200)
    return {"job": show.claim_payload(job)}


@router.post("/show/jobs/{job_id}/done", response=dict, summary="Report the result of a claimed Show board job")
def show_jobs_done(request, job_id: uuid.UUID, payload: ShowJobDoneIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "claim_revisions")
    workspace = request.api_key.workspace
    try:
        job = show.finish(workspace, job_id, ok=payload.ok, note=payload.note, claim_token=payload.claim_token)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.show.done", target_id=job.id, status_code=200)
    return {"job": show.job_payload(job), "card": show.payload(show.get(workspace, job.card_id))}


# ---------------------------------------------------------------------------
# The control center snapshot (EXE-298)
# ---------------------------------------------------------------------------


@router.post("/control/snapshot", response={201: dict}, summary="Store the control center snapshot")
def control_snapshot(request, payload: Body[dict]):
    """The Mac posts one snapshot every five minutes. The newest replaces the one on the page. The hub keeps the last 20."""
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "publish_control_snapshot")
    try:
        snap = control.store(request.api_key.workspace, payload, size=len(request.body))
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.control.snapshot", target_id=snap.id, status_code=201)
    return 201, {
        "id": str(snap.id),
        "as_of": snap.as_of.isoformat(),
        "received_at": snap.received_at.isoformat(),
        "state": snap.state_token,
    }


class ControlResultIn(Schema):
    status: str
    reason: str = ""


@router.get("/control/requests", response=dict, summary="List the control center changes the Mac has not applied")
def control_requests_pending(request):
    """Pending changes (kinds ``stall``, ``goal_target``, ``test_approve``, ``test_drop``, ``test_keep``), oldest first. The Mac applies each and answers with ``/control/requests/{id}/result``."""
    enforce_http_rate_limits(request, is_write=False)
    _require_any(request, "apply_control_requests")
    return {"requests": [control.request_payload(r) for r in control.pending_requests(request.api_key.workspace)]}


@router.post("/control/requests/{request_id}/result", response=dict, summary="Answer one control center change")
def control_request_result(request, request_id: uuid.UUID, payload: ControlResultIn):
    enforce_http_rate_limits(request, is_write=True)
    _require_any(request, "apply_control_requests")
    try:
        req = control.record_result(request.api_key.workspace, request_id, payload.status, payload.reason)
    except ReviewError as exc:
        _raise(exc)
    log_audit_entry(request, action="review.control.result", target_id=req.id, status_code=200)
    return {"id": str(req.id), "status": req.status}
