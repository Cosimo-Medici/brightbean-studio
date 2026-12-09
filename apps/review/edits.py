"""Direct edits: the owner changes a LinkedIn post's text or a tweet in place, and the Mac checks it (EXE-282).

A direct edit doesn't go to the agent. Saving one on a LinkedIn post stores a
``PostVersion`` and sets the text every platform version publishes. Saving one
on either a LinkedIn post or a tweet queues an ``EditCheck`` for that exact
text. The hub can't run the checks, because they read the post's research on
the owner's Mac. The Mac review worker claims the check through the one claim
call it makes each cycle (``apps.review.jobs``), runs the checks that need no
model, and reports the warnings.

The page shows one label beside the editor: "Checking your edit", "Checks
pass", a list of warnings, or "Not checked yet" when the Mac hasn't reported
within ``OFFLINE_AFTER``. A warning never blocks Schedule.

A direct edit keeps a scheduled post or tweet scheduled with the edited text
(Eliot, 8 December 2026). A change the agent makes through the chat still
returns a scheduled post to review.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid
from dataclasses import dataclass, field

from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from apps.composer.models import PlatformPost, Post
from apps.composer.services import post_snapshot, save_post_version

from .models import EditCheck, ReviewItem, Tweet
from .services import ReviewError, open_revisions

# The Mac checks an edit within seconds while it is on and idle. After this long
# with no report, the label says the Mac is offline or busy.
OFFLINE_AFTER = dt.timedelta(minutes=3)
DEFAULT_CLAIM_SECONDS = 5 * 60
MAX_CLAIM_SECONDS = 30 * 60
MAX_WARNINGS = 20
MAX_WARNING_CHARS = 500

# A post in these statuses is out or going out, so its text can't change.
POSTED_STATUSES = frozenset({"publishing", "published"})

# Autosave saves after each pause in typing. An owner's edit by the same person within this long of the version's
# creation updates that version in place, so the history holds one row for a stretch of editing, not one a pause.
COALESCE_WINDOW = dt.timedelta(minutes=10)

S = EditCheck.Status


def clean_text(text) -> str:
    """The text as it is saved: Unix line ends, no spaces at line ends, and no blank lines around it."""
    return "\n".join(line.rstrip() for line in str(text or "").replace("\r\n", "\n").strip().split("\n"))


# ---------------------------------------------------------------------------
# LinkedIn posts
# ---------------------------------------------------------------------------


def _platform_posts(post) -> list[PlatformPost]:
    return list(post.platform_posts.select_related("social_account").order_by("created_at"))


def post_text(post, pps=None) -> str:
    """The text the post publishes: its first platform version's text, or the post's own."""
    pps = _platform_posts(post) if pps is None else pps
    return pps[0].effective_caption if pps else (post.caption or "")


def edit_refusal(post, pps=None, *, working: bool | None = None) -> str:
    """Why the post's text can't be edited in place now, in plain words, or an empty string when it can."""
    pps = _platform_posts(post) if pps is None else pps
    if not pps:
        return "This post has no platform versions."
    if all(pp.status in POSTED_STATUSES for pp in pps):
        return "This post is published, so its text can't change."
    if working is None:
        working = open_revisions(post).exists()
    if working:
        return "The agent is changing this post. You can edit it when the change arrives."
    return ""


def save_post_text(post, user, text: str, base: str | None = None) -> tuple[EditCheck | None, str]:
    """Save the owner's edit as the text every platform version publishes. Returns ``(check, note)``.

    The edit is saved as a ``PostVersion``, and a check job for that exact text
    is queued for the Mac. A scheduled post stays scheduled and publishes the
    edited text. A published version keeps the text it went out with. An edit
    that changes nothing saves nothing and returns ``(None, "")``.

    The edit updates the newest version in place when that version is this owner's direct edit and is under
    ``COALESCE_WINDOW`` old. Any other newest version (the agent's, a restore, the essay's address, another
    person's edit) is never overwritten: the edit adds a version.

    *base* is the text the owner's page last held from the server. When the stored text has moved on from it
    (the agent or another tab changed the post), the save is refused so it can't replace text the owner never saw.
    """
    from . import posting_days

    text = clean_text(text)
    if not text:
        raise ReviewError("The post is empty. Write the post before saving it.")
    with transaction.atomic():
        post = Post.objects.select_for_update().get(id=post.id)
        pps = _platform_posts(post)
        refusal = edit_refusal(post, pps)
        if refusal:
            raise ReviewError(refusal, status=409)
        live = [pp for pp in pps if pp.status not in POSTED_STATUSES]
        if base is not None and clean_text(base) != post_text(post, pps) and post_text(post, pps) != text:
            raise ReviewError(
                "This post changed while you were editing. Reload the page to see the new text. "
                "Your text stays in the box until you do.",
                status=409,
            )
        if all(pp.effective_caption == text for pp in live) and post.caption == text:
            return None, ""
        for pp in pps:
            if pp.status in POSTED_STATUSES:
                # A published version keeps the text it went out with.
                if pp.platform_specific_caption is None:
                    pp.platform_specific_caption = post.caption
                    pp.save(update_fields=["platform_specific_caption", "updated_at"])
                continue
            if pp.platform_specific_caption is not None:
                pp.platform_specific_caption = None
                pp.save(update_fields=["platform_specific_caption", "updated_at"])
        post.caption = text
        post.save(update_fields=["caption", "updated_at"])
        extra = {"source": "owner_edit", "note": "The owner edited the text on the post's page."}
        version = _extendable_version(post, user)
        if version is not None:
            version.snapshot = {**post_snapshot(post), **extra}
            version.save(update_fields=["snapshot"])
        else:
            version = save_post_version(post, user, extra=extra)
        check = _queue(
            post.workspace, target=EditCheck.Target.LINKEDIN, text=text, post=post, version=version, user=user
        )
    times = sorted(pp.scheduled_at for pp in live if pp.status == "scheduled" and pp.scheduled_at)
    tz = post.workspace.effective_timezone or "UTC"
    note = f"It stays scheduled for {posting_days.when_label(times[0], tz)}" if times else ""
    return check, posting_days.sentence(note) if note else ""


def _extendable_version(post, user, now=None):
    """The newest version, when it is this user's direct edit under ``COALESCE_WINDOW`` old, else ``None``.

    ``PostVersion`` has no source column. A direct edit marks its snapshot with ``source == "owner_edit"`` and
    its ``created_by``.
    """
    newest = post.versions.order_by("-version_number").first()
    if newest is None or user is None or newest.created_by_id != user.id:
        return None
    if (newest.snapshot or {}).get("source") != "owner_edit":
        return None
    if (now or timezone.now()) - newest.created_at >= COALESCE_WINDOW:
        return None
    return newest


# ---------------------------------------------------------------------------
# Tweets
# ---------------------------------------------------------------------------


def queue_tweet_check(tweet: Tweet, user=None) -> EditCheck:
    """Queue a check of the tweet's text as it stands. The caller holds the tweet's row lock."""
    return _queue(
        tweet.workspace,
        target=EditCheck.Target.TWEET,
        text=tweet.text,
        tweet=tweet,
        max_chars=tweet.max_chars,
        user=user,
    )


# ---------------------------------------------------------------------------
# The check queue
# ---------------------------------------------------------------------------


def _queue(workspace, *, target, text, post=None, version=None, tweet=None, max_chars=None, user=None) -> EditCheck:
    """Queue a check. An earlier queued check of the same post or tweet is skipped: its text no longer publishes."""
    earlier = EditCheck.objects.filter(status=S.QUEUED)
    earlier = earlier.filter(post=post) if post is not None else earlier.filter(tweet=tweet)
    earlier.update(status=S.SKIPPED, completed_at=timezone.now(), updated_at=timezone.now())
    return EditCheck.objects.create(
        workspace=workspace,
        target=target,
        post=post,
        version=version,
        tweet=tweet,
        text=text,
        max_chars=max_chars,
        created_by=user,
    )


def claim_next(workspace, *, allowed_account_ids, claim_seconds=None) -> EditCheck | None:
    """Claim the oldest queued check, or one whose claim ran out. Returns the check or ``None``.

    A LinkedIn check goes only to a key whose allowlist holds every account the post is on.
    """
    seconds = max(60, min(int(claim_seconds or DEFAULT_CLAIM_SECONDS), MAX_CLAIM_SECONDS))
    now = timezone.now()
    foreign = PlatformPost.objects.filter(post=OuterRef("post")).exclude(
        social_account_id__in=list(allowed_account_ids)
    )
    qs = (
        EditCheck.objects.filter(workspace=workspace)
        .filter(Q(status=S.QUEUED) | Q(status=S.CLAIMED, claim_expires_at__lt=now))
        .filter(Q(post__isnull=True) | ~Exists(foreign))
    )
    with transaction.atomic():
        check = qs.select_for_update(skip_locked=True, of=("self",)).order_by("created_at", "id").first()
        if check is None:
            return None
        check.status = S.CLAIMED
        check.claim_token = uuid.uuid4()
        check.claimed_at = now
        check.claim_expires_at = now + dt.timedelta(seconds=seconds)
        check.claim_count += 1
        check.save(
            update_fields=["status", "claim_token", "claimed_at", "claim_expires_at", "claim_count", "updated_at"]
        )
    return check


def _claimed(workspace, check_id, claim_token, finished_status) -> tuple[EditCheck, bool]:
    check = EditCheck.objects.select_for_update().filter(id=check_id, workspace=workspace).first()
    if check is None:
        raise ReviewError("Check not found.", status=404)
    if check.claim_token is not None and str(check.claim_token) == str(claim_token):
        if check.status == finished_status:
            return check, True
        if check.status == S.CLAIMED:
            return check, False
    raise ReviewError("This claim is no longer yours. Claim the next job again.", status=409)


def _warnings(values) -> list[str]:
    if not isinstance(values, list | tuple):
        raise ReviewError("Send the warnings as a list of sentences.")
    out = []
    for value in values:
        if not isinstance(value, str):
            raise ReviewError("Each warning must be a sentence.")
        value = " ".join(value.split())
        if value:
            out.append(value[:MAX_WARNING_CHARS])
    return out[:MAX_WARNINGS]


def report(workspace, check_id, claim_token, *, warnings, sources_available=None) -> EditCheck:
    """Store the Mac's result with the text it checked. A repeat of the same report changes nothing."""
    warnings = _warnings(warnings)
    with transaction.atomic():
        check, replay = _claimed(workspace, check_id, claim_token, S.DONE)
        if replay:
            return check
        check.status = S.DONE
        check.warnings = warnings
        check.sources_available = sources_available
        check.completed_at = timezone.now()
        check.save(update_fields=["status", "warnings", "sources_available", "completed_at", "updated_at"])
    return check


def fail(workspace, check_id, claim_token, reason: str) -> EditCheck:
    """Record that the Mac couldn't run the checks."""
    reason = (reason or "").strip()
    if not reason:
        raise ReviewError("Say in plain English why the checks didn't run.")
    with transaction.atomic():
        check, replay = _claimed(workspace, check_id, claim_token, S.FAILED)
        if replay:
            return check
        check.status = S.FAILED
        check.failure_reason = reason[:2000]
        check.completed_at = timezone.now()
        check.save(update_fields=["status", "failure_reason", "completed_at", "updated_at"])
    return check


def payload(check: EditCheck) -> dict:
    """The job as the Mac reads it."""
    out = {
        "id": str(check.id),
        "claim_token": str(check.claim_token) if check.claim_token else None,
        "claim_expires_at": check.claim_expires_at.isoformat() if check.claim_expires_at else None,
        "target": check.target,
        "text": check.text,
        "max_chars": check.max_chars,
        "created_at": check.created_at.isoformat(),
        "item": None,
        "tweet": None,
    }
    if check.post_id:
        item = ReviewItem.objects.filter(post_id=check.post_id).first()
        out["item"] = {
            "id": str(check.post_id),
            "source_id": item.source_id if item else None,
            "producer": item.producer if item else None,
            "type": item.content_type if item else None,
            "run_folder": item.run_folder if item else "",
            "version": check.version.version_number if check.version_id else None,
        }
    if check.tweet_id:
        out["tweet"] = {"id": str(check.tweet_id), "source_id": check.tweet.source_id}
    return out


# ---------------------------------------------------------------------------
# The label beside the editor
# ---------------------------------------------------------------------------


@dataclass
class CheckState:
    """What the label beside the editor says.

    ``state`` is one of ``pending`` ("Checking your edit"), ``offline`` (no
    report after ``OFFLINE_AFTER``), ``pass``, ``warnings``, or ``failed``.
    """

    state: str
    label: str
    warnings: list[str] = field(default_factory=list)
    note: str = ""

    @property
    def waiting(self) -> bool:
        return self.state in ("pending", "offline")

    def token(self) -> str:
        raw = f"{self.state}|{self.label}|{'|'.join(self.warnings)}|{self.note}"
        return hashlib.sha256(raw.encode()).hexdigest()[:12]


PENDING_LABEL = "Checking your edit"
OFFLINE_LABEL = "Not checked yet; the Mac is offline or busy"
PASS_LABEL = "Checks pass"
WARNINGS_LABEL = "The checks found these. You can still approve."
SOURCES_NOTE = "The sources for this post aren't on the Mac, so only the length was checked."


def _state(check: EditCheck, present_text: str, *, now) -> CheckState:
    waited_since = check.created_at
    if check.text != present_text or check.status in EditCheck.OPEN_STATUSES:
        # The check isn't done, or it checked an earlier text: a later edit is waiting for its own result.
        if now - waited_since > OFFLINE_AFTER:
            return CheckState("offline", OFFLINE_LABEL)
        return CheckState("pending", PENDING_LABEL)
    note = SOURCES_NOTE if check.sources_available is False else ""
    if check.status == S.FAILED:
        return CheckState("failed", f"The checks didn't run: {check.failure_reason}", note=note)
    if check.warnings:
        return CheckState("warnings", WARNINGS_LABEL, warnings=list(check.warnings), note=note)
    return CheckState("pass", PASS_LABEL, note=note)


def _latest(qs) -> EditCheck | None:
    return qs.exclude(status=S.SKIPPED).order_by("-created_at", "-id").first()


def post_state(post, *, now=None, pps=None) -> CheckState | None:
    """The label for a LinkedIn post, or ``None`` when no direct edit of its present text waits or has a result.

    A version the agent or the composer saved after the last direct edit has
    its own checks, so the label goes away.
    """
    check = _latest(EditCheck.objects.filter(post=post))
    if check is None:
        return None
    later = post.versions.filter(created_at__gt=check.created_at).order_by("-version_number").first()
    if later is not None and (later.snapshot or {}).get("source") != "owner_edit":
        return None
    return _state(check, post_text(post, pps), now=now or timezone.now())


def tweet_state(tweet: Tweet, *, now=None) -> CheckState | None:
    """The label for a tweet, or ``None`` when the agent wrote its present text or it has no direct edit."""
    check = _latest(EditCheck.objects.filter(tweet=tweet))
    if check is None:
        return None
    if tweet.text != check.text and tweet.text == tweet.written_text:
        return None
    return _state(check, tweet.text, now=now or timezone.now())
