"""Long-form essays for Substack and Medium (EXE-282 phase 7).

The owner drags an idea on the Essays Ideas board to Write these, or presses "Produce essay" on a written post or
tweet. Since 8 December 2026 an essay is written in two stages (``essay_arguments``): GPT drafts its argument as
soon as he picks it, he edits it or asks for changes, and he presses "Approve argument". Only then does the Mac
claim the essay output with the kind ``write`` (when its claim says ``essays``), on any day. GPT writes the essay
from the approved argument in the style of his Medium essays, with a cartoon, and sends it here (``written``). Since
EXE-328 the essay job writes only the essay. The owner presses "Produce LinkedIn post" or "Produce tweet" on the
essay to write a piece that introduces it, through the job kind ``piece``.

The essay has its own page. A direct edit there saves at once and keeps the schedule; the hub runs the essay's
checks that need no model (``check_text``). A change the owner asks for in the essay's chat goes to GPT on the Mac
(the job kind ``essay``) and returns a scheduled essay to review.

The essay's default time is the next open Wednesday at 8:00 a.m. New York time, one essay a Wednesday. Since phase
8, Schedule also queues the Substack job when the Mac has a Substack publication set up (``essay_publishing``): the
Mac schedules it on Substack, checks the public page at its time, and reports the address. Without that setup, at
its time it is "Ready to publish": the owner copies it into Substack and saves its address under "Published at"
(``published``).

Publishing the essay doesn't approve the LinkedIn post or the tweet that introduce it. Each one posts only after
the owner presses Schedule on its own page. He can press it before the essay has its address: the piece is then
"Scheduled: waits for the essay's address" and holds no slot. Its time is the default (the tweet 30 minutes after
the essay is published, the post in the next open business-day slot after it) or a time he picked, never before
the essay's time. Saving the Substack address fills the address into both pieces and schedules only the pieces he
scheduled. A piece he didn't schedule stays in review with the address and posts nothing.
"""

from __future__ import annotations

import datetime as dt
import re
import uuid
from urllib.parse import urlparse

from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import Post
from apps.composer.services import save_post_version

from . import chat, markdown, posting_days
from .models import ESSAY_LINK_PLACEHOLDER, EditCheck, Essay, EssayArgument, EssayPieceJob, IdeaOutput, Tweet
from .services import ReviewError

S = Essay.Status
PLACEHOLDER = ESSAY_LINK_PLACEHOLDER
HOLD = "Waits for the essay's address"
SCHEDULED_HELD = "Scheduled: waits for the essay's address"
NOT_SCHEDULED = "Not scheduled"
PIECE_WORDS = {"post": "LinkedIn post", "tweet": "tweet"}
# The default time of each introduction piece in words, as its Schedule panel says it.
DEFAULT_WORDS = {
    "tweet": "30 minutes after the essay is published",
    "post": "the next open business-day slot after the essay is published",
}
# The essay rules the hub checks after a direct edit. The Mac's essay check uses the same numbers
# (content-engine/weekly-posts/essay.cjs). Eliot's Medium essays run about 1,200 to 3,000 words, with up to nine
# short section headings (content-engine/voice/essays/ESSAY-STYLE.md, 8 December 2026).
ESSAY_WORDS = (1000, 3000)
WORD_RULE = f"Essays run {ESSAY_WORDS[0]:,} to {ESSAY_WORDS[1]:,} words."
TITLE_MAX_WORDS = 14
SUBTITLE_WORDS = (4, 24)
MAX_HEADINGS = 9
MAX_TITLE_CHARS = 300
MAX_BODY_CHARS = 60000
CLAIM_SECONDS = 60 * 60
MAX_CLAIM_SECONDS = 2 * 60 * 60
MAX_CHANGE_CHARS = 4000
MAX_URL_CHARS = 1024
MAX_REASON_CHARS = 1000
PIECES = ("post", "tweet")
PJ = EssayPieceJob.Status


# ---------------------------------------------------------------------------
# States and times
# ---------------------------------------------------------------------------


def is_ready_to_publish(essay: Essay, now: dt.datetime | None = None) -> bool:
    """Scheduled, and its time has come: the owner copies it into Substack and saves its address."""
    now = now or timezone.now()
    return essay.status == S.SCHEDULED and essay.scheduled_at is not None and essay.scheduled_at <= now


def state(essay: Essay, now: dt.datetime | None = None) -> str:
    """``review``, ``changing``, ``scheduled``, ``publishing``, ``ready``, ``published``, or ``discarded``.

    ``publishing``: its time has come and Substack holds it (phase 8), so the Mac is checking the public page.
    ``ready``: its time has come and the owner publishes it by hand.
    """
    from . import essay_publishing

    if essay.status == S.REVIEW and essay.change_request:
        return "changing"
    if is_ready_to_publish(essay, now):
        return "publishing" if essay_publishing.on_substack(essay, now) else "ready"
    return essay.status


STATE_LABELS = {
    "review": "Ready for review",
    "changing": "Being changed",
    "scheduled": "Scheduled",
    "publishing": "Publishing on Substack",
    "ready": "Ready to publish",
    "published": "Published",
    "discarded": "Discarded",
}


def publish_time(essay: Essay) -> dt.datetime | None:
    """The time the introduction pieces count from: the essay's scheduled time, or when it was published."""
    return essay.scheduled_at or essay.published_at


def intro_tweet_time(essay: Essay, now: dt.datetime | None = None) -> tuple[dt.datetime | None, bool]:
    """When the introduction tweet posts, and whether the owner picked the time. ``None`` with no essay time yet."""
    if essay.intro_tweet_at is not None:
        return essay.intro_tweet_at, True
    base = publish_time(essay)
    return (posting_days.intro_tweet_default(base), False) if base else (None, False)


def _intro_account(essay: Essay):
    if essay.intro_post_id is None:
        return None
    pp = essay.intro_post.platform_posts.select_related("social_account").order_by("created_at").first()
    return pp.social_account if pp else None


def intro_post_time(essay: Essay, now: dt.datetime | None = None) -> tuple[dt.datetime | None, bool]:
    """When the introduction post posts, and whether the owner picked the time. ``None`` with no essay time yet."""
    now = now or timezone.now()
    if essay.intro_post_at is not None:
        return essay.intro_post_at, True
    base = publish_time(essay)
    account = _intro_account(essay)
    if base is None or account is None:
        return None, False
    return posting_days.intro_post_default(account, base, now=now, exclude_post=essay.intro_post), False


def intro_time(essay: Essay, which: str, now: dt.datetime | None = None) -> tuple[dt.datetime | None, bool]:
    return intro_post_time(essay, now) if which == "post" else intro_tweet_time(essay, now)


def default_slot(essay: Essay, now: dt.datetime | None = None) -> dt.datetime | None:
    """Where Schedule with no picked time puts the essay: its own Wednesday when it has one, or the next open one."""
    return posting_days.next_essay_slot(essay.workspace_id, now=now, exclude_essay_id=essay.id)


# ---------------------------------------------------------------------------
# The introduction pieces and their hold
# ---------------------------------------------------------------------------


def essay_of_post(post) -> Essay | None:
    """The essay a LinkedIn post introduces, or ``None``."""
    if post is None:
        return None
    return Essay.objects.filter(intro_post=post).exclude(status=S.DISCARDED).first()


def essay_of_tweet(tweet) -> Essay | None:
    """The essay a tweet introduces, or ``None``."""
    if tweet is None:
        return None
    return Essay.objects.filter(intro_tweet=tweet).exclude(status=S.DISCARDED).first()


def held(essay: Essay | None) -> bool:
    """True while an introduction piece waits for the essay's Substack address."""
    return essay is not None and not essay.substack_url


def _which(which: str) -> str:
    if which not in PIECE_WORDS:
        raise ReviewError("Name the post or the tweet.")
    return which


def intro_scheduled(essay: Essay, which: str) -> bool:
    """True when the owner pressed Schedule on the piece before the essay had its address."""
    return getattr(essay, f"intro_{_which(which)}_scheduled_at") is not None


def intro_early(essay: Essay, which: str) -> dt.datetime | None:
    """The time the owner picked for a piece when it falls before the essay's time, after the essay moved."""
    picked = getattr(essay, f"intro_{_which(which)}_at")
    base = publish_time(essay)
    return picked if picked is not None and base is not None and picked < base else None


def intro_when(essay: Essay, which: str, now: dt.datetime | None = None) -> str:
    """When a piece the owner scheduled before the essay's address posts, in one or two sentences."""
    picked = getattr(essay, f"intro_{_which(which)}_at")
    if picked is not None:
        words = posting_days.sentence(f"It posts at {posting_days.when_label(picked)}, the time you picked")
        base = intro_early(essay, which) and publish_time(essay)
        if base:
            words += " " + posting_days.sentence(
                f"That's before the essay's time, {posting_days.when_label(base)}, so pick a later time"
            )
        return words
    words = "It posts 30 minutes" if which == "tweet" else "It posts in the next open business-day slot"
    words += " after the essay is published."
    at, _picked = intro_time(essay, which, now)
    if at is not None:
        words += " " + posting_days.sentence(f"At the essay's time, that's {posting_days.when_label(at)}")
    return words


def schedule_held(
    essay: Essay, which: str, user, *, at: dt.datetime | None = None, now: dt.datetime | None = None
) -> Essay:
    """Schedule an introduction piece before the essay has its address: the owner's Schedule press on its page.

    The piece holds no slot and posts nothing until the essay has its address. Then it goes in at *at*, or at its
    default when *at* is None. A picked time before the essay's time is refused. Pressing it again changes the time.
    """
    which = _which(which)
    word = PIECE_WORDS[which]
    now = now or timezone.now()
    if at is not None:
        if at.tzinfo is None:
            raise ReviewError("Give the time with its time zone.")
        if posting_days.minute_passed(at, now):
            raise ReviewError(posting_days.TIME_PASSED)
    with transaction.atomic():
        essay = _locked(essay)
        if not held(essay):
            raise ReviewError("The essay has its address. Schedule the piece from its page.", status=409)
        base = publish_time(essay)
        if at is not None and base is not None and at < base:
            raise ReviewError(
                posting_days.sentence(f"Pick a time after the essay's time, {posting_days.when_label(base)}")
                + f" The {word} introduces the essay, so it can't post before it."
            )
        setattr(essay, f"intro_{which}_at", at)
        setattr(essay, f"intro_{which}_scheduled_at", now)
        setattr(essay, f"intro_{which}_scheduled_by", user)
        essay.save(
            update_fields=[
                f"intro_{which}_at",
                f"intro_{which}_scheduled_at",
                f"intro_{which}_scheduled_by",
                "updated_at",
            ]
        )
    return essay


def unschedule_held(essay: Essay, which: str) -> Essay:
    """Take back a Schedule press made before the essay's address. The piece stays in review and posts nothing."""
    which = _which(which)
    with transaction.atomic():
        essay = _locked(essay)
        if not intro_scheduled(essay, which):
            raise ReviewError(f"This {PIECE_WORDS[which]} isn't scheduled.", status=409)
        setattr(essay, f"intro_{which}_at", None)
        setattr(essay, f"intro_{which}_scheduled_at", None)
        setattr(essay, f"intro_{which}_scheduled_by", None)
        essay.save(
            update_fields=[
                f"intro_{which}_at",
                f"intro_{which}_scheduled_at",
                f"intro_{which}_scheduled_by",
                "updated_at",
            ]
        )
    return essay


def hold_post(post, user, *, at: dt.datetime | None = None, now: dt.datetime | None = None) -> list[str] | None:
    """Schedule on a LinkedIn post that introduces an essay with no address yet. ``None`` for any other post."""
    essay = essay_of_post(post)
    if not held(essay):
        return None
    essay = schedule_held(essay, "post", user, at=at, now=now)
    return [posting_days.sentence(SCHEDULED_HELD) + " " + intro_when(essay, "post", now)]


def hold_tweet(tweet, user, *, at: dt.datetime | None = None, now: dt.datetime | None = None) -> bool:
    """Schedule on a tweet that introduces an essay with no address yet. False for any other tweet."""
    essay = essay_of_tweet(tweet)
    if not held(essay):
        return False
    schedule_held(essay, "tweet", user, at=at, now=now)
    return True


def unhold_post(post) -> str | None:
    """Unschedule on a LinkedIn post that introduces an essay with no address yet. ``None`` for any other post."""
    essay = essay_of_post(post)
    if not held(essay):
        return None
    unschedule_held(essay, "post")
    return "Unscheduled. It stays in review and posts nothing until you schedule it."


def unhold_tweet(tweet) -> bool:
    """Unschedule on a tweet that introduces an essay with no address yet. False for any other tweet."""
    essay = essay_of_tweet(tweet)
    if not held(essay):
        return False
    unschedule_held(essay, "tweet")
    return True


def address_of_post(post) -> str:
    """The Substack address of the essay a post introduces, once it has one."""
    essay = essay_of_post(post)
    return essay.substack_url if essay is not None else ""


def address_of_tweet(tweet) -> str:
    """The Substack address of the essay a tweet introduces, once it has one."""
    essay = essay_of_tweet(tweet)
    return essay.substack_url if essay is not None else ""


def fill_address(text: str, url: str) -> str:
    """*text* with the essay's address in place of the placeholder, or on its own last line when there is none."""
    text = text or ""
    if PLACEHOLDER in text:
        return text.replace(PLACEHOLDER, url)
    if url in text:
        return text
    return f"{text.rstrip()}\n\n{url}"


# ---------------------------------------------------------------------------
# The Mac's essay: the write job's result
# ---------------------------------------------------------------------------


def _text(value, what: str, limit: int) -> str:
    text = "\n".join(line.rstrip() for line in str(value or "").replace("\r\n", "\n").strip().split("\n"))
    if not text:
        raise ReviewError(f"The essay has no {what}.")
    if len(text) > limit:
        raise ReviewError(f"The essay's {what} is longer than {limit:,} characters.")
    return text


def _one_line(value, what: str) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > MAX_TITLE_CHARS:
        raise ReviewError(f"The essay's {what} is longer than {MAX_TITLE_CHARS} characters.")
    return text


def written(workspace, output_id, claim_token, data: dict, written_from: str | None = None) -> IdeaOutput:
    """Put the essay the Mac wrote from an idea on the Essays page, with the pieces that introduce it, if any.

    *data* holds ``essay`` (``title``, ``subtitle``, ``body`` in Markdown, ``context``, ``cartoon_media_id``,
    ``cartoon_alt``), and optionally ``intro_post_id`` (the LinkedIn post the Mac submitted to the Review board)
    and ``tweet`` (the tweet's ``text`` and ``context``). An essay arrives with both pieces, one, or neither
    (EXE-328): the owner produces a piece from the essay's page when he wants it. A piece the Mac was asked for
    and couldn't write is listed in ``missing`` as ``{"piece": "tweet", "reason": "..."}``, and the essay's page
    offers Try again. A piece that isn't sent and isn't listed was never requested, and isn't missing. A sent piece
    holds the placeholder where the essay's address goes. A repeat of the same call returns the same output.
    """
    from apps.media_library.models import MediaAsset

    from . import ideas

    if not isinstance(data, dict) or not isinstance(data.get("essay"), dict):
        raise ReviewError("Send the essay as an object with its title, subtitle, body, and context.")
    row = data["essay"]
    title = _one_line(row.get("title"), "title")
    if not title:
        raise ReviewError("The essay has no title.")
    subtitle = _one_line(row.get("subtitle"), "subtitle")
    body = _text(row.get("body"), "body", MAX_BODY_CHARS)
    context = row.get("context") if isinstance(row.get("context"), dict) else {}
    missing = _missing_of(data.get("missing"))
    tweet_row = data.get("tweet")
    if "tweet" in missing:
        if tweet_row:
            raise ReviewError("The tweet is listed as missing and sent too. Send one or the other.")
        tweet_row = None
    elif tweet_row:
        _check_tweet_row(tweet_row)
    if "post" in missing and data.get("intro_post_id"):
        raise ReviewError("The LinkedIn post is listed as missing and sent too. Send one or the other.")
    with transaction.atomic():
        out = ideas._claimed_output(workspace, output_id, claim_token)
        if out.format != ideas.ESSAY:
            raise ReviewError("That output isn't an essay.", status=409)
        if out.status == ideas.OUT.WRITTEN:
            return out
        idea = out.idea
        if ideas.column_of(idea) == ideas.DISCARDED and ideas.pipeline_of(idea) == ideas.ESSAY:
            out.delete()
            raise ReviewError("The idea was discarded while its essay was written, so the essay wasn't added.", 409)
        post = None
        if data.get("intro_post_id"):
            post = Post.objects.filter(id=data["intro_post_id"], workspace=workspace).first()
            if post is None:
                raise ReviewError("The post that introduces the essay isn't on the hub.", status=404)
            if PLACEHOLDER not in (post.caption or ""):
                raise ReviewError(f"The post that introduces the essay must hold {PLACEHOLDER} where the address goes.")
        cartoon = None
        if row.get("cartoon_media_id"):
            cartoon = MediaAsset.objects.filter(id=row["cartoon_media_id"], workspace=workspace).first()
            if cartoon is None:
                raise ReviewError("The essay's cartoon isn't in the media library.", status=404)
        tweet = _submit_tweet(workspace, idea, tweet_row) if tweet_row else None
        essay = Essay.objects.select_for_update().filter(workspace=workspace, source_id=f"idea:{idea.id}:essay").first()
        if essay is None:
            essay = Essay(workspace=workspace, source_id=f"idea:{idea.id}:essay")
        essay.idea = idea
        essay.title = essay.written_title = title
        essay.subtitle = essay.written_subtitle = subtitle
        essay.body = essay.written_body = body
        essay.context = context
        essay.cartoon = cartoon
        essay.cartoon_alt = " ".join(str(row.get("cartoon_alt") or "").split())
        essay.status = S.REVIEW
        # A repeat write keeps the pieces the owner produced since, unless the Mac sent them again.
        essay.intro_post = post or essay.intro_post
        essay.intro_tweet = tweet or essay.intro_tweet
        essay.missing_pieces = missing or None
        essay.save()
        out.essay, out.status, out.failure_reason = essay, ideas.OUT.WRITTEN, ""
        out.completed_at = timezone.now()
        out.written_from = ideas._written_from(written_from)
        out.save(update_fields=["essay", "status", "failure_reason", "completed_at", "written_from", "updated_at"])
    ideas.settle(idea)
    sent = [p for p, row_ in (("post", data.get("intro_post_id")), ("tweet", tweet_row)) if row_]
    chat.agent_message(workspace, _written_message(title, missing, sent), changed=True)
    return out


def _written_message(title: str, missing: dict, sent=PIECES) -> str:
    text = f'The essay "{title}" is ready to review on the Essays page'
    written = [w for p, w in (("post", "the LinkedIn post"), ("tweet", "the tweet")) if p in sent and p not in missing]
    if len(written) == 2:
        text += f", with {written[0]} and {written[1]} that introduce it."
    elif written:
        text += f", with {written[0]} that introduces it."
    else:
        text += "."
    for piece in PIECES:
        if piece in missing:
            text += " " + posting_days.sentence(f"The {PIECE_WORDS[piece]} wasn't written: {missing[piece]}")
    if missing:
        text += " Press Try again on the essay's page, or ask here to write it again."
    else:
        text += " Press Produce LinkedIn post or Produce tweet on its page to write one that introduces it."
    return text + " Nothing is scheduled."


def _missing_of(rows) -> dict:
    """The pieces the Mac couldn't write, from ``missing``: a list of ``{"piece", "reason"}``."""
    if not rows:
        return {}
    if not isinstance(rows, list):
        raise ReviewError("Send missing as a list of pieces, each with its reason.")
    found = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("piece") not in PIECES:
            raise ReviewError('Name each missing piece as "post" or "tweet".')
        reason = " ".join(str(row.get("reason") or "").split())[:MAX_REASON_CHARS]
        found[row["piece"]] = reason or "The Mac gave no reason."
    return found


def _check_tweet_row(tweet_row) -> None:
    if not isinstance(tweet_row, dict) or not str(tweet_row.get("text") or "").strip():
        raise ReviewError("Send the tweet that introduces the essay.")
    if PLACEHOLDER not in str(tweet_row.get("text")):
        raise ReviewError(f"The tweet that introduces the essay must hold {PLACEHOLDER} where the address goes.")


def _submit_tweet(workspace, idea, tweet_row: dict) -> Tweet:
    from . import ideas, tweets

    review_row = ideas._row(idea)
    return tweets.submit(
        workspace,
        [
            {
                **tweet_row,
                "source_id": f"idea:{idea.id}:essay-tweet",
                "batch": review_row.batch if review_row else "",
                "number": review_row.number if review_row else 0,
            }
        ],
    )["tweets"][0]


# ---------------------------------------------------------------------------
# A piece the Mac couldn't write: Try again writes only that piece (the job kind "piece")
# ---------------------------------------------------------------------------


def missing_reason(essay: Essay, piece: str) -> str:
    """Why a piece wasn't written, or an empty string when it was."""
    return str((essay.missing_pieces or {}).get(piece) or "")


def open_piece_job(essay: Essay, piece: str) -> EssayPieceJob | None:
    return essay.piece_jobs.filter(piece=piece, status__in=EssayPieceJob.OPEN_STATUSES).first()


def missing_line(essay: Essay, piece: str) -> str:
    """ "not written. <reason>", or that the Mac is writing it again. Empty when the piece is written or was never
    requested."""
    reason = missing_reason(essay, piece)
    if not reason:
        return ""
    if open_piece_job(essay, piece) is not None:
        return "not written yet. Your Mac is writing it again from the essay's folder."
    return posting_days.sentence(f"not written. {reason}")


def piece_written_already(essay: Essay, piece: str) -> bool:
    return bool(essay.intro_post_id if piece == "post" else essay.intro_tweet_id)


def piece_state(essay: Essay, piece: str) -> str | None:
    """``written``, ``queued``, ``writing``, ``failed``, or ``None`` for a piece never requested. A piece never
    requested is not missing, and shows nothing."""
    from . import ideas

    return ideas.piece_status(essay, piece)


def produce_options(essay: Essay) -> list[dict]:
    """The pieces the essay's page and card offer to produce: the LinkedIn post and the tweet that introduce it,
    each not yet requested. A piece that failed shows its reason with Try again, and isn't offered here."""
    return [
        {"piece": piece, "label": f"Produce {PIECE_WORDS[piece]}"}
        for piece in PIECES
        if piece_state(essay, piece) is None and not _produced_apart(essay, piece)
    ]


def _produced_apart(essay: Essay, piece: str) -> bool:
    """True when the idea already has a LinkedIn output or a tweet output of its own: Produce leaves it as it is."""
    from . import ideas

    if essay.idea_id is None:
        return False
    return IdeaOutput.objects.filter(idea_id=essay.idea_id, format=ideas.FORMAT_OF_PIECE[piece]).exists()


def retry_piece(essay: Essay, piece: str, user=None) -> EssayPieceJob:
    """Queue writing one introduction piece: "Produce LinkedIn post", "Produce tweet", or Try again after a failure.

    The Mac reuses the saved essay and cartoon. A piece never requested is queued as it is for the first time. A
    second press while one is queued returns the same job. A piece already written, or an idea that already has
    a post or a tweet of its own, stays as it is (EXE-328).
    """
    if piece not in PIECES:
        raise ReviewError('Name the piece as "post" or "tweet".')
    with transaction.atomic():
        essay = _locked(essay)
        if essay.status == S.DISCARDED:
            raise ReviewError("This essay is discarded.", status=409)
        if piece_written_already(essay, piece):
            raise ReviewError(f"The {PIECE_WORDS[piece]} that introduces this essay is written.", status=409)
        if _produced_apart(essay, piece):
            raise ReviewError(
                f"This idea already has its own {PIECE_WORDS[piece]}. Producing one from the essay leaves it as it is, "
                "so none is added.",
                status=409,
            )
        job = open_piece_job(essay, piece)
        if job is None:
            job = EssayPieceJob.objects.create(
                workspace=essay.workspace, essay=essay, piece=piece, created_by=user if user else None
            )
    return job


def claim_piece(workspace, claim_seconds=None) -> EssayPieceJob | None:
    """Claim the oldest piece to write again, or one whose claim ran out."""
    seconds = max(5 * 60, min(int(claim_seconds or CLAIM_SECONDS), MAX_CLAIM_SECONDS))
    now = timezone.now()
    with transaction.atomic():
        rows = (
            EssayPieceJob.objects.select_for_update(skip_locked=True, of=("self",))
            .filter(workspace=workspace)
            .filter(Q(status=PJ.QUEUED) | Q(status=PJ.CLAIMED, claim_expires_at__lt=now))
            .select_related("essay")
            .order_by("created_at", "id")[:25]
        )
        for job in rows:
            if job.essay.status == S.DISCARDED or piece_written_already(job.essay, job.piece):
                job.status, job.completed_at = PJ.FAILED, now
                job.reason = "The essay was discarded." if job.essay.status == S.DISCARDED else "The piece is written."
                job.save(update_fields=["status", "reason", "completed_at", "updated_at"])
                continue
            job.status = PJ.CLAIMED
            job.claim_token = uuid.uuid4()
            job.claim_expires_at = now + dt.timedelta(seconds=seconds)
            job.claim_count += 1
            job.save(update_fields=["status", "claim_token", "claim_expires_at", "claim_count", "updated_at"])
            return job
    return None


def piece_job_body(job: EssayPieceJob) -> dict:
    """What a claimed ``piece`` job carries: the piece, the essay with its cartoon, and the idea it came from."""
    essay = job.essay
    idea = essay.idea
    row = idea.review_idea if idea is not None and hasattr(idea, "review_idea") else None
    return {
        "job": {"id": str(job.id), "piece": job.piece, "claim_token": str(job.claim_token)},
        "essay": {
            **payload(essay),
            "context": essay.context or {},
            "cartoon_media_id": str(essay.cartoon_id) if essay.cartoon_id else None,
            "cartoon_alt": essay.cartoon_alt,
        },
        "idea": {
            "id": str(idea.id),
            "title": idea.title,
            "batch": row.batch if row else "",
            "number": row.number if row else 0,
        }
        if idea is not None
        else None,
        "topic_folder": (row.topic_folder or None) if row else None,
    }


def _claimed_piece(workspace, essay_id, job_id, claim_token) -> EssayPieceJob:
    job = (
        EssayPieceJob.objects.select_for_update()
        .filter(id=job_id, essay_id=essay_id, workspace=workspace)
        .select_related("essay")
        .first()
    )
    if job is None:
        raise ReviewError("That job isn't on the hub.", status=404)
    if job.status != PJ.CLAIMED or str(job.claim_token) != str(claim_token):
        raise ReviewError("This claim is no longer held.", status=409)
    return job


def piece_written(workspace, essay_id, job_id, claim_token, data: dict) -> Essay:
    """The Mac wrote the piece again: a ``tweet`` with its text and context, or the ``intro_post_id`` of the
    post it submitted to the Review board. It goes in for review; when the essay already has its address, the
    address goes in place of the placeholder. Nothing is scheduled."""
    data = data if isinstance(data, dict) else {}
    with transaction.atomic():
        job = _claimed_piece(workspace, essay_id, job_id, claim_token)
        essay = _locked(job.essay)
        if job.piece == "tweet":
            _check_tweet_row(data.get("tweet"))
            if essay.idea_id is None:
                raise ReviewError("The essay has no idea to file the tweet under.", status=409)
            tweet = _submit_tweet(workspace, essay.idea, data["tweet"])
            if essay.substack_url:
                tweet.text = fill_address(tweet.text, essay.substack_url)
                tweet.save(update_fields=["text", "updated_at"])
            essay.intro_tweet = tweet
        else:
            post = Post.objects.filter(id=data.get("intro_post_id") or None, workspace=workspace).first()
            if post is None:
                raise ReviewError("The post that introduces the essay isn't on the hub.", status=404)
            if PLACEHOLDER not in (post.caption or ""):
                raise ReviewError(f"The post that introduces the essay must hold {PLACEHOLDER} where the address goes.")
            essay.intro_post = post
        missing = dict(essay.missing_pieces or {})
        missing.pop(job.piece, None)
        essay.missing_pieces = missing or None
        essay.save(update_fields=["intro_tweet", "intro_post", "missing_pieces", "updated_at"])
        job.status, job.completed_at, job.reason = PJ.DONE, timezone.now(), ""
        job.save(update_fields=["status", "completed_at", "reason", "updated_at"])
    if job.piece == "post" and essay.substack_url:
        _fill_post(essay.intro_post, None, essay.substack_url)
    place = "Tweets page" if job.piece == "tweet" else "Review board"
    chat.agent_message(
        workspace,
        f'The {PIECE_WORDS[job.piece]} that introduces the essay "{essay.title}" is written. It\'s on the {place}, '
        "and nothing is scheduled until you schedule it.",
        changed=True,
    )
    return essay


def piece_failed(workspace, essay_id, job_id, claim_token, reason: str) -> Essay:
    """The Mac couldn't write the piece again. The essay's page shows the new reason and Try again."""
    reason = " ".join(str(reason or "").split())[:MAX_REASON_CHARS] or "The Mac gave no reason."
    with transaction.atomic():
        job = _claimed_piece(workspace, essay_id, job_id, claim_token)
        essay = _locked(job.essay)
        essay.missing_pieces = {**(essay.missing_pieces or {}), job.piece: reason}
        essay.save(update_fields=["missing_pieces", "updated_at"])
        job.status, job.completed_at, job.reason = PJ.FAILED, timezone.now(), reason
        job.save(update_fields=["status", "completed_at", "reason", "updated_at"])
    chat.agent_message(
        workspace,
        posting_days.sentence(
            f'The {PIECE_WORDS[job.piece]} that introduces the essay "{essay.title}" wasn\'t written again: {reason}'
        )
        + " Press Try again on the essay's page to try once more.",
        changed=True,
    )
    return essay


# ---------------------------------------------------------------------------
# The owner's actions
# ---------------------------------------------------------------------------


def _locked(essay: Essay) -> Essay:
    return Essay.objects.select_for_update().select_related("workspace").get(id=essay.id)


def schedule(essay: Essay, user, *, at: dt.datetime | None = None, now: dt.datetime | None = None) -> Essay:
    """Schedule the essay: at *at*, or at the next open Wednesday at 8:00 a.m. New York time.

    One essay a Wednesday: the default skips a Wednesday another essay holds. A picked time on a day another
    essay holds is refused. A scheduled essay moves to the new time. The introduction pieces' default times
    follow; times the owner picked for them stay.
    """
    now = now or timezone.now()
    if at is not None:
        if at.tzinfo is None:
            raise ReviewError("Give the time with its time zone.")
        if posting_days.minute_passed(at, now):
            raise ReviewError(posting_days.TIME_PASSED)
    with transaction.atomic():
        posting_days.lock_essay_days(essay.workspace_id)
        essay = _locked(essay)
        if essay.status not in (S.REVIEW, S.SCHEDULED):
            raise ReviewError(f"This essay is {essay.get_status_display().lower()}, so it can't be scheduled.", 409)
        if essay.change_request:
            raise ReviewError("GPT is changing this essay. Schedule it after the change arrives.", status=409)
        if at is None:
            when = posting_days.next_essay_slot(essay.workspace_id, now=now, exclude_essay_id=essay.id)
            if when is None:
                raise ReviewError("No Wednesday in the next year is open. Pick a day and time.", status=409)
        else:
            day = at.astimezone(posting_days.POSTING_ZONE).date()
            since = dt.datetime.combine(day, dt.time.min, tzinfo=posting_days.POSTING_ZONE)
            if day in posting_days.essay_days_taken(essay.workspace_id, since=since, exclude_essay_id=essay.id):
                raise ReviewError(
                    f"Another essay is set for {posting_days.day_label(day)}. One essay goes out a day.", status=409
                )
            when = at
        essay.status, essay.scheduled_at, essay.time_picked = S.SCHEDULED, when, at is not None
        essay.decided_by, essay.change_note = user, ""
        essay.save(update_fields=["status", "scheduled_at", "time_picked", "decided_by", "change_note", "updated_at"])
    _sync(essay, "time", user)
    return essay


def _sync(essay: Essay, change: str, user=None) -> None:
    """Make Substack match the hub (phase 8). Nothing happens while the Mac has no Substack publication set up."""
    from . import essay_publishing

    essay_publishing.sync_substack(essay, change, user)


def unschedule(essay: Essay) -> Essay:
    """Take a scheduled essay back to review. Its Wednesday opens for another essay."""
    with transaction.atomic():
        essay = _locked(essay)
        if essay.status != S.SCHEDULED:
            raise ReviewError("This essay isn't scheduled.", status=409)
        essay.status, essay.scheduled_at, essay.time_picked = S.REVIEW, None, False
        essay.save(update_fields=["status", "scheduled_at", "time_picked", "updated_at"])
    _sync(essay, "unschedule")
    return essay


def _editable(essay: Essay) -> None:
    if essay.status in (S.PUBLISHED, S.DISCARDED):
        raise ReviewError(f"This essay is {essay.get_status_display().lower()}, so it can't change.", status=409)
    if essay.change_request:
        raise ReviewError("GPT is changing this essay. Edit it after the change arrives.", status=409)


def present_text(essay: Essay) -> str:
    """The text an essay check ran on: the title, the subtitle, and the body."""
    return f"{essay.title}\n\n{essay.subtitle}\n\n{essay.body}"


def save_edit(essay: Essay, user, *, title: str, subtitle: str, body: str) -> tuple[Essay, EditCheck | None]:
    """Save the owner's direct edit. A scheduled essay stays scheduled. Returns the essay and its check.

    The hub runs the checks that need no model at once and stores them as an ``EditCheck`` that is already done.
    An edit that changes nothing saves nothing.
    """
    title = _one_line(title, "title")
    if not title:
        raise ReviewError("The essay needs a title.")
    subtitle = _one_line(subtitle, "subtitle")
    body = "\n".join(line.rstrip() for line in str(body or "").replace("\r\n", "\n").strip().split("\n"))
    if not body:
        raise ReviewError("The essay is empty. Write the essay before saving it.")
    if len(body) > MAX_BODY_CHARS:
        raise ReviewError(f"The essay is longer than {MAX_BODY_CHARS:,} characters.")
    with transaction.atomic():
        essay = _locked(essay)
        _editable(essay)
        if (essay.title, essay.subtitle, essay.body) == (title, subtitle, body):
            return essay, None
        essay.title, essay.subtitle, essay.body = title, subtitle, body
        essay.save(update_fields=["title", "subtitle", "body", "updated_at"])
        warnings = check_text(essay, title=title, subtitle=subtitle, body=body)
        now = timezone.now()
        EditCheck.objects.filter(essay=essay, status=EditCheck.Status.DONE).update(
            status=EditCheck.Status.SKIPPED, updated_at=now
        )
        check = EditCheck.objects.create(
            workspace_id=essay.workspace_id,
            target=EditCheck.Target.ESSAY,
            essay=essay,
            text=present_text(essay),
            status=EditCheck.Status.DONE,
            warnings=warnings,
            sources_available=True,
            completed_at=now,
            created_by=user,
        )
    _sync(essay, "text", user)
    return essay, check


def request_change(essay: Essay, body: str, user=None) -> Essay:
    """Send a change to GPT on the Mac. A scheduled essay goes back to review until the change arrives."""
    body = " ".join(str(body or "").split())
    if not body:
        raise ReviewError("Say what to change.")
    if len(body) > MAX_CHANGE_CHARS:
        raise ReviewError(f"Keep the change under {MAX_CHANGE_CHARS:,} characters.")
    with transaction.atomic():
        essay = _locked(essay)
        if essay.status in (S.PUBLISHED, S.DISCARDED):
            raise ReviewError(f"This essay is {essay.get_status_display().lower()}, so it can't change.", status=409)
        if essay.change_request:
            raise ReviewError("GPT is already changing this essay. Ask for the next change after it arrives.", 409)
        essay.change_request, essay.change_note = body, ""
        essay.claim_token = essay.claim_expires_at = None
        was_scheduled = essay.status == S.SCHEDULED
        if was_scheduled:
            essay.status, essay.scheduled_at, essay.time_picked = S.REVIEW, None, False
        essay.save(
            update_fields=[
                "change_request",
                "change_note",
                "claim_token",
                "claim_expires_at",
                "status",
                "scheduled_at",
                "time_picked",
                "updated_at",
            ]
        )
    if was_scheduled:
        _sync(essay, "unschedule", user)
    return essay


def _https(value: str, what: str, *, required: bool) -> str:
    value = (value or "").strip()
    if not value:
        if required:
            raise ReviewError(f"Paste the essay's {what} address.")
        return ""
    if len(value) > MAX_URL_CHARS:
        raise ReviewError(f"The {what} address is longer than {MAX_URL_CHARS} characters.")
    parts = urlparse(value)
    if parts.scheme != "https" or not parts.netloc or re.search(r"\s", value):
        raise ReviewError(f"The {what} address must start with https:// and hold no spaces.")
    return value


def published(
    essay: Essay, user, *, substack_url: str, medium_url: str = "", now: dt.datetime | None = None
) -> tuple[Essay, list[str]]:
    """Mark the essay published at *substack_url*, fill its address into the pieces that introduce it, and
    schedule the pieces the owner scheduled.

    Publishing approves neither piece. The address goes in place of the placeholder in the post and the tweet. A
    piece the owner scheduled goes in through the normal path: at the time he picked, or at its default (the tweet
    30 minutes after the essay's time, immediately when that time has passed; the post in the next
    open business-day slot after it). A picked time that has passed leaves the piece in review. A piece he didn't
    schedule stays in review with the address and posts nothing. Phase 8's Chrome step calls the same function
    through ``POST /api/v1/review/essays/{id}/published``. Saving the address again only updates the addresses.
    Returns the essay and one sentence for each piece.
    """
    from . import services, tweets

    substack_url = _https(substack_url, "Substack", required=True)
    medium_url = _https(medium_url, "Medium", required=False)
    now = now or timezone.now()
    outcomes: list[str] = []
    with transaction.atomic():
        essay = _locked(essay)
        if essay.status == S.DISCARDED:
            raise ReviewError("This essay is discarded.", status=409)
        if essay.change_request:
            raise ReviewError("GPT is changing this essay. Save the address after the change arrives.", status=409)
        first = essay.status != S.PUBLISHED
        essay.substack_url, essay.medium_url = substack_url, medium_url
        if first:
            essay.status, essay.published_at, essay.decided_by = S.PUBLISHED, now, user
        essay.save(update_fields=["substack_url", "medium_url", "status", "published_at", "decided_by", "updated_at"])
    if not first:
        return essay, ["The addresses are saved."]
    from . import essay_publishing

    # The Substack jobs stop, and Medium imports the essay the next morning (phase 8).
    essay_publishing.after_published(essay)
    tweet = Tweet.objects.filter(id=essay.intro_tweet_id).first() if essay.intro_tweet_id else None
    if tweet is not None and tweet.status in tweets.EDITABLE:
        with transaction.atomic():
            locked = Tweet.objects.select_for_update().get(id=tweet.id)
            locked.text = fill_address(locked.text, substack_url)
            locked.save(update_fields=["text", "updated_at"])
        if tweet.status in (tweets.S.REVIEW, tweets.S.FAILED):
            outcomes.append(_release_tweet(essay, locked, user, now))
    post = Post.objects.filter(id=essay.intro_post_id).first() if essay.intro_post_id else None
    if post is not None:
        _fill_post(post, user, substack_url)
        if any(pp.status in services.SCHEDULABLE_STATES for pp in post.platform_posts.all()):
            outcomes.append(_release_post(essay, post, user, now))
    chat.agent_message(
        essay.workspace,
        f'The essay "{essay.title}" is published at {substack_url}. ' + " ".join(outcomes),
        changed=True,
    )
    return essay, outcomes


def _release_tweet(essay: Essay, tweet: Tweet, user, now: dt.datetime) -> str:
    """Schedule the introduction tweet if the owner scheduled it. One sentence on what happened."""
    from . import tweets

    who = "The tweet that introduces it"
    if not intro_scheduled(essay, "tweet"):
        return f"{who} is in review with the address. It posts nothing until you schedule it."
    when, picked = intro_tweet_time(essay, now)
    if when is not None and posting_days.minute_passed(when, now):
        if picked:
            return (
                f"{who} stays in review with the address: the time you picked, "
                f"{posting_days.when_label(when)}, has passed. Schedule it again on the Tweets page."
            )
        when = None
    try:
        tweets.schedule(tweet, essay.intro_tweet_scheduled_by or user, at=when)
    except ReviewError as exc:
        return f"{who} wasn't scheduled: {exc}"
    label = "immediately" if when is None else f"for {posting_days.when_label(when)}"
    return posting_days.sentence(f"{who} is scheduled {label}")


def _release_post(essay: Essay, post, user, now: dt.datetime) -> str:
    """Schedule the introduction post if the owner scheduled it. One or more sentences on what happened."""
    from . import services

    who = "The LinkedIn post that introduces it"
    if not intro_scheduled(essay, "post"):
        return f"{who} is in review with the address. It posts nothing until you schedule it."
    when, picked = intro_post_time(essay, now)
    if picked and posting_days.minute_passed(when, now):
        return (
            f"{who} stays in review with the address: the time you picked, "
            f"{posting_days.when_label(when)}, has passed. Schedule it again on its page."
        )
    try:
        lines = services.schedule_post(post, essay.intro_post_scheduled_by or user, at=when, now=now)
    except ReviewError as exc:
        return f"{who} wasn't scheduled: {exc}"
    return f"{who}: " + " ".join(lines)


def fill_post_address(post, user) -> None:
    """Fill the essay's address into a post that introduces a published essay, if its text still holds the
    placeholder. Schedule calls this so no post goes out with the placeholder."""
    url = address_of_post(post)
    if url:
        _fill_post(post, user, url)


def _fill_post(post, user, url: str) -> None:
    """Put the essay's address in the post's text, as a direct edit would, and save a version."""
    with transaction.atomic():
        post = Post.objects.select_for_update().get(id=post.id)
        changed = False
        new_caption = fill_address(post.caption or "", url)
        if new_caption != (post.caption or ""):
            post.caption = new_caption
            post.save(update_fields=["caption", "updated_at"])
            changed = True
        for pp in post.platform_posts.all():
            if pp.platform_specific_caption and PLACEHOLDER in pp.platform_specific_caption:
                pp.platform_specific_caption = fill_address(pp.platform_specific_caption, url)
                pp.save(update_fields=["platform_specific_caption", "updated_at"])
                changed = True
        if changed:
            save_post_version(post, user, extra={"source": "essay_address", "note": "The essay's address went in."})


# ---------------------------------------------------------------------------
# The change job: claimed by the Mac with the kind "essay"
# ---------------------------------------------------------------------------


def claim_change(workspace, claim_seconds=None) -> Essay | None:
    """Claim the oldest essay with a change waiting, or one whose claim ran out."""
    seconds = max(5 * 60, min(int(claim_seconds or CLAIM_SECONDS), MAX_CLAIM_SECONDS))
    now = timezone.now()
    with transaction.atomic():
        essay = (
            Essay.objects.select_for_update(skip_locked=True)
            .filter(workspace=workspace)
            .exclude(change_request="")
            .filter(Q(claim_token__isnull=True) | Q(claim_expires_at__lt=now))
            .order_by("updated_at", "id")
            .first()
        )
        if essay is None:
            return None
        essay.claim_token = uuid.uuid4()
        essay.claim_expires_at = now + dt.timedelta(seconds=seconds)
        essay.claim_count += 1
        essay.save(update_fields=["claim_token", "claim_expires_at", "claim_count", "updated_at"])
    return essay


def _claimed(workspace, essay_id, claim_token) -> Essay:
    essay = Essay.objects.select_for_update().filter(id=essay_id, workspace=workspace).first()
    if essay is None:
        raise ReviewError("That essay isn't on the hub.", status=404)
    if essay.claim_token is None or str(essay.claim_token) != str(claim_token):
        raise ReviewError("This claim is no longer held.", status=409)
    return essay


def changed(workspace, essay_id, claim_token, *, title: str, subtitle: str, body: str, reply: str) -> Essay:
    """Store the essay GPT changed, with its reply that says what changed. It waits for review."""
    reply = " ".join(str(reply or "").split())
    if not reply:
        raise ReviewError("Send a reply that says what changed.")
    title = _one_line(title, "title")
    subtitle = _one_line(subtitle, "subtitle")
    body = _text(body, "body", MAX_BODY_CHARS)
    with transaction.atomic():
        essay = _claimed(workspace, essay_id, claim_token)
        essay.title, essay.subtitle, essay.body = title or essay.title, subtitle, body
        essay.written_title, essay.written_subtitle, essay.written_body = essay.title, subtitle, body
        essay.change_request, essay.change_reply, essay.change_note = "", reply, ""
        essay.claim_token = essay.claim_expires_at = None
        essay.save()
    chat.agent_message(workspace, f'The essay "{essay.title}" is changed: {reply}', changed=True)
    _sync(essay, "text")
    return essay


def change_failed(workspace, essay_id, claim_token, reason: str) -> Essay:
    """Record why GPT's change wasn't made. The essay keeps its text and waits for review."""
    reason = " ".join(str(reason or "").split())
    if not reason:
        raise ReviewError("Say in plain words why the change wasn't made.")
    with transaction.atomic():
        essay = _claimed(workspace, essay_id, claim_token)
        essay.change_request, essay.change_note = "", reason
        essay.claim_token = essay.claim_expires_at = None
        essay.save(update_fields=["change_request", "change_note", "claim_token", "claim_expires_at", "updated_at"])
    chat.agent_message(workspace, f'The change to the essay "{essay.title}" wasn\'t made: {reason}')
    return essay


# ---------------------------------------------------------------------------
# The checks the hub runs after a direct edit
# ---------------------------------------------------------------------------


_NUMBER = re.compile(r"\d[\d,.]*\d|\d")


def numbers(text: str) -> set[str]:
    """Numbers as they appear in text: "$44 billion" and "44" match, "2,900" and "2900" match.

    The same rule as ``numbers`` in content-engine/producers/weekly-posts.cjs.
    """
    out = set()
    for n in _NUMBER.findall(str(text or "")):
        n = n.replace(",", "")
        out.add(re.sub(r"\.0+$", "", n))
    return out


def _sources(essay: Essay) -> list[dict]:
    """The sources the Mac sent: each with its ``url`` and, when it has one, its ``name``."""
    raw = (essay.context or {}).get("sources") or []
    return [s for s in raw if isinstance(s, dict) and str(s.get("url") or "").startswith(("http://", "https://"))]


def check_text(essay: Essay, *, title: str, subtitle: str, body: str) -> list[str]:
    """The warnings for an essay as the owner edited it. An empty list means the checks pass.

    The checks need no model: the length in words, the title and the subtitle, the number of section headings,
    every number traced to the essay GPT wrote or to the argument, and a link to every source the essay GPT
    wrote linked to.
    """
    warnings = []
    words = len(markdown.plain_words(body))
    low, high = ESSAY_WORDS
    if words < low or words > high:
        warnings.append(f"The essay is {words:,} words. Essays run {low:,} to {high:,} words.")
    title_words = len(title.split())
    if title_words > TITLE_MAX_WORDS:
        warnings.append(f"The title is {title_words} words. Keep it to {TITLE_MAX_WORDS} or fewer.")
    sub_words = len(subtitle.split())
    if not (SUBTITLE_WORDS[0] <= sub_words <= SUBTITLE_WORDS[1]):
        warnings.append(f"The subtitle is {sub_words} words. Subtitles run {SUBTITLE_WORDS[0]} to {SUBTITLE_WORDS[1]}.")
    headings = len(re.findall(r"(?m)^#{1,6}\s+\S", body))
    if headings > MAX_HEADINGS:
        warnings.append(f"The essay has {headings} section headings. Use {MAX_HEADINGS} or fewer.")
    context = essay.context or {}
    known = (
        numbers(f"{essay.written_title}\n{essay.written_subtitle}\n{essay.written_body}")
        | numbers(str(context.get("argument") or ""))
        | numbers(str(context.get("approved_argument") or ""))
    )
    new = sorted(numbers(f"{title}\n{subtitle}\n{body}") - known, key=lambda n: (len(n), n))
    if new:
        warnings.append(
            "These numbers aren't in the essay GPT wrote or in its sources: "
            f"{', '.join(new)}. Check each against a source before it goes out."
        )
    present = set(markdown.links(body))
    written_links = set(markdown.links(essay.written_body))
    for source in _sources(essay):
        url = source["url"]
        if url in written_links and url not in present:
            name = str(source.get("name") or source.get("title") or url)
            warnings.append(f"The link to {name} is gone. Each source is named in the text with a link to its page.")
    return warnings


# ---------------------------------------------------------------------------
# What the pages, the chat, and the Mac read
# ---------------------------------------------------------------------------


def check_state(essay: Essay):
    """The label after a direct edit, or ``None`` when GPT wrote the present text."""
    from . import edits

    check = EditCheck.objects.filter(essay=essay, status=EditCheck.Status.DONE).order_by("-created_at", "-id").first()
    if check is None or check.text != present_text(essay):
        return None
    if check.warnings:
        return edits.CheckState("warnings", "The checks found these. You can still schedule.", list(check.warnings))
    return edits.CheckState("pass", edits.PASS_LABEL)


def url_for(essay: Essay) -> str:
    return reverse("review:essay", kwargs={"workspace_id": essay.workspace_id, "essay_id": essay.id})


def writing_label(out: IdeaOutput, now: dt.datetime | None = None) -> str:
    """What a queued or claimed essay output says, with its argument's stage: "Essay: argument ready for you"."""
    from . import essay_arguments

    if out.status == IdeaOutput.Status.WRITING:
        return "Essay: argument approved, essay being written. The chat says when it's ready to review."
    arg = EssayArgument.objects.filter(output=out).first()
    if arg is None:
        return "Essay: your Mac drafts the argument within a minute when it's on."
    text = essay_arguments.card_line(arg, now)["text"]
    return f"Essay: {text[:1].lower()}{text[1:]}"


def payload(essay: Essay, now: dt.datetime | None = None) -> dict:
    """The essay as the Mac and the chat read it, with its Substack and Medium state (phase 8)."""
    from . import essay_publishing

    now = now or timezone.now()
    tweet_at, tweet_picked = intro_tweet_time(essay, now)
    post_at, post_picked = intro_post_time(essay, now)
    return {
        "id": str(essay.id),
        "source_id": essay.source_id,
        "idea_id": str(essay.idea_id) if essay.idea_id else None,
        "title": essay.title,
        "subtitle": essay.subtitle,
        "body": essay.body,
        "status": essay.status,
        "state": state(essay, now),
        "state_label": STATE_LABELS[state(essay, now)],
        "scheduled_at": essay.scheduled_at.isoformat() if essay.scheduled_at else None,
        "time_picked": essay.time_picked,
        "published_at": essay.published_at.isoformat() if essay.published_at else None,
        "substack_url": essay.substack_url or None,
        "medium_url": essay.medium_url or None,
        "change_request": essay.change_request or None,
        "change_note": essay.change_note or None,
        "intro_post_id": str(essay.intro_post_id) if essay.intro_post_id else None,
        "intro_tweet_id": str(essay.intro_tweet_id) if essay.intro_tweet_id else None,
        "intro_post_at": post_at.isoformat() if post_at else None,
        "intro_post_time_picked": post_picked,
        "intro_post_scheduled": essay.intro_post_scheduled_at is not None,
        "intro_tweet_at": tweet_at.isoformat() if tweet_at else None,
        "intro_tweet_time_picked": tweet_picked,
        "intro_tweet_scheduled": essay.intro_tweet_scheduled_at is not None,
        # The pieces the Mac couldn't write, with their reasons, and those it is writing again.
        "missing_pieces": dict(essay.missing_pieces or {}),
        "pieces_writing": [p for p in PIECES if open_piece_job(essay, p)],
        # EXE-328: a piece the owner never asked for is neither written nor missing. ``pieces`` says where each stands.
        "pieces": {p: piece_state(essay, p) for p in PIECES},
        "url": url_for(essay),
        "created_at": essay.created_at.isoformat(),
        **essay_publishing.chat_payload(essay, now),
    }


def change_job_body(essay: Essay) -> dict:
    """What a claimed ``essay`` job carries: the essay with its claim, its context, and the change asked for."""
    row = essay.idea.review_idea if essay.idea_id and hasattr(essay.idea, "review_idea") else None
    return {
        "essay": {
            **payload(essay),
            "claim_token": str(essay.claim_token) if essay.claim_token else None,
            "context": essay.context or {},
        },
        "change": essay.change_request,
        "topic_folder": (row.topic_folder or None) if row else None,
    }


def listing(workspace, now: dt.datetime | None = None) -> list[Essay]:
    """Every essay that isn't discarded, newest first."""
    return list(Essay.objects.filter(workspace=workspace).exclude(status=S.DISCARDED).order_by("-created_at"))


def chat_listing(workspace, now: dt.datetime | None = None) -> list[dict]:
    """The essays as the hub chat reads them, with the essays still being written, so "what essays are waiting"
    and "schedule the Anthropic essay" name one."""
    now = now or timezone.now()
    from . import essay_arguments

    rows = [payload(e, now) for e in listing(workspace, now)]
    for out in IdeaOutput.objects.filter(
        workspace=workspace, format="essay", status__in=(IdeaOutput.Status.QUEUED, IdeaOutput.Status.WRITING)
    ).select_related("idea"):
        arg = EssayArgument.objects.filter(output=out).first()
        rows.append(
            {
                "id": None,
                "output_id": str(out.id),
                "idea_id": str(out.idea_id),
                "title": out.idea.title,
                "state": "writing",
                "state_label": writing_label(out, now),
                "not_before": out.not_before.isoformat() if out.not_before else None,
                # The argument the essay is written from (8 December 2026): "approve the argument for 3" names it.
                "argument_id": str(arg.id) if arg else None,
                "argument_state": essay_arguments.state(arg) if arg else None,
                "argument_url": essay_arguments.url_for(arg) if arg else None,
            }
        )
    return rows


def waiting_count(workspace) -> int:
    """Essays waiting for the owner: an argument ready for him, an essay ready for review, or ready to publish."""
    from . import essay_arguments, essay_publishing

    now = timezone.now()
    review = Essay.objects.filter(workspace=workspace, status=S.REVIEW, change_request="").count()
    # An essay whose time has come is ready to publish by hand unless Substack holds it at that time (phase 8).
    due = Essay.objects.filter(workspace=workspace, status=S.SCHEDULED, scheduled_at__lte=now)
    arguments = essay_arguments.waiting_count(workspace)
    return arguments + review + sum(1 for essay in due if not essay_publishing.on_substack(essay, now))
