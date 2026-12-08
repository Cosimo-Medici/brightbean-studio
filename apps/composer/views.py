"""Views for the Post Composer (F-2.1)."""

import contextlib
import json
import logging
import re
import uuid

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models, transaction
from django.http import FileResponse, Http404, HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.common.validators import (
    parse_and_truncate_tag_string,
)
from apps.media_library.models import MediaAsset
from apps.media_library.validators import ALLOWED_MIME_TYPES, get_accepted_file_types, sniff_mime
from apps.members.decorators import membership_permissions, require_permission
from apps.members.models import WorkspaceMembership
from apps.workspaces.models import Workspace

from .models import (
    Idea,
    IdeaGroup,
    IdeaMedia,
    PlatformPost,
    Tag,
)
from .status import READONLY_STATUSES, derive_post_status

logger = logging.getLogger(__name__)


# Shown when every posting slot within the lookahead horizon is already taken.


def _get_workspace(request, workspace_id):
    """Resolve workspace and enforce membership check."""
    workspace = get_object_or_404(Workspace, id=workspace_id)
    if not request.user.is_authenticated:
        raise PermissionDenied("Authentication required.")
    has_membership = WorkspaceMembership.objects.filter(
        user=request.user,
        workspace=workspace,
    ).exists()
    if not has_membership:
        raise PermissionDenied("You are not a member of this workspace.")
    return workspace


def _children_are_locked(children):
    """Whether every one of ``children`` is published or mid-publish.

    The *server's* rule, used by the save and autosave endpoints: a row in
    ``PROTECTED_STATUSES`` can no longer be written, so when they all are there
    is nothing left to save. Deliberately narrower than
    ``_children_are_readonly`` — see there.
    """
    return bool(children) and all(pp.status in PlatformPost.PROTECTED_STATUSES for pp in children)


def _children_are_readonly(children):
    """Whether the composer should stop *offering* to change ``children``.

    The *UI's* rule, and wider than ``_children_are_locked``: a
    partially-published post still holds a writable failed child, so the server
    keeps accepting scoped writes to it, but the aggregate is a finished
    publish and the action bar steps back and points at Clone instead.

    The two rules disagree on exactly that case, on purpose. The UI is the
    stricter side, so the asymmetry only ever hides an affordance — it never
    lets a write through that ``_children_are_locked`` would refuse. Change one
    and you almost certainly need to think about the other.
    """
    return derive_post_status([pp.status for pp in children]) in READONLY_STATUSES


# save_post actions that hand children straight to the publisher. Submit and
# resubmit only start a review, so they are not among them.
# A child in one of these has been through review, or is already committed.


# Actions that commit a post to publishing. A draft may still be waiting for
# its media, so saving one is never blocked on it.


def _save_version(post, user):
    """Create a PostVersion snapshot."""
    from .services import save_post_version

    return save_post_version(post, user)


# Outcomes the publisher records, never editorial choices. A hand-set
# ``published`` stamps ``published_at`` on a post no platform ever received.


_RANGE_HEADER_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


# Response chunk size for streamed media. Matches _RangeFileIterator's default
# so the local and object-storage paths behave alike.
_STREAM_CHUNK_SIZE = 64 * 1024


def _iter_and_close(body, chunk_size=_STREAM_CHUNK_SIZE):
    """Yield an object-storage body's chunks, closing it however iteration ends.

    botocore's ``StreamingBody.iter_chunks`` is a bare ``while True: yield``
    with no ``try/finally``, and Django only registers *this* generator's
    ``close`` on the response — so closing the response unwinds the generator
    without ever calling ``StreamingBody.close()``, and the underlying urllib3
    connection is never returned to the pool. A seeking ``<video>`` aborts range
    requests constantly, which is exactly how a pool of 10 runs dry.
    """
    try:
        yield from body.iter_chunks(chunk_size)
    finally:
        with contextlib.suppress(Exception):
            body.close()


# Frame-picker filmstrips are derived from immutable bytes, so this only bounds
# how long a cache entry squats on memory, not how stale it can get.


class _RangeFileIterator:
    """Iterate a bounded byte window of an already-positioned file handle."""

    def __init__(self, file_handle, remaining, chunk_size=64 * 1024):
        self.file_handle = file_handle
        self.remaining = remaining
        self.chunk_size = chunk_size

    def __iter__(self):
        return self

    def __next__(self):
        if self.remaining <= 0:
            raise StopIteration
        data = self.file_handle.read(min(self.chunk_size, self.remaining))
        if not data:
            raise StopIteration
        self.remaining -= len(data)
        return data

    def close(self):
        if hasattr(self.file_handle, "close"):
            self.file_handle.close()


@login_required
@require_GET
def media_stream(request, workspace_id, asset_id):
    """Stream a media asset through the app's own origin, with Range support.

    The composer's frame picker draws video frames onto a canvas, which the
    browser only allows for same-origin (or CORS-approved) media. Object
    storage like S3/R2 serves signed URLs from another origin, usually
    without CORS headers, so the raw file URL would taint the canvas.

    Byte-range requests matter here: without them the browser can't seek a
    <video> beyond what it has buffered (the scrubber and filmstrip clicks
    silently do nothing) and has to download the whole file up front.
    """
    workspace = _get_workspace(request, workspace_id)

    asset = get_object_or_404(
        MediaAsset.objects.for_workspace_with_shared(
            workspace_id=workspace.id,
            organization_id=workspace.organization_id,
        ),
        pk=asset_id,
    )
    if not asset.file:
        raise Http404
    from apps.media_library.storage import is_s3_backend, open_object_range

    # On object storage, ask for exactly the window the browser asked for.
    # Opening the FieldFile instead would pull the ENTIRE video down before
    # serving a 64 KiB slice — and a seeking <video> issues many such requests,
    # which is how one frame-picker session could exhaust a web dyno.
    remote = is_s3_backend()

    # The DB row can outlive the stored object (lifecycle rule, manual S3
    # deletion); opening/stat-ing it then raises a backend error rather than
    # returning an empty FieldFile, so map that to 404 instead of a 500.
    try:
        size = asset.file.size
        file_handle = None if remote else asset.file.open("rb")
    except Exception:  # noqa: BLE001 - storage backends raise varied errors (OSError, botocore ClientError)
        raise Http404 from None

    content_type = asset.mime_type or "application/octet-stream"
    range_match = _RANGE_HEADER_RE.match(request.headers.get("Range", ""))

    try:
        if range_match and size:
            start_str, end_str = range_match.groups()
            if not start_str:
                # Suffix range: the last N bytes.
                length = min(int(end_str or 0), size)
                start = size - length
                end = size - 1
            else:
                start = int(start_str)
                end = min(int(end_str), size - 1) if end_str else size - 1
            if start >= size or start > end:
                if file_handle is not None:
                    file_handle.close()
                response = HttpResponse(status=416)
                response["Content-Range"] = f"bytes */{size}"
                return response
            if remote:
                body = open_object_range(asset.file.name, start, end)
                response = StreamingHttpResponse(
                    _iter_and_close(body),
                    status=206,
                    content_type=content_type,
                )
            else:
                file_handle.seek(start)
                response = StreamingHttpResponse(
                    _RangeFileIterator(file_handle, end - start + 1),
                    status=206,
                    content_type=content_type,
                )
            response["Content-Length"] = str(end - start + 1)
            response["Content-Range"] = f"bytes {start}-{end}/{size}"
        elif remote:
            body = open_object_range(asset.file.name)
            response = StreamingHttpResponse(
                _iter_and_close(body),
                content_type=content_type,
            )
            response["Content-Length"] = str(size)
        else:
            response = FileResponse(file_handle, content_type=content_type)
    except FileNotFoundError:
        # Only a vanished object is a 404. Any other exception here is a bug in
        # the range arithmetic or the response construction, and swallowing it
        # as a 404 would hide it from the logs while the frame picker silently
        # did nothing.
        if file_handle is not None:
            file_handle.close()
        raise Http404 from None
    except Exception:
        if file_handle is not None:
            file_handle.close()
        logger.exception("media_stream failed for asset %s", asset.pk)
        raise

    response["Accept-Ranges"] = "bytes"
    # Asset files are immutable per id - let the browser cache the stream so
    # reopening the frame picker doesn't re-download the whole video.
    response["Cache-Control"] = "private, max-age=3600"
    return response


class _UploadRejectedError(Exception):
    """A composer upload failed validation; ``status`` is the HTTP code to answer with."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _store_composer_upload(request, workspace, uploaded_file, *, images_only=False):
    """Store a composer or idea upload through the media library's own validation.

    ``create_asset`` sniffs the real type from the bytes, renames the stored
    file to the extension those bytes justify, and enforces the storage quota.
    Building the ``MediaAsset`` by hand trusted the client's Content-Type and
    kept the uploader's filename, so "probe.html" claimed as image/jpeg landed
    in the public media tree as text/html.

    Raises ``PermissionDenied`` without ``upload_media`` (the media library's
    own upload route requires it) and ``_UploadRejectedError`` for a file that fails
    validation.
    """
    from apps.media_library.quotas import StorageQuotaExceededError
    from apps.media_library.services import create_asset
    from apps.media_library.tasks import process_media_asset

    if not membership_permissions(request).get("upload_media", False):
        raise PermissionDenied("Permission denied: upload_media")

    if images_only and sniff_mime(uploaded_file) not in ALLOWED_MIME_TYPES["image"]:
        raise _UploadRejectedError("Only image files are allowed")

    try:
        asset = create_asset(
            organization=workspace.organization,
            workspace=workspace,
            uploaded_file=uploaded_file,
            uploaded_by=request.user,
            source="upload",
        )
    except ValidationError as exc:
        raise _UploadRejectedError(" ".join(exc.messages)) from exc
    except StorageQuotaExceededError as exc:
        raise _UploadRejectedError("Storage quota exceeded.", status=413) from exc

    process_media_asset(str(asset.id))
    return asset


# ---------------------------------------------------------------------------
# Ideas page & Idea CRUD
# ---------------------------------------------------------------------------


def _idea_columns(workspace, tag=None):
    """Build the Ideas board's five columns, optionally filtered by tag.

    The board shows the review app's columns only (Ideas, Write these, Writing,
    Discarded, Written). A card in any other group, such as the upstream
    "Unassigned" column, or in no group shows in Ideas. Its row isn't changed:
    moving the card puts it in the column it is moved to (EXE-282).
    """
    from apps.review import ideas as review_ideas

    by_name = review_ideas.ensure_columns(workspace)
    groups = [by_name[name] for name in review_ideas.COLUMNS]
    ideas_key = str(by_name[review_ideas.IDEAS].id)

    ideas_qs = (
        Idea.objects.for_workspace(workspace.id)
        .select_related("author", "media_asset", "group", "review_idea")
        .prefetch_related("media_attachments__media_asset", "outputs")
        .order_by("position", "-created_at")
    )
    if tag:
        ideas_qs = ideas_qs.filter(tags__contains=[tag])

    grouped_ideas = {str(grp.id): [] for grp in groups}
    for idea in ideas_qs:
        _prepare_idea_for_kanban(idea)
        group_key = str(idea.group_id) if idea.group_id else ""
        grouped_ideas.get(group_key, grouped_ideas[ideas_key]).append(idea)

    columns = []
    for grp in groups:
        columns.append(
            {
                "id": str(grp.id),
                "key": str(grp.id),
                "label": grp.name,
                "ideas": grouped_ideas.get(str(grp.id), []),
            }
        )

    # All workspace tags from the Tag model
    all_tags = list(Tag.objects.for_workspace(workspace.id).values_list("name", flat=True))

    return columns, all_tags


def _idea_moved(request, idea, previous_group_id):
    """Tell the review app an idea changed column. A move into "Write these" queues one writing job per format.

    Returns why the move was refused, or ``None``. A card with no format ticked
    goes back to the column it came from (EXE-282).
    """
    from apps.review import ideas as review_ideas

    idea = Idea.objects.select_related("group", "workspace").get(id=idea.id)
    return review_ideas.moved(
        idea,
        request.user,
        previous_group_id,
        can_write=membership_permissions(request).get("approve_posts", False),
        page_path=request.path,
    )


def _parse_media_asset_ids(raw_ids):
    """Parse ordered media ids from CSV, preserving order and removing duplicates."""
    ordered = []
    seen = set()
    for token in (raw_ids or "").split(","):
        token = token.strip()
        if not token:
            continue
        try:
            normalized = str(uuid.UUID(token))
        except (ValueError, TypeError, AttributeError):
            continue
        if normalized in seen:
            continue
        seen.add(normalized)
        ordered.append(normalized)
    return ordered


def _build_idea_media_payload(idea):
    """Build ordered media payload and attachment list for Kanban rendering."""
    attachments = [att for att in idea.media_attachments.all() if att.media_asset_id and att.media_asset]
    media_payload = []
    for att in attachments:
        asset = att.media_asset
        media_payload.append(
            {
                "asset_id": str(asset.id),
                "url": asset.file.url if asset.file else "",
                "filename": asset.filename,
                "media_type": asset.media_type,
                "position": att.position,
            }
        )

    # Legacy fallback for ideas that only have the old single media pointer.
    if not media_payload and idea.media_asset_id and idea.media_asset:
        media_payload.append(
            {
                "asset_id": str(idea.media_asset_id),
                "url": idea.media_asset.file.url if idea.media_asset.file else "",
                "filename": idea.media_asset.filename,
                "media_type": idea.media_asset.media_type,
                "position": 0,
            }
        )
    return media_payload, attachments


def _prepare_idea_for_kanban(idea):
    """Attach computed media/tag fields used by Kanban templates."""
    media_payload, attachments = _build_idea_media_payload(idea)
    idea.media_payload_json = json.dumps(media_payload)
    idea.tags_payload_json = json.dumps(idea.tags or [])
    idea.media_count = len(media_payload)
    idea.cover_media = attachments[0].media_asset if attachments else idea.media_asset
    # The age and expiry lines on the Ideas board's cards (EXE-282).
    from apps.review import ideas as review_ideas

    labels = review_ideas.card_labels(idea)
    idea.age_label, idea.expiry_label, idea.expired_label = labels["age"], labels["expiry"], labels["expired"]
    # The formats ticked on the card, and each format's progress (EXE-282 phase 5).
    idea.card = review_ideas.card_view(idea)
    # An essay's introduction piece the Mac couldn't write, after the essay's line, with Try again (EXE-282).
    from apps.review import essays as review_essays

    pieces = review_essays.card_rows(idea)
    if pieces:
        at = next((i + 1 for i, o in enumerate(idea.card["outputs"]) if o["format"] == "essay"), None)
        outputs = idea.card["outputs"]
        idea.card["outputs"] = outputs[:at] + pieces + outputs[at:] if at is not None else outputs + pieces
    return idea


def _render_idea_card_fragment(request, idea):
    """Render a single Kanban idea card fragment."""
    _prepare_idea_for_kanban(idea)
    return render_to_string(
        "composer/partials/idea_card.html",
        {
            "idea": idea,
            "group_id": str(idea.group_id) if idea.group_id else "",
        },
        request=request,
    )


def _render_kanban_column_fragment(request, group):
    """Render a single Kanban column fragment."""
    return render_to_string(
        "composer/partials/kanban_column.html",
        {
            "col": {
                "id": str(group.id),
                "key": str(group.id),
                "label": group.name,
                "ideas": [],
            },
        },
        request=request,
    )


def _wants_json_response(request):
    """Detect whether mutation endpoint should return JSON payload."""
    accept = request.headers.get("Accept", "")
    return "application/json" in accept.lower()


def _normalize_media_asset_ids(raw_ids="", extra_ids=None):
    """Normalize media IDs from mixed inputs while preserving first-seen order."""
    chunks = []
    if isinstance(raw_ids, str):
        chunks.append(raw_ids)
    elif raw_ids:
        chunks.extend(str(item) for item in raw_ids)
    if extra_ids:
        chunks.extend(str(item) for item in extra_ids)
    return _parse_media_asset_ids(",".join(chunks))


def _sync_idea_media_attachments(idea, workspace, ordered_asset_ids):
    """Synchronize IdeaMedia rows to match ordered ids and keep cover pointer aligned."""

    normalized_ids = _normalize_media_asset_ids(ordered_asset_ids)
    if normalized_ids:
        valid_assets = set(
            str(aid)
            for aid in MediaAsset.objects.filter(workspace=workspace, id__in=normalized_ids).values_list(
                "id", flat=True
            )
        )
        ordered_ids = [aid for aid in normalized_ids if aid in valid_assets]
    else:
        ordered_ids = []

    existing_attachments = list(idea.media_attachments.all())
    existing = {str(att.media_asset_id): att for att in existing_attachments}
    ids_to_keep = set(ordered_ids)
    ids_to_delete = [att.id for att in existing_attachments if str(att.media_asset_id) not in ids_to_keep]
    if ids_to_delete:
        IdeaMedia.objects.filter(id__in=ids_to_delete).delete()

    to_create = []
    to_update = []
    now = timezone.now()
    for position, asset_id in enumerate(ordered_ids):
        attachment = existing.get(asset_id)
        if attachment:
            if attachment.position != position:
                attachment.position = position
                attachment.updated_at = now
                to_update.append(attachment)
            continue
        to_create.append(
            IdeaMedia(
                idea=idea,
                media_asset_id=asset_id,
                position=position,
            )
        )

    if to_create:
        IdeaMedia.objects.bulk_create(to_create)
    if to_update:
        IdeaMedia.objects.bulk_update(to_update, ["position", "updated_at"])

    cover_id = ordered_ids[0] if ordered_ids else None
    current_cover_id = str(idea.media_asset_id) if idea.media_asset_id else None
    if current_cover_id != cover_id:
        idea.media_asset_id = cover_id
        idea.save(update_fields=["media_asset", "updated_at"])


@login_required
@require_permission("create_posts")
def create_landing(request, workspace_id):
    """Render the Ideas page: the ideas board and nothing else (EXE-282)."""
    workspace = _get_workspace(request, workspace_id)
    tag = request.GET.get("tag")

    columns, all_tags = _idea_columns(workspace, tag)

    context = {
        "workspace": workspace,
        "columns": columns,
        "all_tags": all_tags,
        "active_tag": tag,
        "media_input_accept": get_accepted_file_types("image", "video"),
    }
    return render(request, "composer/create_landing.html", context)


@login_required
@require_permission("create_posts")
@require_POST
def idea_upload_media(request, workspace_id):
    """Upload media for Idea modals and return an asset id for reliable save binding."""
    workspace = _get_workspace(request, workspace_id)
    uploaded_file = request.FILES.get("file") or request.FILES.get("media")
    if not uploaded_file:
        return JsonResponse({"error": "No file provided"}, status=400)

    try:
        asset = _store_composer_upload(request, workspace, uploaded_file)
    except _UploadRejectedError as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)
    return JsonResponse(
        {
            "asset_id": str(asset.id),
            "filename": asset.filename,
            "url": asset.file.url if asset.file else "",
            "size": asset.file_size,
            "media_type": asset.media_type,
        }
    )


@login_required
@require_permission("create_posts")
@require_POST
def idea_create(request, workspace_id):
    """Create a new idea via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    title = request.POST.get("title", "").strip()
    description = request.POST.get("description", "").strip()
    tags = parse_and_truncate_tag_string(request.POST.get("tags", ""))

    if not title:
        return HttpResponse("Title is required.", status=400)

    # Assign to the specified group or default to the first group
    group_id = request.POST.get("group")
    if group_id:
        group = IdeaGroup.objects.filter(id=group_id, workspace=workspace).first()
    else:
        group = IdeaGroup.objects.for_workspace(workspace.id).order_by("position").first()

    has_multi_media_payload = "media_asset_ids" in request.POST
    media_asset_ids = _normalize_media_asset_ids(request.POST.get("media_asset_ids", ""))

    # Handle media: pre-uploaded IDs (preferred), direct multipart upload fallback,
    # or legacy single pre-uploaded asset id.
    uploaded_file = request.FILES.get("media") or request.FILES.get("file")
    media_asset_id = request.POST.get("media_asset_id", "").strip()
    if uploaded_file:
        try:
            uploaded_asset = _store_composer_upload(request, workspace, uploaded_file)
        except _UploadRejectedError as exc:
            return HttpResponse(str(exc), status=exc.status)
        media_asset_ids.append(str(uploaded_asset.id))
    elif not media_asset_ids and media_asset_id:
        from apps.media_library.models import MediaAsset

        legacy_asset = MediaAsset.objects.filter(id=media_asset_id, workspace=workspace).first()
        if legacy_asset:
            media_asset_ids.append(str(legacy_asset.id))

    media_asset_ids = _normalize_media_asset_ids(media_asset_ids)

    with transaction.atomic():
        idea = Idea.objects.create(
            workspace=workspace,
            author=request.user,
            title=title,
            description=description,
            tags=tags,
            group=group,
            status=Idea.Status.UNASSIGNED,
            media_asset_id=media_asset_ids[0] if media_asset_ids else None,
        )

        if has_multi_media_payload or media_asset_ids:
            _sync_idea_media_attachments(idea, workspace, media_asset_ids)

    # Sync any new tags to the Tag model
    _sync_tags_to_model(workspace, tags)
    _idea_moved(request, idea, None)

    if _wants_json_response(request):
        idea = (
            Idea.objects.for_workspace(workspace.id)
            .select_related("media_asset")
            .prefetch_related("media_attachments__media_asset")
            .get(id=idea.id)
        )
        return JsonResponse(
            {
                "ok": True,
                "idea_id": str(idea.id),
                "group_id": str(idea.group_id) if idea.group_id else "",
                "tags": idea.tags or [],
                "card_html": _render_idea_card_fragment(request, idea),
            }
        )

    return HttpResponse(
        status=204,
        headers={"HX-Trigger": "ideaChanged"},
    )


@login_required
@require_permission("create_posts")
@require_POST
def idea_edit(request, workspace_id, idea_id):
    """Edit an existing idea via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    idea = get_object_or_404(Idea, id=idea_id, workspace=workspace)
    previous_group_id = str(idea.group_id) if idea.group_id else ""

    idea.title = request.POST.get("title", idea.title).strip()
    idea.description = request.POST.get("description", idea.description).strip()
    idea.tags = parse_and_truncate_tag_string(request.POST.get("tags", ""))

    group_id = request.POST.get("group", "").strip()
    if group_id:
        group = IdeaGroup.objects.filter(id=group_id, workspace=workspace).first()
        if group:
            idea.group = group

    # Handle media attachments:
    # - preferred: ordered media_asset_ids list
    # - fallback: legacy single media_asset_id + remove_media
    has_multi_media_payload = "media_asset_ids" in request.POST
    media_asset_ids = _normalize_media_asset_ids(request.POST.get("media_asset_ids", ""))
    uploaded_file = request.FILES.get("media") or request.FILES.get("file")
    uploaded_asset = None
    if uploaded_file:
        try:
            uploaded_asset = _store_composer_upload(request, workspace, uploaded_file)
        except _UploadRejectedError as exc:
            return HttpResponse(str(exc), status=exc.status)
        media_asset_ids.append(str(uploaded_asset.id))
    media_asset_ids = _normalize_media_asset_ids(media_asset_ids)

    with transaction.atomic():
        idea.save(update_fields=["title", "description", "tags", "group", "updated_at"])

        if has_multi_media_payload:
            _sync_idea_media_attachments(idea, workspace, media_asset_ids)
        else:
            media_asset_id = request.POST.get("media_asset_id", "").strip()
            remove_media = request.POST.get("remove_media") == "true"

            if uploaded_asset:
                _sync_idea_media_attachments(idea, workspace, [str(uploaded_asset.id)])
            elif media_asset_id:
                from apps.media_library.models import MediaAsset

                asset = MediaAsset.objects.filter(id=media_asset_id, workspace=workspace).first()
                if asset:
                    _sync_idea_media_attachments(idea, workspace, [str(asset.id)])
            elif remove_media:
                _sync_idea_media_attachments(idea, workspace, [])

    # Sync any new tags to the Tag model
    _sync_tags_to_model(workspace, idea.tags)
    _idea_moved(request, idea, previous_group_id)

    if _wants_json_response(request):
        idea = (
            Idea.objects.for_workspace(workspace.id)
            .select_related("media_asset")
            .prefetch_related("media_attachments__media_asset")
            .get(id=idea.id)
        )
        return JsonResponse(
            {
                "ok": True,
                "idea_id": str(idea.id),
                "previous_group_id": previous_group_id,
                "group_id": str(idea.group_id) if idea.group_id else "",
                "tags": idea.tags or [],
                "card_html": _render_idea_card_fragment(request, idea),
            }
        )

    return HttpResponse(
        status=204,
        headers={"HX-Trigger": "ideaChanged"},
    )


@login_required
@require_permission("create_posts")
@require_POST
def idea_delete(request, workspace_id, idea_id):
    """Delete an idea via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    idea = get_object_or_404(Idea, id=idea_id, workspace=workspace)
    group_id = str(idea.group_id) if idea.group_id else ""
    idea.delete()

    if _wants_json_response(request):
        return JsonResponse(
            {
                "ok": True,
                "idea_id": str(idea_id),
                "group_id": group_id,
            }
        )

    return HttpResponse(
        status=204,
        headers={"HX-Trigger": "ideaChanged"},
    )


@login_required
@require_permission("create_posts")
@require_POST
def idea_move(request, workspace_id, idea_id):
    """Move an idea to a new column/position via HTMX (drag-and-drop)."""
    workspace = _get_workspace(request, workspace_id)
    idea = get_object_or_404(Idea, id=idea_id, workspace=workspace)
    previous_group_id = idea.group_id
    new_group_id = request.POST.get("group")
    new_position = request.POST.get("position")

    # Support both group-based and legacy status-based moves
    if new_group_id:
        group = IdeaGroup.objects.filter(id=new_group_id, workspace=workspace).first()
        if group:
            idea.group = group
    else:
        new_status = request.POST.get("status")
        if new_status and new_status in dict(Idea.Status.choices):
            idea.status = new_status
    if new_position is not None:
        with contextlib.suppress(ValueError, TypeError):
            idea.position = int(new_position)
    idea.save()
    refusal = _idea_moved(request, idea, previous_group_id)

    # No HX-Trigger here - the frontend handles the move optimistically. The
    # board asks for JSON to replace the card with its text for the column it moved to.
    if _wants_json_response(request):
        idea = (
            Idea.objects.for_workspace(workspace.id)
            .select_related("media_asset", "group", "review_idea")
            .prefetch_related("media_attachments__media_asset", "outputs")
            .get(id=idea.id)
        )
        return JsonResponse(
            {
                "ok": True,
                "idea_id": str(idea.id),
                "previous_group_id": str(previous_group_id) if previous_group_id else "",
                "group_id": str(idea.group_id) if idea.group_id else "",
                "tags": idea.tags or [],
                "card_html": _render_idea_card_fragment(request, idea),
                # Set when the card went back because no format is ticked. The board puts the card back.
                "blocked": refusal or "",
            }
        )
    return HttpResponse(status=204)


def _idea_card_response(request, workspace, idea_id, *, changed=False):
    """The card as it reads after the change, for an HTMX swap. *changed* tells the board to reload: the card changed column."""
    idea = (
        Idea.objects.for_workspace(workspace.id)
        .select_related("media_asset", "group", "review_idea")
        .prefetch_related("media_attachments__media_asset", "outputs")
        .get(id=idea_id)
    )
    if request.headers.get("HX-Request") != "true":
        return redirect("composer:create_landing", workspace_id=workspace.id)
    response = HttpResponse(_render_idea_card_fragment(request, idea))
    if changed:
        response["HX-Trigger"] = "ideas-board-changed"
    return response


def _plain_error(exc):
    return HttpResponse(str(exc), status=exc.status, content_type="text/plain; charset=utf-8")


@login_required
@require_permission("create_posts")
@require_POST
def idea_formats(request, workspace_id, idea_id):
    """Save the formats ticked on a card: Essay, LinkedIn post, Tweet. Answers with the card (EXE-282)."""
    from apps.review import ideas as review_ideas
    from apps.review.services import ReviewError

    workspace = _get_workspace(request, workspace_id)
    idea = get_object_or_404(Idea, id=idea_id, workspace=workspace)
    try:
        review_ideas.set_formats(idea, request.POST.getlist("formats"))
    except ReviewError as exc:
        return _plain_error(exc)
    return _idea_card_response(request, workspace, idea.id)


@login_required
@require_permission("approve_posts")
@require_POST
def idea_output_retry(request, workspace_id, idea_id, fmt):
    """Queue a format that wasn't written again. Answers with the card, and the board reloads (EXE-282)."""
    from apps.review import ideas as review_ideas
    from apps.review.services import ReviewError

    workspace = _get_workspace(request, workspace_id)
    idea = get_object_or_404(Idea.objects.select_related("group", "workspace"), id=idea_id, workspace=workspace)
    try:
        review_ideas.retry(idea, fmt, request.user, request.path)
    except ReviewError as exc:
        return _plain_error(exc)
    return _idea_card_response(request, workspace, idea.id, changed=True)


@login_required
@require_permission("approve_posts")
@require_POST
def idea_piece_retry(request, workspace_id, idea_id, piece):
    """Write an essay's missing introduction piece again: the card's Try again (EXE-282). Answers with the card."""
    from apps.review import essays as review_essays
    from apps.review.models import Essay
    from apps.review.services import ReviewError

    workspace = _get_workspace(request, workspace_id)
    idea = get_object_or_404(Idea.objects.select_related("group", "workspace"), id=idea_id, workspace=workspace)
    essay = Essay.objects.filter(idea=idea).exclude(status=Essay.Status.DISCARDED).first()
    try:
        if essay is None:
            raise ReviewError("This idea has no essay.", status=404)
        review_essays.retry_piece(essay, piece, request.user)
    except ReviewError as exc:
        return _plain_error(exc)
    return _idea_card_response(request, workspace, idea.id, changed=True)


@login_required
@require_permission("approve_posts")
@require_POST
def idea_also(request, workspace_id, idea_id, fmt):
    """Write a written idea in one more format: "Also write as" (EXE-282 phase 6).

    From the board, it answers with the card and the board reloads. From a post's page or a tweet's card, it
    goes back to that page, given as ``next``, with a message that says what happens.
    """
    from django.contrib import messages
    from django.utils.http import url_has_allowed_host_and_scheme

    from apps.review import ideas as review_ideas
    from apps.review.services import ReviewError

    workspace = _get_workspace(request, workspace_id)
    idea = get_object_or_404(Idea.objects.select_related("group", "workspace"), id=idea_id, workspace=workspace)
    target = request.POST.get("next", "")
    if not url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}, require_https=False):
        target = ""
    htmx = request.headers.get("HX-Request") == "true"
    try:
        review_ideas.also_write(idea, fmt, request.user, request.path)
    except ReviewError as exc:
        if htmx or not target:
            return _plain_error(exc)
        messages.error(request, str(exc))
        return redirect(target)
    if htmx or not target:
        return _idea_card_response(request, workspace, idea.id, changed=True)
    idea = Idea.objects.select_related("review_idea").get(id=idea.id)
    label = review_ideas.FORMAT_LABELS[fmt].lower()
    messages.success(request, f"Queued the {label}. {review_ideas.also_note(idea)} The chat says when it's ready.")
    return redirect(target)


@login_required
@require_permission("create_posts")
@require_GET
def idea_board(request, workspace_id):
    """Return the Kanban board partial for HTMX refresh."""
    workspace = _get_workspace(request, workspace_id)
    tag = request.GET.get("tag")
    columns, all_tags = _idea_columns(workspace, tag)

    return render(
        request,
        "composer/partials/kanban_board.html",
        {
            "workspace": workspace,
            "columns": columns,
            "all_tags": all_tags,
            "active_tag": tag,
        },
    )


# ---------------------------------------------------------------------------
# Idea Group CRUD (Kanban columns)
# ---------------------------------------------------------------------------


@login_required
@require_permission("create_posts")
@require_POST
def idea_group_create(request, workspace_id):
    """Create a new Kanban column via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    name = request.POST.get("name", "").strip()
    if not name:
        if _wants_json_response(request):
            return JsonResponse({"error": "Name is required."}, status=400)
        return HttpResponse("Name is required.", status=400)

    max_pos = IdeaGroup.objects.for_workspace(workspace.id).aggregate(models.Max("position"))["position__max"] or 0
    group = IdeaGroup.objects.create(workspace=workspace, name=name, position=max_pos + 1)

    if _wants_json_response(request):
        return JsonResponse(
            {
                "ok": True,
                "group_id": str(group.id),
                "group_name": group.name,
                "column_html": _render_kanban_column_fragment(request, group),
            }
        )

    return HttpResponse(status=204, headers={"HX-Trigger": "ideaChanged"})


@login_required
@require_permission("create_posts")
@require_POST
def idea_group_delete(request, workspace_id, group_id):
    """Delete an empty Kanban column via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    group = get_object_or_404(IdeaGroup, id=group_id, workspace=workspace)

    if group.ideas.exists():
        if _wants_json_response(request):
            return JsonResponse({"error": "Column must be empty before deleting."}, status=400)
        return HttpResponse("Column must be empty before deleting.", status=400)

    deleted_group_id = str(group.id)
    group.delete()
    if _wants_json_response(request):
        return JsonResponse({"ok": True, "group_id": deleted_group_id})
    return HttpResponse(status=204, headers={"HX-Trigger": "ideaChanged"})


@login_required
@require_permission("create_posts")
@require_POST
def idea_group_reorder(request, workspace_id):
    """Reorder Kanban columns. Expects JSON body: {"order": ["uuid1", "uuid2", ...]}."""
    workspace = _get_workspace(request, workspace_id)
    try:
        data = json.loads(request.body)
        order = data.get("order", [])
    except (json.JSONDecodeError, AttributeError):
        return HttpResponse("Invalid JSON.", status=400)

    if not order:
        return HttpResponse(status=204)

    groups = {str(g.id): g for g in IdeaGroup.objects.for_workspace(workspace.id)}
    for position, group_id in enumerate(order):
        group = groups.get(group_id)
        if group and group.position != position:
            group.position = position
            group.save(update_fields=["position"])

    return HttpResponse(status=204)


# ---------------------------------------------------------------------------
# Post Templates
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Tags (JSON endpoint used by the composer and the Ideas board)
# ---------------------------------------------------------------------------


def _sync_tags_to_model(workspace, tag_names):
    """Ensure Tag records exist for all given tag names in a workspace."""
    if not tag_names:
        return
    existing = set(Tag.objects.for_workspace(workspace.id).filter(name__in=tag_names).values_list("name", flat=True))
    new_tags = [Tag(workspace=workspace, name=name) for name in tag_names if name not in existing]
    if new_tags:
        Tag.objects.bulk_create(new_tags, ignore_conflicts=True)


@login_required
@require_permission("create_posts")
@require_POST
def tag_create(request, workspace_id):
    """Create a new tag and return it as JSON."""
    workspace = _get_workspace(request, workspace_id)
    name = request.POST.get("name", "").strip()
    if not name:
        return JsonResponse({"error": "Tag name is required."}, status=400)
    tag, created = Tag.objects.get_or_create(workspace=workspace, name=name)
    return JsonResponse({"id": str(tag.id), "name": tag.name, "created": created})
