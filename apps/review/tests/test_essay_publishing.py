# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""Essays on Substack and Medium from the owner's Chrome (EXE-282 phase 8).

Schedule queues a Substack job only when the Mac reported a Substack publication; the Mac claims it through the one
claim call as the kind ``publish`` and reports the draft and the time it read back. Change time, Unschedule, and a
text edit queue one update. At the essay's time plus five minutes a check opens the public page; three failed checks
raise an alert and keep the introduction pieces held. Medium imports the essay at 8:00 a.m. the next day. Runs
against the real PostgreSQL test database through the real API, with a real key, and the real pages.
"""

from __future__ import annotations

import base64
import datetime as dt
import html as html_lib

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.review import essay_publishing, essays, posting_days, tweets
from apps.review.models import Essay, EssayPublishJob, EssayPublishSetup, Tweet, WorkspaceChatMessage

from .test_essays import PH, PNG, _essay_idea, _essay_url, _page, _pick, _write_essay
from .test_idea_formats import _chat_request, _claim
from .test_review import (  # noqa: F401 - pytest fixtures are found by name
    _post_json,
    api,
    bluesky,
    linkedin,
    owner,
    owner_client,
    workspace,
)

SUBSTACK = "https://eliot.substack.com"
SETUP = {"substack_url": SUBSTACK, "medium_account": "@eliot", "config_file": "/Users/owner/.config/x.json"}
DRAFT = f"{SUBSTACK}/publish/post/181"
PUBLIC = f"{SUBSTACK}/p/amazon-wins"
J = EssayPublishJob.Status
K = EssayPublishJob.Kind


def _setup(api, data=SETUP):
    """Do what a phase 8 Mac does in its claim call: report its settings and ask for publish jobs."""
    return _claim(api, kinds=["publish"], essay_publish=data)


def _job(api, data=SETUP):
    job = _setup(api, data)
    assert job and job["kind"] == "publish", job
    return job["publish"]


def _done(api, job, **result):
    return _post_json(
        api, f"/api/v1/review/essay-jobs/{job['id']}/done", {"claim_token": job["claim_token"], "result": result}
    )


def _fail(api, job, reason, step="", **result):
    body = {"claim_token": job["claim_token"], "reason": reason, "step": step, "result": result}
    return _post_json(api, f"/api/v1/review/essay-jobs/{job['id']}/fail", body)


def _essay(api, owner_client, workspace, linkedin, n=1):
    idea_id = _essay_idea(api, owner_client, workspace, n)
    essay, post, _ = _write_essay(api, linkedin, workspace, idea_id)
    return essay, post


def _scheduled_on_substack(api, owner, owner_client, workspace, linkedin, **result):
    """An essay scheduled at its default Wednesday, with the Mac's schedule job done."""
    essay, post = _essay(api, owner_client, workspace, linkedin)
    _setup(api)
    essay = essays.schedule(essay, owner)
    job = _job(api)
    assert job["kind"] == "substack-schedule"
    r = _done(api, job, draft_url=DRAFT, scheduled_at=essay.scheduled_at.isoformat(), **result)
    assert r.status_code == 200, r.content
    return Essay.objects.get(id=essay.id), post, job


def _now_due(essay, kind):
    EssayPublishJob.objects.filter(essay=essay, kind=kind, status=J.QUEUED).update(
        not_before=timezone.now() - dt.timedelta(minutes=1)
    )


def _calendar(owner_client, workspace):
    url = reverse("calendar:calendar", kwargs={"workspace_id": workspace.id})
    return html_lib.unescape(owner_client.get(url, {"mode": "calendar"}).content.decode())


def _alerts(html: str) -> str:
    """The alert section of a page, without the chat panel that repeats each alert as a message."""
    return html.split("data-essay-alerts", 1)[1].split("</section>", 1)[0] if "data-essay-alerts" in html else ""


@pytest.mark.django_db
class TestNotSetUp:
    def test_without_the_macs_settings_schedule_queues_nothing_and_the_page_names_the_file(
        self, api, owner, owner_client, workspace, linkedin
    ):
        essay, _ = _essay(api, owner_client, workspace, linkedin)
        essays.schedule(essay, owner)
        assert not EssayPublishJob.objects.exists()
        page = _page(owner_client, _essay_url(workspace, essay))
        assert "Substack isn't set up on the Mac yet." in page
        assert essay_publishing.DEFAULT_CONFIG_FILE in page
        # A Mac that reports an empty address names its own file, and still gets no job.
        assert _setup(api, {"substack_url": "", "config_file": "/Users/owner/.config/essays.json"}) is None
        essays.unschedule(Essay.objects.get(id=essay.id))
        essays.schedule(Essay.objects.get(id=essay.id), owner)
        assert not EssayPublishJob.objects.exists()
        assert "/Users/owner/.config/essays.json" in _page(owner_client, _essay_url(workspace, essay))
        # At its time the phase 7 manual handoff shows, as before.
        Essay.objects.filter(id=essay.id).update(scheduled_at=timezone.now() - dt.timedelta(minutes=5))
        assert essays.state(Essay.objects.get(id=essay.id)) == "ready"
        assert "Ready to publish:" in _calendar(owner_client, workspace)

    def test_an_essay_scheduled_before_the_mac_named_a_publication_goes_to_substack_when_it_does(
        self, api, owner, owner_client, workspace, linkedin
    ):
        essay, _ = _essay(api, owner_client, workspace, linkedin)
        essay = essays.schedule(essay, owner)
        assert not EssayPublishJob.objects.exists()
        # The Mac updates and names its publication: its next claim takes the essay's schedule job.
        job = _job(api)
        assert (job["kind"], job["essay"]["id"]) == ("substack-schedule", str(essay.id))
        assert dt.datetime.fromisoformat(job["target_at"]) == essay.scheduled_at
        # Only once: the next report of the same publication queues nothing more.
        _done(api, job, draft_url=DRAFT, scheduled_at=essay.scheduled_at.isoformat())
        EssayPublishSetup.objects.update(reported_at=timezone.now() - dt.timedelta(minutes=11))
        _setup(api)
        assert EssayPublishJob.objects.filter(kind=K.SUBSTACK_SCHEDULE).count() == 1

    def test_the_catch_up_skips_an_essay_whose_time_is_less_than_30_minutes_away(
        self, api, owner, owner_client, workspace, linkedin
    ):
        essay, _ = _essay(api, owner_client, workspace, linkedin)
        essays.schedule(essay, owner)
        Essay.objects.filter(id=essay.id).update(scheduled_at=timezone.now() + dt.timedelta(minutes=20))
        assert _setup(api) is None
        assert not EssayPublishJob.objects.exists()

    def test_a_present_mac_without_essay_publish_never_gets_a_publish_job(
        self, api, owner, owner_client, workspace, linkedin
    ):
        essay, _ = _essay(api, owner_client, workspace, linkedin)
        _setup(api)
        essays.schedule(essay, owner)
        assert EssayPublishJob.objects.filter(kind=K.SUBSTACK_SCHEDULE, status=J.QUEUED).count() == 1
        # The phase 7 Mac's claim: no essay_publish and no "publish" kind.
        assert _claim(api, kinds=["chat", "tweet", "revision", "check", "write", "essay"], essays=True) is None
        # "publish" without the settings gets nothing either.
        assert _claim(api, kinds=["publish"]) is None
        assert EssayPublishJob.objects.get().status == J.QUEUED


@pytest.mark.django_db
class TestSchedule:
    def test_schedule_queues_the_substack_job_and_its_result_shows_on_the_page(
        self, api, owner, owner_client, workspace, linkedin
    ):
        essay, _ = _essay(api, owner_client, workspace, linkedin)
        _setup(api)
        r = owner_client.post(_essay_url(workspace, essay, "schedule"), {"when": "default"})
        assert r.status_code == 302
        essay.refresh_from_db()
        assert essay.status == "scheduled"
        page = _page(owner_client, _essay_url(workspace, essay))
        assert "Scheduling on Substack" in page
        job = _job(api)
        assert job["kind"] == "substack-schedule" and job["target_at"] == essay.scheduled_at.isoformat()
        assert job["essay"]["body"] == essay.body and job["essay"]["cartoon"] is True
        assert job["substack"] == {"publication": SUBSTACK, "draft_url": None, "scheduled_at": None}
        # The cartoon comes through the API for the browser step.
        pic = api.get(job["essay"]["cartoon_url"], HTTP_AUTHORIZATION=api.defaults["HTTP_AUTHORIZATION"])
        assert pic.status_code == 200 and pic.json()["base64"]
        # One job at a time for the essay: nothing else is handed out meanwhile.
        assert _setup(api) is None
        r = _done(api, job, draft_url=DRAFT, scheduled_at=essay.scheduled_at.isoformat())
        assert r.status_code == 200, r.content
        essay.refresh_from_db()
        assert (essay.substack_draft_url, essay.substack_scheduled_at) == (DRAFT, essay.scheduled_at)
        label = f"Scheduled on Substack for {posting_days.when_label(essay.scheduled_at)}"
        page = _page(owner_client, _essay_url(workspace, essay))
        assert label in page and f'href="{DRAFT}"' in page and "Open the Substack draft" in page
        assert "Publish by hand instead" in page  # the fallback stays on the page
        verify = EssayPublishJob.objects.get(kind=K.SUBSTACK_VERIFY)
        assert (verify.status, verify.not_before) == (J.QUEUED, essay.scheduled_at + dt.timedelta(minutes=5))
        assert WorkspaceChatMessage.objects.filter(body__contains="is scheduled on Substack for").exists()

    def test_a_time_substack_read_back_that_isnt_the_essays_time_is_refused(
        self, api, owner, owner_client, workspace, linkedin
    ):
        essay, _ = _essay(api, owner_client, workspace, linkedin)
        _setup(api)
        essay = essays.schedule(essay, owner)
        job = _job(api)
        wrong = essay.scheduled_at + dt.timedelta(hours=1)
        r = _done(api, job, draft_url=DRAFT, scheduled_at=wrong.isoformat())
        assert r.status_code == 200 and r.json()["job"]["status"] == "failed"
        essay.refresh_from_db()
        assert essay.substack_scheduled_at == wrong and essay.substack_draft_url == DRAFT
        assert not EssayPublishJob.objects.filter(kind=K.SUBSTACK_VERIFY).exists()
        page = _page(owner_client, _essay_url(workspace, essay))
        assert "The essay isn't scheduled on Substack." in page
        assert f"Substack shows {posting_days.when_label(wrong)}, and the essay's time is" in page
        assert f"Substack holds the draft for {posting_days.when_label(wrong)}" in page
        assert "data-try-again" in page
        # Unschedule after the refusal makes Substack match: one update that takes the draft off its schedule.
        essays.unschedule(Essay.objects.get(id=essay.id))
        update = EssayPublishJob.objects.get(kind=K.SUBSTACK_UPDATE)
        assert (update.status, update.changes) == (J.QUEUED, ["unschedule"])

    def test_a_mismatch_the_mac_reports_as_a_failure_records_what_substack_holds(
        self, api, owner, owner_client, workspace, linkedin
    ):
        essay, _ = _essay(api, owner_client, workspace, linkedin)
        _setup(api)
        essay = essays.schedule(essay, owner)
        job = _job(api)
        wrong = essay.scheduled_at + dt.timedelta(hours=1)
        r = _fail(
            api,
            job,
            "Substack shows a later time",
            "reading back the scheduled time",
            draft_url=DRAFT,
            scheduled_at=wrong.isoformat(),
        )
        assert r.status_code == 200
        essay.refresh_from_db()
        assert (essay.substack_draft_url, essay.substack_scheduled_at) == (DRAFT, wrong)
        page = _page(owner_client, _essay_url(workspace, essay))
        assert f"Substack holds it for {posting_days.when_label(wrong)}, which isn't the essay's time." in page
        assert "Scheduled on Substack for" not in page
        # At the essay's time, Substack doesn't hold it then: the essay is ready to publish by hand.
        Essay.objects.filter(id=essay.id).update(scheduled_at=timezone.now() - dt.timedelta(minutes=5))
        essay.refresh_from_db()
        assert not essay_publishing.on_substack(essay)
        assert essays.state(essay) == "ready" and essays.waiting_count(workspace) == 1

    def test_the_cartoon_refusal_schedules_the_text_and_raises_one_alert(
        self, api, owner, owner_client, workspace, linkedin
    ):
        essay, _, _ = _scheduled_on_substack(api, owner, owner_client, workspace, linkedin, cartoon_missing=True)
        assert essay.substack_scheduled_at == essay.scheduled_at
        cal = _calendar(owner_client, workspace)
        assert "The cartoon isn't on the Substack draft. Add it by hand:" in cal
        assert f'href="{DRAFT}"' in cal and "Download the cartoon" in cal
        page = _page(owner_client, _essay_url(workspace, essay))
        assert "The cartoon isn't on the Substack draft. Add it by hand:" in page
        assert "data-try-again" not in page.split("data-essay-alerts")[1].split("</section>")[0]
        job = EssayPublishJob.objects.get(kind=K.SUBSTACK_SCHEDULE)
        r = owner_client.post(_essay_url(workspace, essay, "dismiss"), {"job": str(job.id)})
        assert r.status_code == 302
        assert "The cartoon isn't on the Substack draft" not in _alerts(_calendar(owner_client, workspace))

    def test_a_failed_schedule_shows_the_step_and_try_again_makes_the_draft_match(
        self, api, owner, owner_client, workspace, linkedin
    ):
        essay, _ = _essay(api, owner_client, workspace, linkedin)
        _setup(api)
        essays.schedule(essay, owner)
        job = _job(api)
        r = _fail(api, job, "Chrome isn't signed in to Substack.", step="opening the editor")
        assert r.status_code == 200, r.content
        cal = _alerts(_calendar(owner_client, workspace))
        assert "The essay isn't scheduled on Substack." in cal
        assert "Chrome isn't signed in to Substack." in cal and "It stopped at opening the editor." in cal
        assert "Substack has nothing of it yet." in cal and "Publish by hand" in cal
        assert WorkspaceChatMessage.objects.filter(body__contains="Chrome isn't signed in to Substack.").exists()
        # Try again from the Scheduled page queues a new schedule job, and the alert goes.
        r = owner_client.post(_essay_url(workspace, essay, "retry"), {"job": job["id"], "next": "calendar"})
        assert r.status_code == 302 and r["Location"].endswith(
            reverse("calendar:calendar", kwargs={"workspace_id": workspace.id})
        )
        assert EssayPublishJob.objects.filter(kind=K.SUBSTACK_SCHEDULE, status=J.QUEUED).count() == 1
        assert "The essay isn't scheduled on Substack." not in _alerts(_calendar(owner_client, workspace))
        # A run that made the draft before failing leaves its address, so the next run edits that draft.
        again = _job(api)
        _fail(api, again, "Substack's scheduler didn't open.", step="opening the scheduler", draft_url=DRAFT)
        assert Essay.objects.get(id=essay.id).substack_draft_url == DRAFT
        essay_publishing.retry(EssayPublishJob.objects.get(id=again["id"]))
        third = _job(api)
        assert third["kind"] == "substack-update" and third["changes"] == ["text", "time"]


@pytest.mark.django_db
class TestUpdates:
    def test_change_time_unschedule_and_a_text_edit_each_queue_an_update(
        self, api, owner, owner_client, workspace, linkedin
    ):
        essay, _, _ = _scheduled_on_substack(api, owner, owner_client, workspace, linkedin)
        later = essay.scheduled_at + dt.timedelta(days=1)
        owner_client.post(_essay_url(workspace, essay, "schedule"), {"when": "pick", **_pick(later)})
        assert "Updating Substack" in _page(owner_client, _essay_url(workspace, essay))
        # A direct edit adds to the same queued update.
        owner_client.post(
            _essay_url(workspace, essay, "save"),
            {"title": essay.title, "subtitle": essay.subtitle, "body": essay.body + "\n\nOne more line."},
        )
        update = EssayPublishJob.objects.get(kind=K.SUBSTACK_UPDATE)
        assert update.changes == ["text", "time"]
        job = _job(api)
        assert job["id"] == str(update.id) and job["target_at"] == later.isoformat()
        assert job["essay"]["body"].endswith("One more line.") and job["substack"]["draft_url"] == DRAFT
        assert _done(api, job, draft_url=DRAFT, scheduled_at=later.isoformat()).status_code == 200
        essay.refresh_from_db()
        assert essay.substack_scheduled_at == later
        assert EssayPublishJob.objects.get(kind=K.SUBSTACK_VERIFY, status=J.QUEUED).not_before == later + dt.timedelta(
            minutes=5
        )
        # Unschedule: the update takes it off Substack's schedule and the check is canceled.
        owner_client.post(_essay_url(workspace, essay, "unschedule"))
        assert not EssayPublishJob.objects.filter(kind=K.SUBSTACK_VERIFY, status=J.QUEUED).exists()
        job = _job(api)
        assert job["changes"] == ["unschedule"] and job["target_at"] is None
        # A read-back that still holds a time is refused.
        r = _done(api, job, draft_url=DRAFT, scheduled_at=later.isoformat())
        assert r.json()["job"]["status"] == "failed"
        page = _page(owner_client, _essay_url(workspace, essay))
        assert "Substack didn't take the change." in page
        assert f"Substack still has it scheduled for {posting_days.when_label(later)}" in page
        assert "The hub has it unscheduled." in page
        essay_publishing.retry(EssayPublishJob.objects.get(id=job["id"]))
        job = _job(api)
        assert _done(api, job, draft_url=DRAFT, unscheduled=True).status_code == 200
        essay.refresh_from_db()
        assert essay.substack_scheduled_at is None
        assert "On Substack as an unscheduled draft." in _page(owner_client, _essay_url(workspace, essay))

    def test_a_failed_update_says_which_side_holds_the_old_version(self, api, owner, owner_client, workspace, linkedin):
        essay, _, _ = _scheduled_on_substack(api, owner, owner_client, workspace, linkedin)
        old = essay.scheduled_at
        essays.schedule(essay, owner, at=old + dt.timedelta(days=1))
        essays.save_edit(
            Essay.objects.get(id=essay.id),
            owner,
            title=essay.title,
            subtitle=essay.subtitle,
            body=essay.body + " Edited.",
        )
        job = _job(api)
        _fail(api, job, "The Substack editor didn't open.", step="opening the draft")
        page = _page(owner_client, _essay_url(workspace, essay))
        new = posting_days.when_label(old + dt.timedelta(days=1))
        assert f"Substack still holds the earlier time, {posting_days.when_label(old)}, and the hub has {new}" in page
        assert "Substack still has the earlier text. The hub has your edit." in page
        assert f'href="{DRAFT}"' in page

    def test_a_retried_update_whose_text_substack_already_has_claims_no_earlier_text(
        self, api, owner, owner_client, workspace, linkedin
    ):
        essay, _, _ = _scheduled_on_substack(api, owner, owner_client, workspace, linkedin)
        essays.schedule(essay, owner, at=essay.scheduled_at + dt.timedelta(days=1))
        _fail(api, _job(api), "Chrome isn't open.", step="opening the draft")
        essay_publishing.retry(EssayPublishJob.objects.get(status=J.FAILED), owner)
        job = _job(api)
        assert job["changes"] == ["text", "time"]
        _fail(api, job, "Chrome isn't open.", step="opening the draft")
        alerts = _alerts(_page(owner_client, _essay_url(workspace, essay)))
        assert "Substack didn't take the change." in alerts
        assert "earlier text" not in alerts
        # The edit reaches the text step, and a later step fails: the Mac says the text is written.
        essays.save_edit(
            Essay.objects.get(id=essay.id),
            owner,
            title=essay.title,
            subtitle=essay.subtitle,
            body=essay.body + " More.",
        )
        job = _job(api)
        _fail(api, job, "Substack shows another time.", "reading back the scheduled time", draft_url=DRAFT)
        assert "earlier text" in _alerts(_page(owner_client, _essay_url(workspace, essay)))
        essay_publishing.retry(EssayPublishJob.objects.filter(status=J.FAILED).latest("created_at"), owner)
        job = _job(api)
        _fail(
            api,
            job,
            "Substack shows another time.",
            "reading back the scheduled time",
            draft_url=DRAFT,
            text_written=True,
        )
        assert "earlier text" not in _alerts(_page(owner_client, _essay_url(workspace, essay)))

    def test_a_change_the_hub_made_while_the_mac_ran_queues_one_more_update(
        self, api, owner, owner_client, workspace, linkedin
    ):
        essay, _ = _essay(api, owner_client, workspace, linkedin)
        _setup(api)
        essay = essays.schedule(essay, owner)
        job = _job(api)
        # The owner edits the text while the Mac is scheduling: the claimed job runs to its end.
        essays.save_edit(essay, owner, title=essay.title, subtitle=essay.subtitle, body=essay.body + " New line.")
        assert EssayPublishJob.objects.get(kind=K.SUBSTACK_UPDATE).changes == ["text"]
        _done(api, job, draft_url=DRAFT, scheduled_at=essay.scheduled_at.isoformat())
        assert _job(api)["kind"] == "substack-update"

    def test_a_chat_change_to_a_scheduled_essay_takes_it_off_substacks_schedule(
        self, api, owner, owner_client, workspace, linkedin
    ):
        essay, _, _ = _scheduled_on_substack(api, owner, owner_client, workspace, linkedin)
        essays.request_change(essay, "Shorter opening", owner)
        assert EssayPublishJob.objects.get(kind=K.SUBSTACK_UPDATE).changes == ["unschedule"]


@pytest.mark.django_db
class TestTheCheck:
    def test_three_checks_ten_minutes_apart_then_the_alert_and_the_pieces_stay_held(
        self, api, owner, owner_client, workspace, linkedin
    ):
        essay, post, _ = _scheduled_on_substack(api, owner, owner_client, workspace, linkedin)
        tweets.schedule(Essay.objects.get(id=essay.id).intro_tweet, owner)
        # Not before the essay's time plus five minutes.
        assert _setup(api) is None
        Essay.objects.filter(id=essay.id).update(
            scheduled_at=timezone.now() - dt.timedelta(minutes=6),
            substack_scheduled_at=timezone.now() - dt.timedelta(minutes=6),
        )
        essay.refresh_from_db()
        assert essays.state(essay) == "publishing"
        # While Substack holds it, the Scheduled page shows no paste-ready view, and the page says it's publishing.
        assert "Ready to publish:" not in _calendar(owner_client, workspace)
        assert "Your Mac checks the public page" in _page(owner_client, _essay_url(workspace, essay))
        for n in range(2):
            _now_due(essay, K.SUBSTACK_VERIFY)
            job = _job(api)
            assert job["kind"] == "substack-verify" and job["checks_left"] == 3 - n
            _fail(api, job, "The public page isn't live.", step="opening the public page")
            row = EssayPublishJob.objects.get(id=job["id"])
            assert row.status == J.QUEUED and row.attempt == n + 1
            assert row.not_before > timezone.now() + dt.timedelta(minutes=9)
            assert not essay_publishing.alerts(workspace)
        _now_due(essay, K.SUBSTACK_VERIFY)
        job = _job(api)
        _fail(api, job, "The public page isn't live.", step="opening the public page")
        cal = _calendar(owner_client, workspace)
        assert "Substack didn't publish the essay at its time." in cal and f'href="{DRAFT}"' in cal
        assert "the public page wasn't live after three checks" in _page(owner_client, _essay_url(workspace, essay))
        assert "The post and the tweet that introduce it stay held" in cal
        # The pieces stay held: the tweet keeps the placeholder and isn't scheduled; the post isn't either.
        tweet = Tweet.objects.get(id=essay.intro_tweet_id)
        assert tweet.status == "review" and PH in tweet.text
        assert post.platform_posts.get().status == "pending_review"
        essay.refresh_from_db()
        assert essay.status == "scheduled" and essay.substack_url == ""
        # With the check failed, the essay is "Ready to publish" again: the manual handoff is the fallback.
        assert essays.state(essay) == "ready" and "Ready to publish:" in _calendar(owner_client, workspace)

    def test_only_the_verified_address_releases_the_pieces_and_medium_follows_the_next_morning(
        self, api, owner, owner_client, workspace, linkedin
    ):
        essay, post, _ = _scheduled_on_substack(api, owner, owner_client, workspace, linkedin)
        tweets.schedule(Essay.objects.get(id=essay.id).intro_tweet, owner)
        # Scheduling on Substack released nothing.
        assert Tweet.objects.get(id=essay.intro_tweet_id).status == "review"
        Essay.objects.filter(id=essay.id).update(
            scheduled_at=timezone.now() - dt.timedelta(minutes=6),
            substack_scheduled_at=timezone.now() - dt.timedelta(minutes=6),
        )
        _now_due(essay, K.SUBSTACK_VERIFY)
        job = _job(api)
        # The check reports through /published first; done before it is refused.
        assert _done(api, job, public_url=PUBLIC).status_code == 409
        r = _post_json(api, f"/api/v1/review/essays/{essay.id}/published", {"substack_url": PUBLIC})
        assert r.status_code == 200, r.content
        assert _done(api, job, public_url=PUBLIC).status_code == 200
        essay.refresh_from_db()
        assert (essay.status, essay.substack_url) == ("published", PUBLIC)
        tweet = Tweet.objects.get(id=essay.intro_tweet_id)
        assert tweet.status in ("scheduled", "approved") and PUBLIC in tweet.text
        # Medium: at 8:00 a.m. New York time the next day.
        medium = EssayPublishJob.objects.get(kind=K.MEDIUM_IMPORT)
        assert medium.not_before == essay_publishing.medium_time(essay.published_at)
        local = medium.not_before.astimezone(posting_days.POSTING_ZONE)
        assert (local.hour, local.minute) == (8, 0)
        assert local.date() == essay.published_at.astimezone(posting_days.POSTING_ZONE).date() + dt.timedelta(days=1)
        assert _setup(api) is None
        page = _page(owner_client, _essay_url(workspace, essay))
        assert f"Medium imports it on {posting_days.when_label(medium.not_before)}" in page


@pytest.mark.django_db
class TestMedium:
    def _published(self, api, owner, owner_client, workspace, linkedin):
        essay, post = _essay(api, owner_client, workspace, linkedin)
        _setup(api)
        essays.schedule(essay, owner)
        EssayPublishJob.objects.all().delete()
        essay, _ = essays.published(Essay.objects.get(id=essay.id), owner, substack_url=PUBLIC)
        return essay

    def test_the_import_reports_the_story_and_the_page_shows_both_addresses(
        self, api, owner, owner_client, workspace, linkedin
    ):
        essay = self._published(api, owner, owner_client, workspace, linkedin)
        _now_due(essay, K.MEDIUM_IMPORT)
        job = _job(api)
        assert job["kind"] == "medium-import" and job["medium"] == {"account": "@eliot"}
        assert job["essay"]["substack_url"] == PUBLIC
        assert _done(api, job, story_url="https://example.com/x").status_code == 422
        story = "https://medium.com/@eliot/amazon-wins-1a2b"
        assert _done(api, job, story_url=story, canonical=PUBLIC).status_code == 200
        page = _page(owner_client, _essay_url(workspace, essay))
        assert f'href="{PUBLIC}"' in page and f'href="{story}"' in page and "Open the Medium story" in page
        assert not essay_publishing.alerts(workspace)

    def test_a_missing_picture_publishes_and_alerts_with_the_edit_link(
        self, api, owner, owner_client, workspace, linkedin
    ):
        essay = self._published(api, owner, owner_client, workspace, linkedin)
        _now_due(essay, K.MEDIUM_IMPORT)
        job = _job(api)
        edit = "https://medium.com/p/1a2b/edit"
        _done(api, job, story_url="https://medium.com/@eliot/a-1a2b", edit_url=edit, picture_missing=True)
        cal = _calendar(owner_client, workspace)
        assert "The cartoon is missing on Medium. Add it by hand:" in cal and f'href="{edit}"' in cal

    def test_a_failed_import_publishes_nothing_and_links_the_paste_ready_view(
        self, api, owner, owner_client, workspace, linkedin
    ):
        essay = self._published(api, owner, owner_client, workspace, linkedin)
        _now_due(essay, K.MEDIUM_IMPORT)
        job = _job(api)
        _fail(api, job, "The imported story has no body.", step="checking the imported story")
        essay.refresh_from_db()
        assert essay.medium_url == ""
        cal = _calendar(owner_client, workspace)
        assert "Medium couldn't import the essay." in cal and "The imported story has no body." in cal
        assert "Open the paste-ready view" in cal and "#publish-by-hand" in cal
        page = _page(owner_client, _essay_url(workspace, essay))
        assert 'id="publish-by-hand"' in page
        assert "Medium couldn't import it. The alert says why." in page
        owner_client.post(_essay_url(workspace, essay, "retry"), {"job": job["id"]})
        assert "Your Mac imports it into Medium within a minute" in _page(owner_client, _essay_url(workspace, essay))
        assert _job(api)["kind"] == "medium-import"

    def test_the_toggle_turns_medium_off_and_on(self, api, owner, owner_client, workspace, linkedin):
        essay, _ = _essay(api, owner_client, workspace, linkedin)
        _setup(api)
        page = _page(owner_client, _essay_url(workspace, essay))
        assert "data-medium-toggle" in page and 'aria-checked="true"' in page
        owner_client.post(_essay_url(workspace, essay, "medium"), {"on": "0"})
        essay.refresh_from_db()
        assert essay.medium_enabled is False
        assert 'aria-checked="false"' in _page(owner_client, _essay_url(workspace, essay))
        essays.schedule(essay, owner)
        EssayPublishJob.objects.all().delete()
        essays.published(Essay.objects.get(id=essay.id), owner, substack_url=PUBLIC)
        assert not EssayPublishJob.objects.filter(kind=K.MEDIUM_IMPORT).exists()
        # Turned on after it published: queued for the next morning, or now when that has passed.
        owner_client.post(_essay_url(workspace, essay, "medium"), {"on": "1"})
        job = EssayPublishJob.objects.get(kind=K.MEDIUM_IMPORT)
        assert job.status == J.QUEUED and job.not_before >= timezone.now() - dt.timedelta(seconds=5)
        # Off again cancels the queued import.
        owner_client.post(_essay_url(workspace, essay, "medium"), {"on": "0"})
        assert EssayPublishJob.objects.get(id=job.id).status == J.CANCELED


@pytest.mark.django_db
class TestTheChat:
    def test_the_chat_reads_the_state_tries_again_and_sets_medium(self, api, owner, owner_client, workspace, linkedin):
        essay, _ = _essay(api, owner_client, workspace, linkedin)
        _setup(api)
        essays.schedule(essay, owner)
        job = _job(api)
        _fail(api, job, "Chrome isn't signed in to Substack.", step="opening the editor")
        # "is the essay on Substack?": the chat calendar carries the state and the alert.
        listing = api.get("/api/v1/review/essays", HTTP_AUTHORIZATION=api.defaults["HTTP_AUTHORIZATION"]).json()
        row = next(e for e in listing["essays"] if e["id"] == str(essay.id))
        assert row["substack"]["setup"] is True
        assert any("Chrome isn't signed in to Substack." in a for a in row["publishing_alerts"])
        request_id = _chat_request(owner_client, api, workspace, "try Substack again")
        r = _post_json(api, f"/api/v1/review/chat/essays/{essay.id}/publishing-retry", {"request_id": request_id})
        assert r.status_code == 200, r.content
        assert "tries Substack again" in r.json()["outcome"]
        assert EssayPublishJob.objects.filter(kind=K.SUBSTACK_SCHEDULE, status=J.QUEUED).count() == 1
        again = _post_json(api, f"/api/v1/review/chat/essays/{essay.id}/publishing-retry", {"request_id": request_id})
        assert again.status_code == 409
        # "don't put this essay on Medium"
        r = _post_json(api, f"/api/v1/review/chat/essays/{essay.id}/medium", {"request_id": request_id, "on": False})
        assert r.status_code == 200 and r.json()["outcome"] == "This essay won't go on Medium."
        assert Essay.objects.get(id=essay.id).medium_enabled is False
        # "import the essay to Medium today" before Substack published it is refused in plain words.
        r = _post_json(
            api, f"/api/v1/review/chat/essays/{essay.id}/medium", {"request_id": request_id, "on": True, "today": True}
        )
        assert r.status_code == 422 and "isn't published on Substack yet" in r.content.decode()
        EssayPublishJob.objects.all().delete()
        essays.published(Essay.objects.get(id=essay.id), owner, substack_url=PUBLIC)
        r = _post_json(
            api, f"/api/v1/review/chat/essays/{essay.id}/medium", {"request_id": request_id, "on": True, "today": True}
        )
        assert r.status_code == 200 and "within a minute" in r.json()["outcome"]
        assert _job(api)["kind"] == "medium-import"


@pytest.mark.django_db
class TestSetupRecord:
    def test_the_setup_is_written_when_it_changes_or_every_ten_minutes(self, workspace):
        now = timezone.now()
        row = essay_publishing.record_setup(workspace, SETUP, now=now)
        assert (row.substack_url, row.medium_account) == (SUBSTACK, "@eliot")
        essay_publishing.record_setup(workspace, SETUP, now=now + dt.timedelta(minutes=1))
        assert EssayPublishSetup.objects.get().reported_at == now
        essay_publishing.record_setup(workspace, {**SETUP, "substack_url": "http://not-https"}, now=now)
        assert EssayPublishSetup.objects.get().substack_url == ""
        assert not essay_publishing.substack_ready(workspace.id)

    def test_the_essay_page_has_no_inline_handler_and_the_cartoon_route_needs_a_cartoon(
        self, api, owner, owner_client, workspace, linkedin
    ):
        essay, _, _ = _scheduled_on_substack(api, owner, owner_client, workspace, linkedin, cartoon_missing=True)
        raw = owner_client.get(_essay_url(workspace, essay)).content.decode()
        section = raw.split("data-publishing")[1].split("</section>")[0]
        assert " onclick=" not in section and " onchange=" not in section
        auth = api.defaults["HTTP_AUTHORIZATION"]
        r = api.get(f"/api/v1/review/essays/{essay.id}/cartoon", HTTP_AUTHORIZATION=auth)
        assert r.status_code == 200 and base64.b64decode(r.json()["base64"]) == PNG
        Essay.objects.filter(id=essay.id).update(cartoon=None)
        r = api.get(f"/api/v1/review/essays/{essay.id}/cartoon", HTTP_AUTHORIZATION=auth)
        assert r.status_code == 404
