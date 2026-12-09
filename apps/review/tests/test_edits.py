# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""Direct edits (EXE-282): the owner edits a LinkedIn post or a tweet in place, and the Mac checks the edit.

Runs against the real PostgreSQL test database, through the real pages and the
real API with a real key. The concurrency test uses real threads with their own
connections, so ``SELECT … FOR UPDATE SKIP LOCKED`` is exercised.
"""

from __future__ import annotations

import html as html_lib
import threading
from datetime import timedelta

import pytest
from django.db import connections
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import PlatformPost, Post
from apps.review import chat, edits, jobs, services, tweets
from apps.review.models import EditCheck, RevisionRequest, Tweet
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

from .test_review import (  # noqa: F401 - pytest fixtures are found by name
    _issue,
    _post_json,
    _SecureClient,
    _submit,
    _url,
    api,
    bluesky,
    linkedin,
    owner,
    owner_client,
    workspace,
)

EDITED = "Anthropic changed the terms. I think the banks read it wrong, and here is why."


def _edit(client, workspace, post, text=EDITED):
    return client.post(_url("edit", workspace, post), {"text": text}, HTTP_HX_REQUEST="true")


def _claim(api, **body):
    r = _post_json(api, "/api/v1/review/jobs/claim", body)
    assert r.status_code == 200, r.content
    return r.json()["job"]


def _result(api, job, warnings=(), sources_available=True):
    check = job["check"]
    return _post_json(
        api,
        f"/api/v1/review/checks/{check['id']}/result",
        {"claim_token": check["claim_token"], "warnings": list(warnings), "sources_available": sources_available},
    )


def _page(client, workspace, post) -> str:
    return html_lib.unescape(client.get(_url("item", workspace, post)).content.decode())


def _label(client, workspace, post) -> str:
    r = client.get(_url("item_check", workspace, post))
    assert r.status_code == 200
    return html_lib.unescape(r.content.decode())


# The editor's text box. The page's script names its data attribute too, so the tests look for its ID.
EDITOR = 'id="review-edit-text"'


def _tweet(workspace, text="Meta rents Google chips. Alphabet counted $16.8 billion of it.", n=1) -> Tweet:
    return Tweet.objects.create(
        workspace=workspace, source_id=f"tweets:t:{n}", batch="t", number=n, text=text, written_text=text
    )


# ---------------------------------------------------------------------------
# Editing a LinkedIn post in place
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestEditPost:
    def test_saving_stores_a_version_and_changes_what_every_version_publishes(
        self, api, owner, owner_client, workspace, linkedin, bluesky
    ):
        post = _submit(api, linkedin, bluesky)
        assert post.platform_posts.get(social_account=bluesky).effective_caption == "First draft (short)"
        before = post.versions.count()

        r = _edit(owner_client, workspace, post, EDITED + "\r\n\r\n  ")
        assert r.status_code == 200
        post.refresh_from_db()
        assert post.caption == EDITED
        for pp in post.platform_posts.all():
            assert pp.effective_caption == EDITED and pp.platform_specific_caption is None
            assert pp.status == "pending_review"
        version = post.versions.order_by("-version_number").first()
        assert post.versions.count() == before + 1
        assert version.snapshot["source"] == "owner_edit" and version.snapshot["caption"] == EDITED
        assert version.created_by == owner
        # One check job for that exact text and version, for the Mac.
        check = EditCheck.objects.get()
        assert (check.target, check.status, check.text, check.version_id) == ("linkedin", "queued", EDITED, version.id)
        # A direct edit doesn't go to the agent.
        assert not RevisionRequest.objects.exists()
        html = html_lib.unescape(r.content.decode())
        assert 'id="review-preview"' in html and f"{EDITED}</textarea>" in html
        assert "Checking your edit" in html and 'data-edit-check="pending"' in html

    def test_an_edit_that_changes_nothing_saves_nothing(self, api, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        before = post.versions.count()
        assert _edit(owner_client, workspace, post, "First draft").status_code == 200
        assert post.versions.count() == before
        assert not EditCheck.objects.exists()

    def test_an_empty_edit_is_refused(self, api, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        r = _edit(owner_client, workspace, post, "   \n ")
        assert r.status_code == 422 and b"The post is empty" in r.content
        post.refresh_from_db()
        assert post.caption == "First draft" and not EditCheck.objects.exists()

    def test_a_later_edit_skips_the_check_still_waiting_for_the_earlier_one(
        self, api, owner_client, workspace, linkedin
    ):
        post = _submit(api, linkedin)
        _edit(owner_client, workspace, post, "One wording of the post, as I see it.")
        _edit(owner_client, workspace, post, EDITED)
        first, second = EditCheck.objects.order_by("created_at")
        assert (first.status, second.status) == ("skipped", "queued")
        job = _claim(api)
        assert job["kind"] == "check" and job["check"]["text"] == EDITED
        assert _claim(api) is None

    def test_a_scheduled_post_stays_scheduled_with_the_edited_text(self, api, owner, owner_client, workspace, linkedin):
        # Eliot, 8 December 2026: his own edit keeps the schedule. A chat change still returns it to review.
        post = _submit(api, linkedin)
        services.approve_and_schedule(post, owner)
        pp = post.platform_posts.get()
        at = pp.scheduled_at
        assert pp.status == "scheduled"
        page = _page(owner_client, workspace, post)
        assert EDITOR in page and "data-edit-reopens" not in page

        r = _edit(owner_client, workspace, post)
        assert r.status_code == 200
        pp.refresh_from_db()
        post.refresh_from_db()
        assert (pp.status, pp.scheduled_at, pp.effective_caption) == ("scheduled", at, EDITED)
        assert post.scheduled_at == at and post.caption == EDITED
        assert "It stays scheduled for" in html_lib.unescape(r.content.decode())
        # The edit check still runs on the edited text.
        assert EditCheck.objects.get(post=post).text == EDITED

    def test_a_chat_change_returns_a_scheduled_post_to_review(self, api, owner, workspace, linkedin):
        from apps.review import chat

        post = _submit(api, linkedin)
        services.approve_and_schedule(post, owner)
        _revision, note = chat.revise_post(post, user=owner, body="Shorter.")
        pp = post.platform_posts.get()
        assert pp.status == "changes_requested" and pp.scheduled_at is None
        assert "back in review" in note

    def test_a_message_on_a_scheduled_posts_page_returns_it_to_review(
        self, api, owner, owner_client, workspace, linkedin
    ):
        from apps.review.models import RevisionRequest

        post = _submit(api, linkedin)
        services.approve_and_schedule(post, owner)
        assert 'placeholder="Say what to change"' in _page(owner_client, workspace, post)
        url = reverse("review:message", kwargs={"workspace_id": workspace.id, "post_id": post.id})
        r = owner_client.post(url, {"body": "Cut the second paragraph."}, follow=True)
        assert r.status_code == 200
        assert "It was scheduled, so it's back in review." in html_lib.unescape(r.content.decode())
        pp = post.platform_posts.get()
        assert pp.status == "changes_requested" and pp.scheduled_at is None
        assert RevisionRequest.objects.get(post=post).body == "Cut the second paragraph."

    def test_a_published_post_has_no_chat(self, api, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        PlatformPost.objects.filter(post=post).update(status="published", published_at=timezone.now())
        assert 'placeholder="Say what to change"' not in _page(owner_client, workspace, post)

    def test_a_published_post_is_not_editable(self, api, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        PlatformPost.objects.filter(post=post).update(status="published", published_at=timezone.now())
        assert EDITOR not in _page(owner_client, workspace, post)
        r = _edit(owner_client, workspace, post)
        assert r.status_code == 409 and b"published" in r.content
        post.refresh_from_db()
        assert post.caption == "First draft" and not EditCheck.objects.exists()

    def test_a_published_version_keeps_the_text_it_went_out_with(
        self, api, owner, owner_client, workspace, linkedin, bluesky
    ):
        post = _submit(api, linkedin, bluesky, caption="Same text")
        PlatformPost.objects.filter(post=post, social_account=linkedin).update(status="published")
        PlatformPost.objects.filter(post=post, social_account=bluesky).update(platform_specific_caption=None)
        assert _edit(owner_client, workspace, post).status_code == 200
        post.refresh_from_db()
        assert post.platform_posts.get(social_account=linkedin).effective_caption == "Same text"
        assert post.platform_posts.get(social_account=bluesky).effective_caption == EDITED

    def test_no_edit_while_the_agent_changes_the_post(self, api, owner, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        services.queue_revision(post, owner, "Make the first line shorter")
        assert EDITOR not in _page(owner_client, workspace, post)
        r = _edit(owner_client, workspace, post)
        assert r.status_code == 409 and b"The agent is changing this post" in r.content
        post.refresh_from_db()
        assert post.caption == "First draft"

    def test_a_chat_change_still_goes_to_the_agent(self, api, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        r = owner_client.post(
            _url("message", workspace, post), {"body": "Make the first line shorter"}, HTTP_HX_REQUEST="true"
        )
        assert r.status_code == 200
        assert RevisionRequest.objects.get().body == "Make the first line shorter"
        assert not EditCheck.objects.exists()

    def test_a_member_who_cannot_approve_cannot_edit(self, api, owner_client, workspace, linkedin):
        from django.test import Client

        from apps.members.models import WorkspaceMembership

        post = _submit(api, linkedin)
        viewer = User.objects.create_user(email="viewer@example.com", password="x", tos_accepted_at=timezone.now())
        WorkspaceMembership.objects.create(user=viewer, workspace=workspace, workspace_role="viewer")
        client = Client()
        client.force_login(viewer)
        assert _edit(client, workspace, post).status_code in (302, 403)
        post.refresh_from_db()
        assert post.caption == "First draft"

    def test_the_page_edits_a_hub_made_post_in_place(self, owner, owner_client, workspace, linkedin):
        post = Post.objects.create(workspace=workspace, author=owner, caption="Hand-written")
        PlatformPost.objects.create(post=post, social_account=linkedin, status="draft")
        page = _page(owner_client, workspace, post)
        assert "Hand-written</textarea>" in page and "Edit it in the composer" not in page
        assert "Edit its text in place" in page
        assert _edit(owner_client, workspace, post).status_code == 200
        check = EditCheck.objects.get()
        assert check.post_id == post.id and check.text == EDITED

    def test_without_htmx_a_save_returns_to_the_page(self, api, owner, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        services.approve_and_schedule(post, owner)
        r = owner_client.post(_url("edit", workspace, post), {"text": EDITED}, follow=True)
        assert r.status_code == 200 and "It stays scheduled for" in html_lib.unescape(r.content.decode())
        post.refresh_from_db()
        assert post.caption == EDITED


# ---------------------------------------------------------------------------
# Tweets queue a check on a direct edit
# ---------------------------------------------------------------------------


def _act(client, workspace, tweet, action, **data):
    url = reverse("review:tweet_action", kwargs={"workspace_id": workspace.id, "tweet_id": tweet.id, "action": action})
    return client.post(url, data, HTTP_HX_REQUEST="true")


@pytest.mark.django_db
class TestTweetChecks:
    def test_a_saved_edit_queues_a_check_of_that_text(self, owner, owner_client, workspace):
        tweet = _tweet(workspace)
        r = _act(owner_client, workspace, tweet, "save", text="My own wording of it.")
        assert r.status_code == 200
        check = EditCheck.objects.get()
        assert (check.target, check.tweet_id, check.text, check.max_chars) == (
            "tweet",
            tweet.id,
            "My own wording of it.",
            280,
        )
        assert check.created_by == owner and check.post_id is None
        html = r.content.decode()
        assert "Checking your edit" in html and f'id="tweet-check-{tweet.id}"' in html
        assert reverse("review:tweet_check", kwargs={"workspace_id": workspace.id, "tweet_id": tweet.id}) in html
        assert "data-autosave-status" in html and "data-cancel" not in html and "data-save" not in html

    def test_saving_the_same_text_queues_nothing(self, owner_client, workspace):
        tweet = _tweet(workspace)
        _act(owner_client, workspace, tweet, "save", text=tweet.text)
        assert not EditCheck.objects.exists()

    def test_the_label_follows_the_tweets_check(self, api, owner_client, workspace):
        tweet = _tweet(workspace)
        _act(owner_client, workspace, tweet, "save", text="Too long " * 40)
        url = reverse("review:tweet_check", kwargs={"workspace_id": workspace.id, "tweet_id": tweet.id})
        assert 'data-edit-check="pending"' in owner_client.get(url).content.decode()
        job = _claim(api)
        assert job["kind"] == "check" and job["check"]["target"] == "tweet"
        assert job["check"]["tweet"]["id"] == str(tweet.id) and job["check"]["max_chars"] == 280
        assert _result(api, job, ["It is 360 characters, and the limit is 280"], None).status_code == 200
        html = owner_client.get(url).content.decode()
        assert 'data-edit-check="warnings"' in html and "It is 360 characters, and the limit is 280" in html
        assert "hx-get" not in html
        # The agent's rewrite replaces the text, and the label about the owner's text goes away.
        tweet.refresh_from_db()
        tweet.text = tweet.written_text = "A new short wording."
        tweet.save()
        assert 'data-edit-check="none"' in owner_client.get(url).content.decode()

    def test_an_edit_sent_with_a_rewrite_request_is_checked_too(self, owner_client, workspace):
        tweet = _tweet(workspace)
        _act(owner_client, workspace, tweet, "change", text="My edit before the rewrite.", body="Shorter.")
        assert EditCheck.objects.get().text == "My edit before the rewrite."
        tweet.refresh_from_db()
        assert tweet.change_request == "Shorter."


# ---------------------------------------------------------------------------
# One claim call for every kind of job
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestUnifiedClaim:
    def _one_of_each(self, api, owner, owner_client, workspace, linkedin):
        chat.send(workspace, owner, "Move Tuesday's post to Friday")
        tweets.approve(_tweet(workspace, n=1), owner)
        revised = _submit(api, linkedin, source_id="revised")
        services.queue_revision(revised, owner, "Shorter")
        edited = _submit(api, linkedin, source_id="edited")
        _edit(owner_client, workspace, edited)

    def test_the_kinds_take_turns_and_each_job_is_claimed_once(self, api, owner, owner_client, workspace, linkedin):
        self._one_of_each(api, owner, owner_client, workspace, linkedin)
        got = []
        after = None
        while (job := _claim(api, after=after)) is not None:
            got.append(job)
            after = job["kind"]
        assert [j["kind"] for j in got] == ["chat", "tweet", "revision", "check"]
        chat_job, tweet_job, revision_job, check_job = got
        # Each carries what that kind's own claim call returns.
        assert chat_job["request"]["body"] == "Move Tuesday's post to Friday" and "history" in chat_job
        assert tweet_job["job"]["kind"] == "post" and tweet_job["job"]["claim_token"]
        assert revision_job["revision"]["body"] == "Shorter" and revision_job["item"]["source_id"] == "revised"
        assert check_job["check"]["text"] == EDITED and check_job["check"]["claim_token"]
        assert check_job["check"]["item"]["run_folder"] == "/Users/owner/runs/2026-12-01"
        assert check_job["check"]["item"]["source_id"] == "edited"
        # Claimed once: each row is marked, and nothing is left to claim.
        assert RevisionRequest.objects.get().status == "claimed"
        assert EditCheck.objects.get().status == "claimed"
        assert Tweet.objects.get().status == "posting"
        assert _claim(api) is None

    def test_the_turn_starts_after_the_kind_received_last(self, api, owner, owner_client, workspace, linkedin):
        self._one_of_each(api, owner, owner_client, workspace, linkedin)
        assert _claim(api, after="revision")["kind"] == "check"
        assert _claim(api, after="check")["kind"] == "chat"
        assert _claim(api, after="tweet")["kind"] == "revision"
        assert _claim(api, after="revision")["kind"] == "tweet"

    def test_one_busy_kind_doesnt_hold_back_the_others(self, api, owner, owner_client, workspace, linkedin):
        for n in range(3):
            chat.send(workspace, owner, f"Message {n}")
        post = _submit(api, linkedin)
        _edit(owner_client, workspace, post)
        first = _claim(api)
        second = _claim(api, after=first["kind"])
        assert (first["kind"], second["kind"]) == ("chat", "check")

    def test_kinds_limits_what_is_claimed(self, api, owner, owner_client, workspace, linkedin):
        self._one_of_each(api, owner, owner_client, workspace, linkedin)
        # While the Sunday research holds its lock, the worker leaves out revisions.
        kinds = ["chat", "tweet", "check"]
        assert [_claim(api, kinds=kinds)["kind"] for _ in range(3)] == ["chat", "tweet", "check"]
        assert _claim(api, kinds=kinds) is None
        assert _claim(api)["kind"] == "revision"
        r = _post_json(api, "/api/v1/review/jobs/claim", {"kinds": ["revisions"]})
        assert r.status_code == 422 and "Unknown job kinds: revisions" in r.json()["detail"]

    def test_the_old_claim_calls_still_work(self, api, owner, owner_client, workspace, linkedin):
        self._one_of_each(api, owner, owner_client, workspace, linkedin)
        assert _post_json(api, "/api/v1/review/chat/claim", {}).json()["request"]["body"]
        assert _post_json(api, "/api/v1/review/tweets/claim", {}).json()["job"]["kind"] == "post"
        assert _post_json(api, "/api/v1/review/revisions/claim", {}).json()["revision"]["body"] == "Shorter"
        assert _claim(api)["kind"] == "check"

    def test_a_check_on_a_post_outside_the_keys_accounts_isnt_handed_out(
        self, owner, owner_client, workspace, linkedin, bluesky, api
    ):
        post = _submit(api, linkedin, bluesky)
        _edit(owner_client, workspace, post)
        issued = _issue(workspace, owner, [linkedin], ["claim_revisions"])
        narrow = _SecureClient(HTTP_AUTHORIZATION=f"Bearer {issued.plaintext_token}")
        assert _claim(narrow) is None
        assert _claim(api)["kind"] == "check"

    def test_a_claim_that_ran_out_is_handed_out_again(self, api, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        _edit(owner_client, workspace, post)
        first = _claim(api)
        assert _claim(api) is None
        EditCheck.objects.update(claim_expires_at=timezone.now() - timedelta(seconds=1))
        again = _claim(api)
        assert again["check"]["id"] == first["check"]["id"]
        assert again["check"]["claim_token"] != first["check"]["claim_token"]
        assert _result(api, first).status_code == 409
        assert EditCheck.objects.get().claim_count == 2

    def test_the_claim_needs_the_claim_scope(self, workspace, owner, linkedin):
        issued = _issue(workspace, owner, [linkedin], ["submit_content"])
        key = _SecureClient(HTTP_AUTHORIZATION=f"Bearer {issued.plaintext_token}")
        assert _post_json(key, "/api/v1/review/jobs/claim", {}).status_code == 403


# ---------------------------------------------------------------------------
# The result and the label beside the editor
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestCheckResult:
    def test_the_result_is_stored_with_the_version_it_checked(self, api, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        _edit(owner_client, workspace, post)
        job = _claim(api)
        warning = "2,950 characters; LinkedIn posts here run 2,000 to 2,900"
        r = _result(api, job, [warning, "  The number $44 billion isn't in the sources  "])
        assert r.status_code == 200 and r.json()["status"] == "done"
        check = EditCheck.objects.get()
        assert check.status == "done" and check.sources_available is True and check.completed_at
        assert check.warnings == [warning, "The number $44 billion isn't in the sources"]
        assert check.version == post.versions.order_by("-version_number").first()
        # A repeat of the same report changes nothing.
        assert _result(api, job, []).status_code == 200
        check.refresh_from_db()
        assert len(check.warnings) == 2

    def test_a_report_without_the_claim_is_refused(self, api, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        _edit(owner_client, workspace, post)
        check = EditCheck.objects.get()
        r = _post_json(
            api,
            f"/api/v1/review/checks/{check.id}/result",
            {"claim_token": "00000000-0000-0000-0000-000000000000", "warnings": []},
        )
        assert r.status_code == 409
        check.refresh_from_db()
        assert check.status == "queued"

    def test_a_check_that_didnt_run_is_recorded(self, api, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        _edit(owner_client, workspace, post)
        job = _claim(api)
        r = _post_json(
            api,
            f"/api/v1/review/checks/{job['check']['id']}/fail",
            {"claim_token": job["check"]["claim_token"], "reason": "argument.json isn't valid JSON."},
        )
        assert r.status_code == 200
        html = _label(owner_client, workspace, post)
        assert 'data-edit-check="failed"' in html and "The checks didn't run: argument.json" in html

    def test_each_label_state(self, api, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        _edit(owner_client, workspace, post)

        pending = _label(owner_client, workspace, post)
        assert 'data-edit-check="pending"' in pending and "Checking your edit" in pending
        assert "every 3s" in pending
        # The label sits inside the editor form, whose target is the live element. It must swap only itself.
        assert 'hx-target="this"' in pending

        # No report within a few minutes: the Mac is offline or busy. The label keeps asking.
        EditCheck.objects.update(created_at=timezone.now() - edits.OFFLINE_AFTER - timedelta(seconds=5))
        offline = _label(owner_client, workspace, post)
        assert 'data-edit-check="offline"' in offline
        assert "Not checked yet; the Mac is offline or busy" in offline and "every 15s" in offline

        job = _claim(api)
        _result(api, job, [])
        passed = _label(owner_client, workspace, post)
        assert 'data-edit-check="pass"' in passed and "Checks pass" in passed and "hx-get" not in passed

    def test_warnings_show_in_plain_words_and_approval_still_works(self, api, owner, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        _edit(owner_client, workspace, post)
        _result(api, _claim(api), ["2,950 characters; LinkedIn posts here run 2,000 to 2,900"])
        page = _page(owner_client, workspace, post)
        assert 'data-edit-check="warnings"' in page
        assert "2,950 characters; LinkedIn posts here run 2,000 to 2,900" in page
        assert "You can still approve" in page
        assert "data-approve" in page and "data-approve disabled" not in page
        r = owner_client.post(_url("approve", workspace, post))
        assert r.status_code == 302
        post.refresh_from_db()
        pp = post.platform_posts.get()
        assert pp.status == "scheduled" and pp.effective_caption == EDITED

    def test_missing_sources_show_the_length_check_only(self, api, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        _edit(owner_client, workspace, post)
        _result(api, _claim(api), ["1,050 characters; LinkedIn posts here run 2,000 to 2,900"], False)
        html = _label(owner_client, workspace, post)
        assert "1,050 characters" in html
        assert "The sources for this post aren't on the Mac, so only the length was checked." in html

    def test_a_result_for_an_earlier_text_shows_as_checking(self, api, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        _edit(owner_client, workspace, post, "The first wording, which I saved.")
        first = _claim(api)
        _edit(owner_client, workspace, post, EDITED)
        # The Mac reports on the first text after the owner saved a second one.
        assert _result(api, first, ["The number $44 billion isn't in the sources"]).status_code == 200
        html = _label(owner_client, workspace, post)
        assert 'data-edit-check="pending"' in html and "$44 billion" not in html
        _result(api, _claim(api), [])
        assert 'data-edit-check="pass"' in _label(owner_client, workspace, post)

    def test_a_text_changed_after_the_check_shows_as_checking(self, api, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        _edit(owner_client, workspace, post)
        _result(api, _claim(api), [])
        # The text changed with no version of its own, so the result no longer covers it.
        Post.objects.filter(id=post.id).update(caption="Changed somewhere else.")
        post.refresh_from_db()
        assert edits.post_state(post).state == "pending"

    def test_the_agents_next_version_takes_the_label_away(self, api, owner, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        _edit(owner_client, workspace, post)
        _result(api, _claim(api), ['The post never says "I"'])
        post.refresh_from_db()
        assert edits.post_state(post).state == "warnings"
        services.queue_revision(post, owner, "Shorter")
        claimed = _claim(api)
        assert claimed["kind"] == "revision"
        r = _post_json(
            api,
            f"/api/v1/review/revisions/{claimed['revision']['id']}/complete",
            {
                "claim_token": claimed["revision"]["claim_token"],
                "reply": "Shortened it.",
                "platform_versions": [{"account_id": str(linkedin.id), "caption": "The agent's shorter text."}],
            },
        )
        assert r.status_code == 200, r.content
        post.refresh_from_db()
        assert edits.post_state(post) is None
        assert 'data-edit-check="none"' in _label(owner_client, workspace, post)


# ---------------------------------------------------------------------------
# Two claim calls at once
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
class TestConcurrentClaims:
    def test_two_claims_at_once_get_different_jobs(self):
        owner = User.objects.create_user(email="o3@example.com", password="x", tos_accepted_at=timezone.now())
        ws = Workspace.objects.get(memberships__user=owner)
        account = SocialAccount.objects.create(
            workspace=ws,
            platform="linkedin_personal",
            account_platform_id="li-7",
            account_name="LI",
            connection_status="connected",
        )
        for n in range(2):
            post = Post.objects.create(workspace=ws, author=owner, caption=f"Draft {n}")
            PlatformPost.objects.create(post=post, social_account=account, status="pending_review")
            edits.save_post_text(post, owner, f"Edited draft {n}, as I wrote it.")

        barrier = threading.Barrier(2)
        results, errors = [None, None], []

        def worker(i):
            try:
                barrier.wait()
                results[i] = jobs.claim_next(ws, allowed_account_ids={account.id})
            except Exception as exc:  # noqa: BLE001 - surfaced by the assertion below
                errors.append(exc)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert not errors, errors
        assert all(r is not None and r[0] == "check" for r in results)
        assert results[0][1].id != results[1][1].id
        assert set(EditCheck.objects.values_list("claim_count", flat=True)) == {1}
