"""Essays on Substack and Medium from the owner's signed-in Chrome (EXE-282 phase 8).

Substack has no publishing API and Medium's API is closed, so the Mac does both through a guarded browser step
(content-engine/weekly-posts/essay-publish.cjs). The hub queues the jobs; the Mac claims each one through the one
claim call as the kind ``publish``, runs it, and reports the result here.

- **Schedule.** When the owner presses Schedule, the hub queues ``substack-schedule``. The Mac makes a Substack
  draft with the title, the subtitle, the body, and the cartoon, and sets Substack's own scheduler to the essay's
  time. It reports the draft's address and the time it read back; the hub stores both on the essay.
- **Changes.** Change time, Unschedule, a direct text edit, or a change GPT made queues one ``substack-update``,
  which makes the draft match the hub. Until it reports, the essay page says "Updating Substack".
- **The check.** At the essay's time plus five minutes, ``substack-verify`` opens the public page. The Mac reports
  the public address through ``POST /api/v1/review/essays/{id}/published``, which marks the essay published and
  releases only the introduction pieces the owner scheduled. After three checks ten minutes apart with no live
  page, the hub raises an alert and the pieces stay held.
- **Medium.** At 8:00 a.m. New York time the day after the essay is published, ``medium-import`` imports it into
  Medium and publishes the story, unless the owner turned "Also publish on Medium" off.

When the Mac hasn't reported a Substack address, nothing is queued and the essay keeps the phase 7 manual handoff.
The manual handoff stays on the essay's page in every state as the fallback. Nothing here posts an introduction
piece: only ``essays.published`` does, with the address the owner saved or the Mac verified on the live page.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlparse

from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from . import chat, posting_days
from .models import Essay, EssayPublishJob, EssayPublishSetup
from .services import ReviewError

K = EssayPublishJob.Kind
J = EssayPublishJob.Status
S = Essay.Status

SUBSTACK_KINDS = (K.SUBSTACK_SCHEDULE, K.SUBSTACK_UPDATE)
# The Mac checks the public page this long after the essay's time, then twice more, ten minutes apart.
VERIFY_DELAY = dt.timedelta(minutes=5)
VERIFY_RETRY_WAIT = dt.timedelta(minutes=10)
VERIFY_CHECKS = 3
# Medium imports the essay the day after it is published, at this time in New York.
MEDIUM_IMPORT_TIME = dt.time(8, 0)
MEDIUM_IMPORT_DAYS = 1
# A claimed job runs up to four browser steps of up to ten minutes each.
CLAIM_SECONDS = 45 * 60
# The time Substack read back may differ from the essay's time by at most this much.
TIME_TOLERANCE = dt.timedelta(seconds=60)
# The Mac reports its settings in every claim call; the hub writes them at most this often when nothing changed.
SETUP_REFRESH = dt.timedelta(minutes=10)
# An essay scheduled before the Mac named a publication goes to Substack only when its time is at least this far.
CATCH_UP_MARGIN = dt.timedelta(minutes=30)
# Where the Mac keeps the settings, when it hasn't said.
DEFAULT_CONFIG_FILE = "~/.config/cosimo-content/essay-publishing.json"
ALERT_DAYS = dt.timedelta(days=30)
MAX_REASON_CHARS = 2000


# ---------------------------------------------------------------------------
# The Mac's settings
# ---------------------------------------------------------------------------


def _https_or_blank(value) -> str:
    value = str(value or "").strip()
    if not value:
        return ""
    parts = urlparse(value)
    if parts.scheme != "https" or not parts.netloc or " " in value or len(value) > 1024:
        return ""
    return value.rstrip("/")


def record_setup(workspace, data, now: dt.datetime | None = None) -> EssayPublishSetup | None:
    """Store what the Mac reported in its claim call: ``substack_url``, ``medium_account``, and ``config_file``."""
    if not isinstance(data, dict):
        return None
    now = now or timezone.now()
    values = {
        "substack_url": _https_or_blank(data.get("substack_url")),
        "medium_account": " ".join(str(data.get("medium_account") or "").split())[:200],
        "config_file": " ".join(str(data.get("config_file") or "").split())[:1024],
    }
    row = EssayPublishSetup.objects.filter(workspace=workspace).first()
    had = bool(row and row.substack_url)
    if row is not None:
        same = all(getattr(row, k) == v for k, v in values.items())
        if same and now - row.reported_at < SETUP_REFRESH:
            return row
        for k, v in values.items():
            setattr(row, k, v)
        row.reported_at = now
        row.save()
    else:
        row = EssayPublishSetup.objects.create(workspace=workspace, reported_at=now, **values)
    if row.substack_url and not had:
        _catch_up(workspace, now)
    return row


def _catch_up(workspace, now: dt.datetime) -> None:
    """The Mac names a publication for the first time: queue Substack for each essay already scheduled, with no
    draft, whose time is at least ``CATCH_UP_MARGIN`` away. So either the hub or the Mac can update first."""
    for essay in Essay.objects.filter(
        Q(substack_draft_url__isnull=True) | Q(substack_draft_url=""),
        workspace=workspace,
        status=S.SCHEDULED,
        scheduled_at__gt=now + CATCH_UP_MARGIN,
    ):
        sync_substack(essay, "time")


def setup_of(workspace_id) -> EssayPublishSetup | None:
    return EssayPublishSetup.objects.filter(workspace_id=workspace_id).first()


def substack_ready(workspace_id) -> bool:
    """True when the Mac reported a Substack publication: Schedule then queues the Substack job."""
    row = setup_of(workspace_id)
    return bool(row and row.substack_url)


def medium_ready(workspace_id) -> bool:
    row = setup_of(workspace_id)
    return bool(row and row.substack_url and row.medium_account)


def config_file(workspace_id) -> str:
    row = setup_of(workspace_id)
    return (row.config_file if row and row.config_file else "") or DEFAULT_CONFIG_FILE


# ---------------------------------------------------------------------------
# Queuing
# ---------------------------------------------------------------------------


def fingerprint(essay: Essay) -> str:
    """The text Substack must hold: the title, the subtitle, and the body."""
    return hashlib.sha256(f"{essay.title}\n{essay.subtitle}\n{essay.body}".encode()).hexdigest()


def _open(essay: Essay, kinds) -> list[EssayPublishJob]:
    return list(
        EssayPublishJob.objects.select_for_update()
        .filter(essay=essay, kind__in=kinds, status__in=EssayPublishJob.OPEN_STATUSES)
        .order_by("created_at")
    )


def _cancel(jobs, reason: str) -> None:
    now = timezone.now()
    for job in jobs:
        if job.status == J.QUEUED:
            job.status, job.reason, job.completed_at = J.CANCELED, reason, now
            job.save(update_fields=["status", "reason", "completed_at", "updated_at"])


def _queue(essay: Essay, kind: str, *, user=None, changes=(), not_before=None) -> EssayPublishJob:
    return EssayPublishJob.objects.create(
        workspace_id=essay.workspace_id,
        essay=essay,
        kind=kind,
        changes=sorted(set(changes)),
        not_before=not_before,
        created_by=user,
    )


def _update(essay: Essay, change: str, user=None) -> EssayPublishJob:
    """Add *change* to the essay's queued update, or queue one. A claimed update runs to its end first."""
    queued = [j for j in _open(essay, [K.SUBSTACK_UPDATE]) if j.status == J.QUEUED]
    if queued:
        job = queued[0]
        job.changes = sorted({*job.changes, change})
        job.save(update_fields=["changes", "updated_at"])
        return job
    return _queue(essay, K.SUBSTACK_UPDATE, user=user, changes=[change])


def sync_substack(essay: Essay, change: str, user=None) -> EssayPublishJob | None:
    """Queue what makes Substack match the hub after *change*: ``time`` (Schedule or Change time), ``unschedule``,
    or ``text`` (a direct edit, or a change GPT made). Returns the job, or ``None`` when Substack needs nothing.

    Nothing is queued when the Mac hasn't reported a Substack publication: the essay keeps the manual handoff.
    """
    if not substack_ready(essay.workspace_id):
        return None
    with transaction.atomic():
        essay = Essay.objects.select_for_update().get(id=essay.id)
        if essay.status in (S.PUBLISHED, S.DISCARDED):
            return None
        schedule_jobs = _open(essay, [K.SUBSTACK_SCHEDULE])
        claimed = any(j.status == J.CLAIMED for j in schedule_jobs)
        if change == "unschedule":
            _cancel(_open(essay, [K.SUBSTACK_VERIFY]), "The essay was unscheduled.")
        if not essay.substack_draft_url:
            if change == "unschedule":
                _cancel(schedule_jobs, "The essay was unscheduled before Substack had it.")
                # A claimed schedule job may make the draft: the update after it takes the schedule back off.
                return _update(essay, change, user) if claimed else None
            if change == "text":
                # A queued schedule job reads the text when the Mac claims it.
                return _update(essay, change, user) if claimed else None
            if essay.status != S.SCHEDULED:
                return None
            if schedule_jobs:
                # A queued job reads the time when the Mac claims it; a claimed one is checked when it reports.
                return schedule_jobs[0]
            return _queue(essay, K.SUBSTACK_SCHEDULE, user=user)
        return _update(essay, change, user)


def after_published(essay: Essay) -> EssayPublishJob | None:
    """The essay has its address: stop the Substack checks and queue the Medium import for the next morning."""
    with transaction.atomic():
        essay = Essay.objects.select_for_update().get(id=essay.id)
        _cancel(_open(essay, [K.SUBSTACK_VERIFY, *SUBSTACK_KINDS]), "The essay is published.")
        if not (essay.medium_on and medium_ready(essay.workspace_id)) or essay.medium_url:
            return None
        if _open(essay, [K.MEDIUM_IMPORT]):
            return None
        return _queue(essay, K.MEDIUM_IMPORT, not_before=medium_time(essay.published_at or timezone.now()))


def medium_time(published_at: dt.datetime) -> dt.datetime:
    """8:00 a.m. New York time on the day after *published_at*."""
    day = published_at.astimezone(posting_days.POSTING_ZONE).date() + dt.timedelta(days=MEDIUM_IMPORT_DAYS)
    return dt.datetime.combine(day, MEDIUM_IMPORT_TIME, tzinfo=posting_days.POSTING_ZONE)


def set_medium(essay: Essay, on: bool, *, today: bool = False, user=None, now: dt.datetime | None = None) -> str:
    """Turn "Also publish on Medium" on or off, or import the published essay today. Returns one sentence."""
    now = now or timezone.now()
    with transaction.atomic():
        essay = Essay.objects.select_for_update().get(id=essay.id)
        if today and not on:
            raise ReviewError("Say whether to put the essay on Medium.")
        essay.medium_enabled = bool(on)
        essay.save(update_fields=["medium_enabled", "updated_at"])
        open_jobs = _open(essay, [K.MEDIUM_IMPORT])
        if not on:
            _cancel(open_jobs, "The owner turned Medium off for this essay.")
            return "This essay won't go on Medium."
        if essay.medium_url:
            return "This essay is on Medium already."
        if not medium_ready(essay.workspace_id):
            return (
                "Medium is on for this essay, and the Mac has no Medium account set up yet. "
                f"Add it to {config_file(essay.workspace_id)} on the Mac."
            )
        if essay.status != S.PUBLISHED or not essay.substack_url:
            if today:
                raise ReviewError(
                    "The essay isn't published on Substack yet, so Medium has nothing to import. "
                    "Medium imports it the day after Substack publishes it."
                )
            return "Medium imports the essay at 8:00 a.m. New York time the day after Substack publishes it."
        at = now if today else max(medium_time(essay.published_at or now), now)
        queued = [j for j in open_jobs if j.status == J.QUEUED]
        if queued:
            queued[0].not_before = at
            queued[0].save(update_fields=["not_before", "updated_at"])
        elif not open_jobs:
            _queue(essay, K.MEDIUM_IMPORT, user=user, not_before=at)
    if today or at <= now:
        return "Your Mac imports the essay into Medium within a minute when it's on."
    return posting_days.sentence(f"Medium imports the essay on {posting_days.when_label(at)}")


# ---------------------------------------------------------------------------
# The Mac's claim and its reports
# ---------------------------------------------------------------------------


def claim(workspace, now: dt.datetime | None = None) -> EssayPublishJob | None:
    """Claim the next job whose time has come. One job at a time for each essay, so the Mac never edits one
    Substack draft from two browser steps. A job that no longer fits its essay is canceled here."""
    now = now or timezone.now()
    with transaction.atomic():
        rows = (
            EssayPublishJob.objects.select_for_update(skip_locked=True, of=("self",))
            .filter(workspace=workspace)
            .filter(Q(status=J.QUEUED) | Q(status=J.CLAIMED, claim_expires_at__lt=now))
            .filter(Q(not_before__isnull=True) | Q(not_before__lte=now))
            .select_related("essay")
            .order_by("created_at", "id")[:25]
        )
        for job in rows:
            busy = (
                EssayPublishJob.objects.filter(essay_id=job.essay_id, status=J.CLAIMED, claim_expires_at__gte=now)
                .exclude(id=job.id)
                .exists()
            )
            if busy:
                continue
            essay = job.essay
            stale = _stale(job, essay)
            if stale:
                job.status, job.reason, job.completed_at = J.CANCELED, stale, now
                job.save(update_fields=["status", "reason", "completed_at", "updated_at"])
                continue
            if job.kind == K.SUBSTACK_SCHEDULE and essay.substack_draft_url:
                # A draft exists from an earlier run: make that draft match instead of making a second one.
                job.kind, job.changes = K.SUBSTACK_UPDATE, ["text", "time"]
            job.status = J.CLAIMED
            job.claim_token = uuid.uuid4()
            job.claim_expires_at = now + dt.timedelta(seconds=CLAIM_SECONDS)
            job.claim_count += 1
            job.target_at = essay.scheduled_at if essay.status == S.SCHEDULED else None
            job.target_text = fingerprint(essay)
            job.save()
            return job
    return None


def _stale(job: EssayPublishJob, essay: Essay) -> str:
    """Why a job no longer fits its essay, or an empty string."""
    if essay.status == S.DISCARDED:
        return "The essay was discarded."
    if job.kind in SUBSTACK_KINDS:
        if essay.status == S.PUBLISHED:
            return "The essay is published."
        if job.kind == K.SUBSTACK_SCHEDULE and essay.status != S.SCHEDULED:
            return "The essay isn't scheduled."
        if job.kind == K.SUBSTACK_UPDATE and not essay.substack_draft_url:
            return "Substack has no draft of the essay to change."
    if job.kind == K.SUBSTACK_VERIFY:
        if essay.status == S.PUBLISHED:
            return "The essay is published."
        if essay.status != S.SCHEDULED or not essay.substack_scheduled_at:
            return "Substack doesn't hold the essay for a time."
    if job.kind == K.MEDIUM_IMPORT:
        if essay.status != S.PUBLISHED or not essay.substack_url:
            return "The essay isn't published on Substack."
        if not essay.medium_on:
            return "The owner turned Medium off for this essay."
        if essay.medium_url:
            return "The essay is on Medium already."
    return ""


def cartoon_api_url(essay: Essay) -> str:
    return f"/api/v1/review/essays/{essay.id}/cartoon"


def job_body(job: EssayPublishJob) -> dict:
    """What a claimed ``publish`` job carries: the job, the essay with its text, and where it goes."""
    from . import essays

    essay = job.essay
    setup = setup_of(essay.workspace_id)
    return {
        "publish": {
            "id": str(job.id),
            "kind": job.kind,
            "claim_token": str(job.claim_token) if job.claim_token else None,
            "changes": list(job.changes or []),
            "attempt": job.attempt,
            "checks_left": max(VERIFY_CHECKS - job.attempt, 0),
            "target_at": job.target_at.isoformat() if job.target_at else None,
            "essay": {
                **essays.payload(essay),
                "cartoon": bool(essay.cartoon_id),
                "cartoon_alt": essay.cartoon_alt,
                "cartoon_url": cartoon_api_url(essay) if essay.cartoon_id else None,
            },
            "substack": {
                "publication": setup.substack_url if setup else "",
                "draft_url": essay.substack_draft_url or None,
                "scheduled_at": essay.substack_scheduled_at.isoformat() if essay.substack_scheduled_at else None,
            },
            "medium": {"account": setup.medium_account if setup else ""},
        }
    }


def _claimed(workspace, job_id, claim_token) -> EssayPublishJob:
    job = EssayPublishJob.objects.select_for_update().filter(id=job_id, workspace=workspace).first()
    if job is None:
        raise ReviewError("That essay job isn't on the hub.", status=404)
    if job.status != J.CLAIMED or job.claim_token is None or str(job.claim_token) != str(claim_token):
        raise ReviewError("This claim is no longer held.", status=409)
    return job


def _instant(value) -> dt.datetime | None:
    if not value:
        return None
    try:
        when = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else None


def _clean_result(result) -> dict:
    if not isinstance(result, dict):
        return {}
    out = {}
    for key in ("draft_url", "public_url", "story_url", "edit_url", "scheduled_at", "read_back", "canonical"):
        if result.get(key):
            out[key] = str(result[key])[:1024]
    for key in ("cartoon_missing", "picture_missing", "unscheduled", "canonical_set", "text_written"):
        if key in result:
            out[key] = bool(result[key])
    return out


def done(workspace, job_id, claim_token, result: dict) -> EssayPublishJob:
    """The Mac finished a job. For Substack, ``result`` holds the draft's address and the time Substack shows (or
    ``unscheduled``); for a check, the public address the Mac already reported through ``/published``; for Medium,
    the story's address. A time that isn't the essay's time fails the job instead."""
    result = _clean_result(result)
    now = timezone.now()
    follow = None
    with transaction.atomic():
        job = _claimed(workspace, job_id, claim_token)
        essay = Essay.objects.select_for_update().get(id=job.essay_id)
        if job.kind in SUBSTACK_KINDS:
            draft = _https_or_blank(result.get("draft_url"))
            if not draft and not essay.substack_draft_url:
                raise ReviewError("Send the Substack draft's address.")
            at = _instant(result.get("scheduled_at"))
            unscheduled = bool(result.get("unscheduled")) or at is None
            if job.target_at is not None and (at is None or abs(at - job.target_at) > TIME_TOLERANCE):
                read = posting_days.when_label(at) if at else "no time"
                if draft:
                    essay.substack_draft_url = draft
                # The essay page says what Substack holds, and the alert says it isn't the essay's time.
                essay.substack_scheduled_at = at
                essay.save(update_fields=["substack_draft_url", "substack_scheduled_at", "updated_at"])
                return _fail_locked(
                    job,
                    essay,
                    reason=f"Substack shows {read}, and the essay's time is {posting_days.when_label(job.target_at)}.",
                    step="reading back the scheduled time",
                    result=result,
                    now=now,
                )
            if job.target_at is None and not unscheduled:
                return _fail_locked(
                    job,
                    essay,
                    reason=f"Substack still holds the essay for {posting_days.when_label(at)}.",
                    step="taking the essay off Substack's schedule",
                    result=result,
                    now=now,
                )
            essay.substack_draft_url = draft or essay.substack_draft_url
            essay.substack_scheduled_at = None if unscheduled else at
            essay.save(update_fields=["substack_draft_url", "substack_scheduled_at", "updated_at"])
            verify = _open(essay, [K.SUBSTACK_VERIFY])
            if essay.substack_scheduled_at is not None:
                when = essay.substack_scheduled_at + VERIFY_DELAY
                queued = [j for j in verify if j.status == J.QUEUED]
                if queued:
                    queued[0].not_before, queued[0].attempt = when, 0
                    queued[0].save(update_fields=["not_before", "attempt", "updated_at"])
                elif not verify:
                    _queue(essay, K.SUBSTACK_VERIFY, not_before=when)
            else:
                _cancel(verify, "Substack doesn't hold the essay for a time.")
            follow = _drift(job, essay)
        elif job.kind == K.SUBSTACK_VERIFY:
            if essay.status != S.PUBLISHED:
                raise ReviewError(
                    "Report the public address through /essays/{id}/published first. It marks the essay published.",
                    status=409,
                )
        elif job.kind == K.MEDIUM_IMPORT:
            story = _https_or_blank(result.get("story_url"))
            if not story or urlparse(story).hostname not in ("medium.com", "www.medium.com"):
                raise ReviewError("Send the Medium story's address on medium.com.")
            essay.medium_url = story
            essay.save(update_fields=["medium_url", "updated_at"])
        job.status, job.result, job.completed_at = J.DONE, result, now
        job.reason = job.step = ""
        job.claim_token = job.claim_expires_at = None
        job.save()
    if follow:
        sync_substack(essay, follow)
    _announce_done(job, essay)
    return job


def _drift(job: EssayPublishJob, essay: Essay) -> str | None:
    """The change the hub made while the Mac ran the job, if any, so one more update follows."""
    if essay.status in (S.PUBLISHED, S.DISCARDED):
        return None
    now_at = essay.scheduled_at if essay.status == S.SCHEDULED else None
    if (now_at is None) != (job.target_at is None):
        return "unschedule" if now_at is None else "time"
    if now_at is not None and abs(now_at - job.target_at) > TIME_TOLERANCE:
        return "time"
    if fingerprint(essay) != job.target_text:
        return "text"
    return None


def _announce_done(job: EssayPublishJob, essay: Essay) -> None:
    title = f'The essay "{essay.title}"'
    if job.kind in SUBSTACK_KINDS:
        if essay.substack_scheduled_at and (
            job.kind == K.SUBSTACK_SCHEDULE or "text" not in job.changes or "time" in job.changes
        ):
            words = posting_days.sentence(
                f"{title} is scheduled on Substack for {posting_days.when_label(essay.substack_scheduled_at)}"
            )
        elif essay.substack_scheduled_at:
            words = f'The Substack draft of the essay "{essay.title}" has your edit, and it stays scheduled.'
        elif job.target_at is None and "text" in job.changes and "unschedule" not in job.changes:
            words = f'The Substack draft of the essay "{essay.title}" has your edit.'
        else:
            words = f"{title} is off Substack's schedule. Substack keeps it as an unscheduled draft."
        if job.result.get("cartoon_missing"):
            words += " The cartoon isn't on the Substack draft; add it by hand."
        chat.agent_message(essay.workspace, words, changed=True)
    elif job.kind == K.MEDIUM_IMPORT:
        words = f'The essay "{essay.title}" is on Medium at {essay.medium_url}.'
        if job.result.get("picture_missing"):
            words += " The cartoon is missing on Medium; add it by hand."
        chat.agent_message(essay.workspace, words, changed=True)


def failed(workspace, job_id, claim_token, *, reason: str, step: str = "", result=None) -> EssayPublishJob:
    """The Mac couldn't finish a job. ``step`` is where it stopped and ``reason`` says why in plain words. A check
    that finds no live page waits ten minutes and runs again, three times in all, before the alert."""
    reason = " ".join(str(reason or "").split())[:MAX_REASON_CHARS]
    if not reason:
        raise ReviewError("Say in plain words why the job didn't finish.")
    with transaction.atomic():
        job = _claimed(workspace, job_id, claim_token)
        essay = Essay.objects.select_for_update().get(id=job.essay_id)
        return _fail_locked(job, essay, reason=reason, step=step, result=_clean_result(result), now=timezone.now())


def _fail_locked(job, essay, *, reason: str, step: str, result: dict, now: dt.datetime) -> EssayPublishJob:
    step = " ".join(str(step or "").split())[:200]
    if job.kind in SUBSTACK_KINDS:
        # The page says what Substack holds: the draft, and the time the Mac read there.
        draft = _https_or_blank(result.get("draft_url"))
        held = _instant(result.get("scheduled_at"))
        if draft and not essay.substack_draft_url:
            essay.substack_draft_url = draft
        if held is not None:
            essay.substack_scheduled_at = held
        elif result.get("unscheduled"):
            essay.substack_scheduled_at = None
        essay.save(update_fields=["substack_draft_url", "substack_scheduled_at", "updated_at"])
    job.reason, job.step, job.result = reason, step, result
    job.claim_token = job.claim_expires_at = None
    if job.kind == K.SUBSTACK_VERIFY and job.attempt + 1 < VERIFY_CHECKS:
        job.attempt += 1
        job.status, job.not_before = J.QUEUED, now + VERIFY_RETRY_WAIT
        job.save()
        return job
    if job.kind == K.SUBSTACK_VERIFY:
        job.attempt += 1
    job.status, job.completed_at = J.FAILED, now
    job.save()
    chat.agent_message(essay.workspace, alert_for(job, essay).sentence())
    return job


# ---------------------------------------------------------------------------
# The owner's actions on an alert
# ---------------------------------------------------------------------------


def retry(job: EssayPublishJob, user=None) -> EssayPublishJob:
    """Try again: queue the job's kind once more. A Substack job makes the existing draft match when there is one."""
    with transaction.atomic():
        essay = Essay.objects.select_for_update().get(id=job.essay_id)
        if job.kind in SUBSTACK_KINDS:
            if essay.status in (S.PUBLISHED, S.DISCARDED):
                raise ReviewError(
                    f"This essay is {essay.get_status_display().lower()}, so Substack needs nothing.", 409
                )
            if _open(essay, SUBSTACK_KINDS):
                raise ReviewError("Your Mac is already working on Substack for this essay.", status=409)
            if essay.substack_draft_url:
                return _queue(essay, K.SUBSTACK_UPDATE, user=user, changes=["text", "time"])
            if essay.status != S.SCHEDULED:
                raise ReviewError("The essay isn't scheduled. Schedule it, and your Mac puts it on Substack.", 409)
            return _queue(essay, K.SUBSTACK_SCHEDULE, user=user)
        if job.kind == K.SUBSTACK_VERIFY:
            if essay.status == S.PUBLISHED:
                raise ReviewError("The essay is published.", status=409)
            if _open(essay, [K.SUBSTACK_VERIFY]):
                raise ReviewError("Your Mac is already checking the Substack page.", status=409)
            return _queue(essay, K.SUBSTACK_VERIFY, user=user)
        if essay.status != S.PUBLISHED or not essay.substack_url:
            raise ReviewError("The essay isn't published on Substack, so Medium has nothing to import.", 409)
        if essay.medium_url:
            raise ReviewError("This essay is on Medium already.", status=409)
        if _open(essay, [K.MEDIUM_IMPORT]):
            raise ReviewError("Your Mac is already importing the essay into Medium.", status=409)
        essay.medium_enabled = True
        essay.save(update_fields=["medium_enabled", "updated_at"])
        return _queue(essay, K.MEDIUM_IMPORT, user=user)


def retry_latest(essay: Essay, user=None, *, family: str = "substack") -> EssayPublishJob:
    """Try again for the essay's latest alert of *family* (``substack`` or ``medium``), from the chat."""
    alert = next((a for a in alerts(essay.workspace, essay=essay) if a.family == family and a.retry), None)
    if alert is None:
        if family == "medium":
            raise ReviewError("Nothing failed on Medium for this essay.", status=409)
        raise ReviewError("Nothing failed on Substack for this essay.", status=409)
    return retry(EssayPublishJob.objects.get(id=alert.job_id), user)


def dismiss(job: EssayPublishJob) -> None:
    job.alert_dismissed_at = timezone.now()
    job.save(update_fields=["alert_dismissed_at", "updated_at"])


# ---------------------------------------------------------------------------
# What the pages and the chat show
# ---------------------------------------------------------------------------


def _substack_has_text(essay: Essay) -> bool:
    """True when the last Substack job that wrote the text wrote the essay's text as it is now: a job that finished,
    or one that failed after its text step (the Mac reports ``text_written``)."""
    last = (
        EssayPublishJob.objects.filter(essay=essay, kind__in=SUBSTACK_KINDS)
        .filter(Q(status=J.DONE) | Q(status=J.FAILED, result__text_written=True))
        .filter(Q(kind=K.SUBSTACK_SCHEDULE) | Q(changes__contains=["text"]))
        .order_by("-completed_at")
        .first()
    )
    return bool(last and last.target_text == fingerprint(essay))


def _last_failed(essay: Essay, kinds) -> EssayPublishJob | None:
    """The essay's latest job of *kinds*, when it failed."""
    last = (
        EssayPublishJob.objects.filter(essay=essay, kind__in=kinds).exclude(status=J.CANCELED).order_by("-created_at")
    )
    job = last.first()
    return job if job is not None and job.status == J.FAILED else None


def _family(kind: str) -> str:
    return "medium" if kind == K.MEDIUM_IMPORT else "substack"


@dataclass
class Alert:
    job_id: str
    kind: str
    family: str
    essay: Essay
    headline: str
    detail: list[str] = field(default_factory=list)
    links: list[tuple[str, str]] = field(default_factory=list)
    retry: bool = False
    cartoon: bool = False

    def sentence(self) -> str:
        return " ".join([posting_days.sentence(self.headline), *self.detail])


def _when(value) -> str:
    return posting_days.when_label(value) if value else ""


def handoff_url(essay: Essay) -> str:
    from . import essays

    return essays.url_for(essay) + "#publish-by-hand"


def alert_for(job: EssayPublishJob, essay: Essay) -> Alert:
    """The alert one failed job, or one job that left the cartoon out, raises: its words and its links."""
    draft = essay.substack_draft_url or (job.result or {}).get("draft_url") or ""
    links: list[tuple[str, str]] = []
    detail: list[str] = []
    stopped = posting_days.sentence(f"It stopped at {job.step}") if job.step else ""
    reason = posting_days.sentence(job.reason) if job.reason else ""
    alert = Alert(str(job.id), job.kind, _family(job.kind), essay, "")
    if job.status == J.DONE and job.kind in SUBSTACK_KINDS:
        alert.headline = "The cartoon isn't on the Substack draft. Add it by hand"
        if draft:
            links.append(("Open the Substack draft", draft))
        alert.cartoon = bool(essay.cartoon_id)
    elif job.status == J.DONE and job.kind == K.MEDIUM_IMPORT:
        alert.headline = "The cartoon is missing on Medium. Add it by hand"
        edit = (job.result or {}).get("edit_url") or essay.medium_url
        if edit:
            links.append(("Open the Medium story", edit))
        alert.cartoon = bool(essay.cartoon_id)
    elif job.kind == K.SUBSTACK_SCHEDULE:
        alert.headline = "The essay isn't scheduled on Substack"
        detail += [reason, stopped]
        held = (job.result or {}).get("scheduled_at")
        if draft and held:
            detail.append(posting_days.sentence(f"Substack holds the draft for {_when(_instant(held))}"))
        elif draft:
            detail.append("Substack has an unscheduled draft of it.")
        else:
            detail.append("Substack has nothing of it yet.")
        if essay.scheduled_at:
            detail.append(posting_days.sentence(f"The hub has it scheduled for {_when(essay.scheduled_at)}"))
        alert.retry = True
    elif job.kind == K.SUBSTACK_UPDATE:
        alert.headline = "Substack didn't take the change"
        detail += [reason, stopped]
        held = essay.substack_scheduled_at
        if "unschedule" in job.changes and held:
            detail.append(
                f"Substack still has it scheduled for {_when(held)}, so Substack publishes it then unless you "
                "unschedule it there. The hub has it unscheduled."
            )
        elif "time" in job.changes:
            hub_side = _when(essay.scheduled_at) if essay.status == S.SCHEDULED and essay.scheduled_at else "no time"
            sub_side = f"the earlier time, {_when(held)}" if held else "no time"
            detail.append(posting_days.sentence(f"Substack still holds {sub_side}, and the hub has {hub_side}"))
        if "text" in job.changes and not _substack_has_text(essay):
            detail.append("Substack still has the earlier text. The hub has your edit.")
        alert.retry = True
    elif job.kind == K.SUBSTACK_VERIFY:
        alert.headline = "Substack didn't publish the essay at its time"
        detail += [reason, "The post and the tweet that introduce it stay held until the essay has its address."]
        alert.retry = True
    else:
        alert.headline = "Medium couldn't import the essay"
        detail += [reason, stopped, "Nothing was published on Medium."]
        alert.retry = True
    if (job.kind in SUBSTACK_KINDS or job.kind == K.SUBSTACK_VERIFY) and job.status != J.DONE and draft:
        links.append(("Open the Substack draft", draft))
    if job.status != J.DONE:
        links.append(
            ("Publish by hand" if job.kind != K.MEDIUM_IMPORT else "Open the paste-ready view", handoff_url(essay))
        )
    alert.detail = [d for d in detail if d]
    alert.links = links
    return alert


def alerts(workspace, *, essay: Essay | None = None, now: dt.datetime | None = None) -> list[Alert]:
    """Each open alert: a job that failed with no later job of its kind for the essay, or one that left the cartoon
    out. An alert stays until the job runs again or the owner dismisses it."""
    now = now or timezone.now()
    rows = (
        EssayPublishJob.objects.filter(
            workspace=workspace, alert_dismissed_at__isnull=True, updated_at__gte=now - ALERT_DAYS
        )
        .filter(
            Q(status=J.FAILED)
            | Q(status=J.DONE, result__cartoon_missing=True)
            | Q(status=J.DONE, result__picture_missing=True)
        )
        .select_related("essay", "essay__workspace")
        .order_by("-updated_at")
    )
    if essay is not None:
        rows = rows.filter(essay=essay)
    out = []
    for job in rows:
        if job.essay.status == S.DISCARDED:
            continue
        if job.status == J.FAILED:
            kinds = (
                [K.MEDIUM_IMPORT]
                if job.kind == K.MEDIUM_IMPORT
                else [job.kind]
                if job.kind == K.SUBSTACK_VERIFY
                else SUBSTACK_KINDS
            )
            later = EssayPublishJob.objects.filter(essay_id=job.essay_id, kind__in=kinds, created_at__gt=job.created_at)
            if later.exists():
                continue
            if job.kind in SUBSTACK_KINDS and job.essay.status == S.PUBLISHED:
                continue
            if job.kind == K.MEDIUM_IMPORT and job.essay.medium_url:
                continue
        out.append(alert_for(job, job.essay))
    return out


def substack_status(essay: Essay, now: dt.datetime | None = None) -> dict:
    """The essay's Substack line: ``label``, ``detail``, ``draft_url``, and ``working`` while the Mac runs a job."""
    now = now or timezone.now()
    ready = substack_ready(essay.workspace_id)
    out = {"label": "", "detail": "", "draft_url": essay.substack_draft_url or "", "working": False, "setup": ready}
    if essay.status == S.PUBLISHED:
        out["label"] = "Published on Substack" if essay.substack_url else ""
        return out
    jobs = list(
        EssayPublishJob.objects.filter(essay=essay, status__in=EssayPublishJob.OPEN_STATUSES).order_by("created_at")
    )
    kinds = {j.kind for j in jobs}
    if K.SUBSTACK_UPDATE in kinds:
        out.update(label="Updating Substack", working=True)
        out["detail"] = (
            "Your Mac is making the Substack draft match. The draft link opens Substack's last saved version."
        )
        return out
    if K.SUBSTACK_SCHEDULE in kinds:
        out.update(label="Scheduling on Substack", working=True)
        out["detail"] = "Your Mac makes the draft and sets Substack's scheduler within a minute when it's on."
        return out
    if essay.substack_scheduled_at and not _holds_essay_time(essay):
        out["label"] = posting_days.sentence(
            f"Substack holds it for {_when(essay.substack_scheduled_at)}, which isn't the essay's time"
        )
        out["detail"] = "Press Try again in the alert to make Substack match, or change the time in the draft."
        return out
    if essay.substack_scheduled_at and essay.status == S.SCHEDULED and _last_failed(essay, [K.SUBSTACK_VERIFY]):
        out["label"] = "Substack didn't publish it at its time: the public page wasn't live after three checks."
        out["detail"] = "Publish it by hand from this page, or press Try again in the alert to check once more."
        return out
    if essay.substack_scheduled_at and essay.status == S.SCHEDULED:
        if essay.substack_scheduled_at <= now:
            out["label"] = "Substack publishes it at its time. Your Mac is checking the public page."
        else:
            out["label"] = posting_days.sentence(f"Scheduled on Substack for {_when(essay.substack_scheduled_at)}")
            out["detail"] = posting_days.sentence(
                f"Your Mac checks the public page at {_when(essay.substack_scheduled_at + VERIFY_DELAY)}"
            )
        return out
    if essay.substack_draft_url:
        out["label"] = "On Substack as an unscheduled draft."
        return out
    if not ready:
        out["label"] = "Substack isn't set up on the Mac yet."
        out["detail"] = (
            f"Add the publication's address to {config_file(essay.workspace_id)} on the Mac. Until then, at the "
            "essay's time, publish it by hand from this page."
        )
    elif essay.status == S.REVIEW:
        out["label"] = "Not on Substack yet."
        out["detail"] = (
            "When you schedule it, your Mac makes the Substack draft and sets Substack's scheduler to its time."
        )
    return out


def medium_status(essay: Essay, now: dt.datetime | None = None) -> dict:
    """The essay's Medium line: ``label``, ``on``, ``url``."""
    now = now or timezone.now()
    out = {"label": "", "on": essay.medium_on, "url": essay.medium_url or ""}
    if essay.medium_url:
        out["label"] = "On Medium"
        return out
    if not essay.medium_on:
        out["label"] = "This essay won't go on Medium."
        return out
    job = (
        EssayPublishJob.objects.filter(essay=essay, kind=K.MEDIUM_IMPORT, status__in=EssayPublishJob.OPEN_STATUSES)
        .order_by("created_at")
        .first()
    )
    if job is None and _last_failed(essay, [K.MEDIUM_IMPORT]):
        out["label"] = "Medium couldn't import it. The alert says why."
    elif job is not None and job.status == J.CLAIMED:
        out["label"] = "Your Mac is importing it into Medium."
    elif job is not None and job.not_before and job.not_before > now:
        out["label"] = posting_days.sentence(f"Medium imports it on {_when(job.not_before)}")
    elif job is not None:
        out["label"] = "Your Mac imports it into Medium within a minute when it's on."
    elif not medium_ready(essay.workspace_id):
        out["label"] = (
            f"Medium isn't set up on the Mac yet. Add the Medium account to {config_file(essay.workspace_id)}."
        )
    else:
        out["label"] = "Medium imports it at 8:00 a.m. New York time the day after Substack publishes it."
    return out


def _holds_essay_time(essay: Essay) -> bool:
    """True when the time Substack holds is the essay's time."""
    return bool(
        essay.status == S.SCHEDULED
        and essay.scheduled_at
        and essay.substack_scheduled_at
        and abs(essay.substack_scheduled_at - essay.scheduled_at) <= TIME_TOLERANCE
    )


def on_substack(essay: Essay, now: dt.datetime | None = None) -> bool:
    """True when Substack holds the scheduled essay at its time and the hub is waiting for it to go live, with no
    failed check: the Scheduled page then shows no paste-ready view, so the essay isn't published twice."""
    if not _holds_essay_time(essay):
        return False
    last = (
        EssayPublishJob.objects.filter(essay=essay, kind=K.SUBSTACK_VERIFY)
        .exclude(status=J.CANCELED)
        .order_by("-created_at")
        .first()
    )
    return not (last is not None and last.status == J.FAILED)


def chat_payload(essay: Essay, now: dt.datetime | None = None) -> dict:
    """The Substack and Medium state as the chat reads it, for "is the essay on Substack?"."""
    sub = substack_status(essay, now)
    med = medium_status(essay, now)
    return {
        "substack": {
            "label": " ".join(x for x in (sub["label"], sub["detail"]) if x),
            "draft_url": sub["draft_url"] or None,
            "scheduled_at": essay.substack_scheduled_at.isoformat() if essay.substack_scheduled_at else None,
            "setup": sub["setup"],
        },
        "medium": {"on": med["on"], "label": med["label"], "url": med["url"] or None},
        "publishing_alerts": [a.sentence() for a in alerts(essay.workspace, essay=essay, now=now)],
    }


def alert_view(alert: Alert, workspace) -> dict:
    """An alert as the templates show it, with the action addresses."""
    from . import essays

    essay = alert.essay
    action = lambda name: reverse(  # noqa: E731 - a short local helper
        "review:essay_action", kwargs={"workspace_id": workspace.id, "essay_id": essay.id, "action": name}
    )
    return {
        "a": alert,
        "essay_url": essays.url_for(essay),
        "retry_url": action("retry") if alert.retry else "",
        "dismiss_url": action("dismiss"),
        "cartoon_download": reverse("review:essay_cartoon", kwargs={"workspace_id": workspace.id, "essay_id": essay.id})
        if alert.cartoon
        else "",
    }
