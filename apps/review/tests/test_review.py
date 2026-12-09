"""Review and rework: producer API, revision queue, approval, and the Review pages.

Runs against the real PostgreSQL test database. The claim tests use real
threads with their own connections so ``SELECT … FOR UPDATE SKIP LOCKED`` is
exercised, not simulated.
"""

from __future__ import annotations

import json
import threading
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from django.db import connection, connections, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.api_keys import services as key_services
from apps.approvals.models import ApprovalAction, PostComment
from apps.composer.models import PlatformPost, Post, PostVersion
from apps.media_library.models import MediaAsset
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.review import services
from apps.review.models import FeedbackRule, ReviewItem, RevisionRequest
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def owner(db):
    user = User.objects.create_user(
        email="owner@example.com", password="testpass123", name="Owner", tos_accepted_at=timezone.now()
    )
    # Drop the personal organization the post-save signal provisions.
    org_ids = list(OrgMembership.objects.filter(user=user).values_list("organization_id", flat=True))
    WorkspaceMembership.objects.filter(user=user).delete()
    OrgMembership.objects.filter(user=user).delete()
    Organization.objects.filter(id__in=org_ids).delete()
    return user


@pytest.fixture
def workspace(db, owner):
    org = Organization.objects.create(name="Cosimo")
    ws = Workspace.objects.create(organization=org, name="Publishing")
    OrgMembership.objects.create(user=owner, organization=org, org_role="owner")
    WorkspaceMembership.objects.create(user=owner, workspace=ws, workspace_role="owner")
    return ws


@pytest.fixture
def linkedin(workspace):
    return SocialAccount.objects.create(
        workspace=workspace,
        platform="linkedin_personal",
        account_platform_id="li-1",
        account_name="Eliot on LinkedIn",
        connection_status="connected",
    )


@pytest.fixture
def bluesky(workspace):
    return SocialAccount.objects.create(
        workspace=workspace,
        platform="bluesky",
        account_platform_id="bsky-1",
        account_name="Eliot on Bluesky",
        connection_status="connected",
    )


def _issue(workspace, owner, accounts, permissions):
    return key_services.issue_api_key(
        workspace=workspace,
        social_accounts=accounts,
        issued_by=owner,
        name="producer",
        permissions=permissions,
    )


class _SecureClient(Client):
    def generic(self, method, path, *args, **kwargs):
        kwargs["secure"] = True
        return super().generic(method, path, *args, **kwargs)


@pytest.fixture
def api(workspace, owner, linkedin, bluesky):
    issued = _issue(workspace, owner, [linkedin, bluesky], ["submit_content", "claim_revisions"])
    return _SecureClient(HTTP_AUTHORIZATION=f"Bearer {issued.plaintext_token}")


@pytest.fixture
def owner_client(owner):
    c = Client()
    c.force_login(owner)
    return c


def _post_json(client, path, body):
    return client.post(path, data=json.dumps(body), content_type="application/json")


def _asset(workspace, media_type="image", name="slide.png", mime="image/png"):
    return MediaAsset.objects.create(
        organization=workspace.organization,
        workspace=workspace,
        file=f"test/{name}",
        filename=name,
        media_type=media_type,
        mime_type=mime,
    )


def _submit_payload(linkedin, bluesky=None, *, source_id="weekly-2026-12-01-a", caption="First draft", **extra):
    planned = (timezone.now() + timedelta(days=2)).replace(microsecond=0)
    versions = [{"account_id": str(linkedin.id), "caption": caption, "planned_at": planned.isoformat()}]
    if bluesky is not None:
        versions.append(
            {"account_id": str(bluesky.id), "caption": caption + " (short)", "planned_at": planned.isoformat()}
        )
    body = {
        "type": "text_post",
        "producer": "weekly-posts",
        "source_id": source_id,
        "run_folder": "/Users/owner/runs/2026-12-01",
        "title": "Why private credit funds still reconcile by hand",
        "sources": [{"label": "Fed note", "url": "https://example.com/fed", "quote": "A quote."}],
        "platform_versions": versions,
    }
    body.update(extra)
    return body


def _submit(api, linkedin, bluesky=None, **kw):
    r = _post_json(api, "/api/v1/review/items", _submit_payload(linkedin, bluesky, **kw))
    assert r.status_code in (200, 201), r.content
    return Post.objects.get(id=r.json()["item"]["id"])


# ---------------------------------------------------------------------------
# Submit
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSubmit:
    def test_repeat_submit_updates_the_same_item(self, api, linkedin, bluesky, workspace):
        first = _post_json(api, "/api/v1/review/items", _submit_payload(linkedin, bluesky))
        assert first.status_code == 201, first.content
        body = first.json()
        assert body["created"] is True and body["version"] == 1
        assert body["item"]["status"] == "ready"

        second = _post_json(api, "/api/v1/review/items", _submit_payload(linkedin, bluesky, caption="Second draft"))
        assert second.status_code == 200, second.content
        assert second.json()["created"] is False
        assert second.json()["item"]["id"] == body["item"]["id"]

        assert Post.objects.filter(workspace=workspace).count() == 1
        assert ReviewItem.objects.filter(workspace=workspace).count() == 1
        post = Post.objects.get(id=body["item"]["id"])
        assert post.caption == "Second draft"
        statuses = {pp.social_account_id: pp for pp in post.platform_posts.all()}
        assert statuses[bluesky.id].effective_caption == "Second draft (short)"
        assert {pp.status for pp in statuses.values()} == {"pending_review"}
        assert all(pp.planned_at is not None and pp.scheduled_at is None for pp in statuses.values())
        versions = list(post.versions.order_by("version_number"))
        assert [v.version_number for v in versions] == [1, 2]
        assert versions[0].snapshot["caption"] == "First draft"
        assert versions[1].snapshot["caption"] == "Second draft"
        # One producer user, shown by name, and it authored both versions.
        producer = ReviewItem.objects.get(post=post).producer_user
        assert producer.name == "Weekly posts" and not producer.is_active
        assert {v.created_by_id for v in versions} == {producer.id}
        assert User.objects.filter(email__endswith="@" + services.PRODUCER_EMAIL_DOMAIN).count() == 1

    def test_account_outside_the_key_allowlist_is_refused(self, workspace, owner, linkedin, bluesky):
        issued = _issue(workspace, owner, [linkedin], ["submit_content"])
        c = _SecureClient(HTTP_AUTHORIZATION=f"Bearer {issued.plaintext_token}")
        r = _post_json(c, "/api/v1/review/items", _submit_payload(linkedin, bluesky))
        assert r.status_code == 403
        assert not Post.objects.filter(workspace=workspace).exists()

    def test_submit_needs_the_submit_scope(self, workspace, owner, linkedin):
        issued = _issue(workspace, owner, [linkedin], ["claim_revisions"])
        c = _SecureClient(HTTP_AUTHORIZATION=f"Bearer {issued.plaintext_token}")
        r = _post_json(c, "/api/v1/review/items", _submit_payload(linkedin))
        assert r.status_code == 403
        assert not ReviewItem.objects.exists()

    def test_platform_versions_with_different_media_are_refused(self, api, workspace, linkedin, bluesky):
        a, b = _asset(workspace, name="a.png"), _asset(workspace, name="b.png")
        body = _submit_payload(linkedin, bluesky)
        body["platform_versions"][0]["media_ids"] = [str(a.id)]
        body["platform_versions"][1]["media_ids"] = [str(b.id)]
        r = _post_json(api, "/api/v1/review/items", body)
        assert r.status_code == 422
        assert "same media" in r.json()["detail"]
        assert not Post.objects.filter(workspace=workspace).exists()

    def test_media_and_alt_text_are_attached(self, api, workspace, linkedin):
        a, b = _asset(workspace, name="a.png"), _asset(workspace, name="b.png")
        body = _submit_payload(linkedin, type="image_post")
        body["platform_versions"][0]["media_ids"] = [str(b.id), str(a.id)]
        body["platform_versions"][0]["alt_texts"] = ["Chart of fund flows", "Portrait"]
        r = _post_json(api, "/api/v1/review/items", body)
        assert r.status_code == 201, r.content
        post = Post.objects.get(id=r.json()["item"]["id"])
        attachments = list(post.media_attachments.order_by("position"))
        assert [(m.media_asset_id, m.alt_text) for m in attachments] == [
            (b.id, "Chart of fund flows"),
            (a.id, "Portrait"),
        ]

    def test_scheduled_item_is_not_overwritten(self, api, linkedin):
        post = _submit(api, linkedin)
        PlatformPost.objects.filter(post=post).update(status="scheduled", scheduled_at=timezone.now())
        r = _post_json(api, "/api/v1/review/items", _submit_payload(linkedin, caption="Late change"))
        assert r.status_code == 409
        post.refresh_from_db()
        assert post.caption == "First draft"
        assert post.versions.count() == 1


# ---------------------------------------------------------------------------
# Revision queue
# ---------------------------------------------------------------------------


def _feedback(post, owner, body="Make the first line shorter", target=None):
    return services.queue_revision(post, owner, body, target or {"kind": "whole"})


@pytest.mark.django_db
class TestClaim:
    def test_claim_returns_item_version_thread_and_rules(self, api, owner, workspace, linkedin):
        post = _submit(api, linkedin)
        FeedbackRule.objects.create(workspace=workspace, content_type="text_post", text="No exclamation points")
        FeedbackRule.objects.create(workspace=workspace, content_type="video", text="Caption every clip")
        FeedbackRule.objects.create(workspace=workspace, text="Old rule", active=False)
        revision = _feedback(post, owner, target={"kind": "text", "excerpt": "First draft"})

        r = _post_json(api, "/api/v1/review/revisions/claim", {})
        assert r.status_code == 200, r.content
        body = r.json()
        assert body["revision"]["id"] == str(revision.id)
        assert body["revision"]["target"] == {"kind": "text", "excerpt": "First draft"}
        assert body["revision"]["claim_token"]
        assert body["item"]["source_id"] == "weekly-2026-12-01-a"
        assert body["item"]["status"] == "reworking"
        assert body["current_version"]["number"] == 1
        assert body["current_version"]["snapshot"]["caption"] == "First draft"
        assert [t["body"] for t in body["thread"]] == ["Make the first line shorter"]
        assert [rule["text"] for rule in body["rules"]] == ["No exclamation points"]

        revision.refresh_from_db()
        assert revision.status == "claimed" and revision.claim_count == 1
        assert revision.claim_expires_at - revision.claimed_at == timedelta(minutes=30)

        # Nothing else queued.
        assert _post_json(api, "/api/v1/review/revisions/claim", {}).json() == {"revision": None}

    def test_claim_needs_the_claim_scope(self, workspace, owner, linkedin, api):
        post = _submit(api, linkedin)
        _feedback(post, owner)
        issued = _issue(workspace, owner, [linkedin], ["submit_content"])
        c = _SecureClient(HTTP_AUTHORIZATION=f"Bearer {issued.plaintext_token}")
        assert _post_json(c, "/api/v1/review/revisions/claim", {}).status_code == 403
        assert RevisionRequest.objects.get().status == "queued"

    def test_expired_claim_is_claimed_again(self, api, owner, workspace, linkedin):
        post = _submit(api, linkedin)
        revision = _feedback(post, owner)
        first = _post_json(api, "/api/v1/review/revisions/claim", {}).json()["revision"]
        # Still held: nothing to claim.
        assert _post_json(api, "/api/v1/review/revisions/claim", {}).json() == {"revision": None}

        RevisionRequest.objects.filter(id=revision.id).update(claim_expires_at=timezone.now() - timedelta(seconds=1))
        second = _post_json(api, "/api/v1/review/revisions/claim", {}).json()["revision"]
        assert second["id"] == first["id"]
        assert second["claim_token"] != first["claim_token"]
        revision.refresh_from_db()
        assert revision.claim_count == 2

        # The first claimer lost the claim and can't complete it.
        r = _post_json(
            api,
            f"/api/v1/review/revisions/{revision.id}/complete",
            {"claim_token": first["claim_token"], "reply": "Done"},
        )
        assert r.status_code == 409
        assert post.versions.count() == 1


@pytest.mark.django_db(transaction=True)
class TestConcurrency:
    def _setup(self):
        owner = User.objects.create_user(email="o2@example.com", password="x", tos_accepted_at=timezone.now())
        ws = Workspace.objects.get(memberships__user=owner)
        account = SocialAccount.objects.create(
            workspace=ws,
            platform="linkedin_personal",
            account_platform_id="li-9",
            account_name="LI",
            connection_status="connected",
        )
        return owner, ws, account

    def _run_parallel(self, fn, n=2):
        barrier = threading.Barrier(n)
        results, errors = [None] * n, []

        def worker(i):
            try:
                barrier.wait()
                results[i] = fn(i)
            except Exception as exc:  # noqa: BLE001 - surfaced by the assertion below
                errors.append(exc)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert not errors, errors
        return results

    def test_two_concurrent_claimers_one_wins(self):
        owner, ws, account = self._setup()
        post, _, _ = services.submit_item(
            workspace=ws,
            content_type="text_post",
            producer="weekly-posts",
            source_id="race-1",
            content=services.ItemContent(
                platform_versions=[services.PlatformVersionInput(account=account, caption="Draft")]
            ),
        )
        revision = services.queue_revision(post, owner, "Shorter", {"kind": "whole"})

        results = self._run_parallel(lambda i: services.claim_next(workspace=ws, allowed_account_ids={account.id}), n=2)
        winners = [r for r in results if r is not None]
        assert len(winners) == 1
        assert winners[0].id == revision.id
        revision.refresh_from_db()
        assert revision.status == "claimed" and revision.claim_count == 1

    def test_locked_row_is_skipped_without_waiting(self):
        owner, ws, account = self._setup()
        post, _, _ = services.submit_item(
            workspace=ws,
            content_type="text_post",
            producer="weekly-posts",
            source_id="race-2",
            content=services.ItemContent(
                platform_versions=[services.PlatformVersionInput(account=account, caption="Draft")]
            ),
        )
        services.queue_revision(post, owner, "Shorter", {"kind": "whole"})
        holding = threading.Event()
        release = threading.Event()
        seen = {}

        def holder():
            try:
                with transaction.atomic():
                    list(RevisionRequest.objects.select_for_update().all())
                    holding.set()
                    release.wait(10)
            finally:
                connections.close_all()

        t = threading.Thread(target=holder)
        t.start()
        assert holding.wait(10)
        started = timezone.now()
        seen["claim"] = services.claim_next(workspace=ws, allowed_account_ids={account.id})
        waited = timezone.now() - started
        release.set()
        t.join(10)
        assert seen["claim"] is None
        assert waited < timedelta(seconds=2)
        # Once released, the request is claimable.
        assert services.claim_next(workspace=ws, allowed_account_ids={account.id}) is not None

    def test_parallel_submits_make_one_item(self):
        owner, ws, account = self._setup()

        def submit(i):
            return services.submit_item(
                workspace=ws,
                content_type="text_post",
                producer="weekly-posts",
                source_id="same-source",
                content=services.ItemContent(
                    platform_versions=[services.PlatformVersionInput(account=account, caption=f"Draft {i}")]
                ),
            )

        results = self._run_parallel(submit, n=3)
        assert len({post.id for post, _, _ in results}) == 1
        assert sum(1 for _, created, _ in results if created) == 1
        assert ReviewItem.objects.filter(workspace=ws, source_id="same-source").count() == 1
        assert sorted(PostVersion.objects.filter(post=results[0][0]).values_list("version_number", flat=True)) == [
            1,
            2,
            3,
        ]
        connection.close()


@pytest.mark.django_db
class TestCompleteAndFail:
    def _claimed(self, api, owner, linkedin, bluesky=None):
        post = _submit(api, linkedin, bluesky)
        revision = _feedback(post, owner)
        token = _post_json(api, "/api/v1/review/revisions/claim", {}).json()["revision"]["claim_token"]
        return post, revision, token

    def test_complete_saves_a_version_and_replies_in_the_thread(self, api, owner, linkedin, bluesky):
        post, revision, token = self._claimed(api, owner, linkedin, bluesky)
        assert {pp.status for pp in post.platform_posts.all()} == {"changes_requested"}

        r = _post_json(
            api,
            f"/api/v1/review/revisions/{revision.id}/complete",
            {
                "claim_token": token,
                "reply": "Cut the first line to nine words.",
                "platform_versions": [{"account_id": str(linkedin.id), "caption": "Shorter first line"}],
            },
        )
        assert r.status_code == 200, r.content
        assert r.json()["item"]["status"] == "ready"

        revision.refresh_from_db()
        assert revision.status == "done"
        assert revision.result_version.version_number == 2
        assert revision.result_version.snapshot["revision_request_id"] == str(revision.id)
        post.refresh_from_db()
        pps = {pp.social_account_id: pp for pp in post.platform_posts.all()}
        assert pps[linkedin.id].effective_caption == "Shorter first line"
        # The Bluesky version wasn't in the payload and keeps its text.
        assert pps[bluesky.id].effective_caption == "First draft (short)"
        assert {pp.status for pp in pps.values()} == {"pending_review"}

        reply = PostComment.objects.get(post=post, parent_comment=revision.comment)
        assert reply.body == "Cut the first line to nine words."
        assert reply.author.name == "Weekly posts"
        assert ApprovalAction.objects.filter(post=post, action="resubmitted").exists()

        # Retrying with the same token replays without a second version.
        again = _post_json(
            api, f"/api/v1/review/revisions/{revision.id}/complete", {"claim_token": token, "reply": "Again"}
        )
        assert again.status_code == 200
        assert post.versions.count() == 2

    def test_item_stays_in_rework_while_another_request_is_open(self, api, owner, linkedin):
        post, revision, token = self._claimed(api, owner, linkedin)
        _feedback(post, owner, body="Also add a source")
        _post_json(api, f"/api/v1/review/revisions/{revision.id}/complete", {"claim_token": token, "reply": "Done"})
        assert post.platform_posts.get().status == "changes_requested"

    def test_fail_keeps_the_previous_version(self, api, owner, linkedin):
        post, revision, token = self._claimed(api, owner, linkedin)
        r = _post_json(
            api,
            f"/api/v1/review/revisions/{revision.id}/fail",
            {"claim_token": token, "reason": "The source page is behind a login, so I can't check the figure."},
        )
        assert r.status_code == 200, r.content
        revision.refresh_from_db()
        assert revision.status == "failed"
        assert revision.failure_reason.startswith("The source page")
        assert revision.result_version is None
        post.refresh_from_db()
        assert post.versions.count() == 1
        assert post.caption == "First draft"
        assert post.platform_posts.get().status == "pending_review"
        note = PostComment.objects.get(post=post, parent_comment=revision.comment)
        assert "behind a login" in note.body and note.author.name == "Weekly posts"

    def test_wrong_token_is_refused(self, api, owner, linkedin):
        post, revision, _ = self._claimed(api, owner, linkedin)
        r = _post_json(
            api,
            f"/api/v1/review/revisions/{revision.id}/fail",
            {"claim_token": "00000000-0000-0000-0000-000000000000", "reason": "No"},
        )
        assert r.status_code == 409
        revision.refresh_from_db()
        assert revision.status == "claimed"

    def test_thread_read_and_producer_reply(self, api, owner, linkedin):
        post = _submit(api, linkedin)
        services.post_reply(post, owner, "Which source is the 40% figure from?")
        r = _post_json(api, f"/api/v1/review/items/{post.id}/thread", {"body": "The Fed note, page 3."})
        assert r.status_code == 201, r.content
        thread = api.get(f"/api/v1/review/items/{post.id}/thread").json()["thread"]
        assert [(t["author_is_producer"], t["body"]) for t in thread] == [
            (False, "Which source is the 40% figure from?"),
            (True, "The Fed note, page 3."),
        ]
        # A question never queues a revision.
        assert not RevisionRequest.objects.filter(post=post).exists()
        assert post.platform_posts.get().status == "pending_review"

    def test_rules_endpoint_filters_by_type_and_producer(self, api, workspace):
        FeedbackRule.objects.create(workspace=workspace, text="All")
        FeedbackRule.objects.create(workspace=workspace, content_type="video", text="Video only")
        FeedbackRule.objects.create(workspace=workspace, producer="clips", text="Clips producer")
        body = api.get("/api/v1/review/rules?type=text_post&producer=weekly-posts").json()
        assert [r["text"] for r in body["rules"]] == ["All"]


# ---------------------------------------------------------------------------
# Review UI: feedback, approval, rejection
# ---------------------------------------------------------------------------


def _url(name, workspace, post=None, **kw):
    kwargs = {"workspace_id": workspace.id, **kw}
    if post is not None:
        kwargs["post_id"] = post.id
    return reverse(f"review:{name}", kwargs=kwargs)


@pytest.mark.django_db
class TestReviewActions:
    def test_a_chat_message_queues_a_change_for_the_agent(self, api, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        r = owner_client.post(
            _url("message", workspace, post), {"body": "Say who the reader is."}, HTTP_HX_REQUEST="true"
        )
        assert r.status_code == 200
        revision = RevisionRequest.objects.get()
        assert revision.target == {"kind": "whole"}
        assert revision.status == "queued" and revision.comment.body == "Say who the reader is."
        assert post.platform_posts.get().status == "changes_requested"
        html = r.content.decode()
        # The answer carries the chat with the message and the waiting line, and a Schedule button that waits.
        assert 'id="review-messages"' in html and "Say who the reader is." in html
        assert 'data-working="queued"' in html
        assert "is-disabled" in html and "You can schedule it when the change arrives." in html
        assert "data-schedule-default" not in html
        # The preview keeps its place: no version changed.
        assert 'id="review-preview"' not in html
        assert not FeedbackRule.objects.exists()

    def test_an_empty_chat_message_changes_nothing(self, api, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        r = owner_client.post(_url("message", workspace, post), {"body": "   "}, HTTP_HX_REQUEST="true")
        assert r.status_code == 422 and b"Write the feedback" in r.content
        assert not RevisionRequest.objects.exists()
        assert post.platform_posts.get().status == "pending_review"

    def test_approve_schedules_every_waiting_version(self, api, owner_client, workspace, linkedin, bluesky):
        post = _submit(api, linkedin, bluesky)
        planned = {pp.id: pp.planned_at for pp in post.platform_posts.all()}

        r = owner_client.post(_url("approve", workspace, post))
        assert r.status_code == 302
        for pp in PlatformPost.objects.filter(post=post):
            assert pp.status == "scheduled" and pp.scheduled_at == planned[pp.id]
            assert ApprovalAction.objects.filter(post=post, platform_post=pp, action="approved").exists()
        post.refresh_from_db()
        assert post.scheduled_at == min(planned.values())

        page = owner_client.get(_url("item", workspace, post)).content.decode()
        assert "data-approve" not in page and "Scheduled for" in page
        assert "Change time" in page and "data-unschedule" in page
        # A scheduled item still takes chat messages; a change returns it to review (EXE-282).
        assert 'id="review-composer"' in page

    def test_a_set_time_under_ten_minutes_away_takes_the_next_open_slot(self, api, owner, workspace, linkedin):
        post = _submit(api, linkedin)
        PlatformPost.objects.filter(post=post).update(planned_at=timezone.now() + timedelta(minutes=5))
        outcomes = services.approve_and_schedule(post, owner)
        pp = post.platform_posts.get()
        assert pp.status == "scheduled" and pp.scheduled_at > timezone.now() + timedelta(hours=1)
        assert "scheduled for" in outcomes[0]

    def test_approval_waits_for_an_open_revision(self, api, owner, workspace, linkedin, bluesky):
        post = _submit(api, linkedin, bluesky)
        bs = post.platform_posts.get(social_account=bluesky)
        services.queue_revision(post, owner, "Fix the Bluesky one", {"kind": "platform", "platform_post_id": bs.id})
        with pytest.raises(services.ReviewError):
            services.approve_and_schedule(post, owner)
        assert post.platform_posts.get(social_account=linkedin).status == "pending_review"

    def test_live_poll_swaps_the_chat_and_the_preview_after_a_revision(
        self, api, owner, owner_client, workspace, linkedin
    ):
        post = _submit(api, linkedin)
        _feedback(post, owner)
        url = _url("live", workspace, post)
        token = services.state_token(post)
        version = services.latest_version_number(post)
        assert owner_client.get(url, {"since": token, "v": version}).status_code == 204

        claim = _post_json(api, "/api/v1/review/revisions/claim", {}).json()["revision"]
        picked_up = owner_client.get(url, {"since": token, "v": version})
        assert picked_up.status_code == 200
        html = picked_up.content.decode()
        assert 'data-working="claimed"' in html and "every 2s" in html
        assert 'id="review-preview"' not in html

        _post_json(
            api,
            f"/api/v1/review/revisions/{claim['id']}/complete",
            {
                "claim_token": claim["claim_token"],
                "reply": "Shortened the first line.",
                "platform_versions": [{"account_id": str(linkedin.id), "caption": "Sharper first line"}],
            },
        )
        done = owner_client.get(url, {"since": token, "v": version})
        html = done.content.decode()
        assert done.status_code == 200 and "HX-Refresh" not in done.headers
        assert 'id="review-preview"' in html and "Sharper first line" in html
        assert "Shortened the first line." in html
        assert "data-working" not in html and "every 10s" in html
        assert "data-approve" in html and "data-approve disabled" not in html.replace("\n", " ")


# ---------------------------------------------------------------------------
# Review pages render each preview type
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestReviewPages:
    def _item(self, api, workspace, linkedin, content_type, media=(), **extra):
        body = _submit_payload(linkedin, source_id=f"src-{content_type}", type=content_type, **extra)
        if media:
            body["platform_versions"][0]["media_ids"] = [str(m.id) for m in media]
            body["platform_versions"][0]["alt_texts"] = [f"Alt {i}" for i, _ in enumerate(media)]
        r = _post_json(api, "/api/v1/review/items", body)
        assert r.status_code == 201, r.content
        return Post.objects.get(id=r.json()["item"]["id"])

    def test_each_preview_type_renders(self, api, owner_client, workspace, linkedin):
        image = _asset(workspace, name="chart.png")
        pdf = _asset(workspace, media_type="document", name="deck.pdf", mime="application/pdf")
        video = _asset(workspace, media_type="video", name="clip.mp4", mime="video/mp4")
        thumb = _asset(workspace, name="thumb.png")
        cases = {
            "text_post": (self._item(api, workspace, linkedin, "text_post"), [b"data-platform-post", b"First draft"]),
            "image_post": (
                self._item(api, workspace, linkedin, "image_post", media=[image]),
                [b'alt="Alt 0"'],
            ),
            "document": (
                self._item(api, workspace, linkedin, "document", media=[pdf]),
                [b'data-preview="document"', b"pdfjs-dist@3.11.174", b"data-pdf-url="],
            ),
            "video": (
                self._item(
                    api,
                    workspace,
                    linkedin,
                    "video",
                    media=[video],
                    captions_vtt="WEBVTT\n\n00:00.000 --> 00:02.000\nHello",
                    thumbnail_media_id=str(thumb.id),
                ),
                [b'data-preview="video"', b'<track kind="captions"', b"poster="],
            ),
            "newsletter": (self._item(api, workspace, linkedin, "newsletter"), [b'data-preview="newsletter"']),
        }
        for content_type, (post, markers) in cases.items():
            r = owner_client.get(_url("item", workspace, post))
            assert r.status_code == 200, content_type
            for marker in markers:
                assert marker in r.content, (content_type, marker)
            assert b"Fed note" in r.content  # sources
            assert b", the time set for it." in r.content and b"The default is " in r.content  # set time
            assert b"data-approve" in r.content
            assert b'id="review-composer"' in r.content
            # The post text in one editor, one message box, and one Schedule panel with its two forms: no
            # selects, checkboxes, or other form (EXE-282 added the editor and the panel's day and time).
            page = r.content[r.content.index(b"data-item-title") : r.content.index(b'id="review-live"')]
            assert b"<select" not in page and b'type="checkbox"' not in page
            assert page.count(b"<textarea") == 2 and page.count(b"<form") == 4
            assert page.count(b'type="date"') == 1 and page.count(b'type="time"') == 1
            assert page.count(b"data-edit-text") == 1 and b"First draft</textarea>" in page

        captions = owner_client.get(_url("captions", workspace, cases["video"][0]))
        assert captions["Content-Type"].startswith("text/vtt")
        assert b"Hello" in captions.content

    def test_times_show_in_the_workspace_time_zone(self, api, owner_client, workspace, linkedin):
        workspace.timezone = "America/New_York"
        workspace.save(update_fields=["timezone"])
        post = _submit(api, linkedin)
        slot = (timezone.now() + timedelta(days=3)).replace(hour=17, minute=15, second=0, microsecond=0)
        PlatformPost.objects.filter(post=post).update(planned_at=slot)
        offset = slot.astimezone(ZoneInfo("America/New_York")).strftime("%H:%M")
        assert offset in ("12:15", "13:15")
        clock = {"12:15": "12:15 p.m.", "13:15": "1:15 p.m."}[offset]

        page = owner_client.get(_url("item", workspace, post)).content.decode()
        assert f"at {clock}, the time set for it" in page and "5:15 p.m." not in page
        board = owner_client.get(_url("board", workspace)).content.decode()
        assert f"held for {slot.astimezone(ZoneInfo('America/New_York')):%a %-d %b}, {offset}" in board
        r = owner_client.post(_url("approve", workspace, post), follow=True)
        assert f"scheduled for {slot.astimezone(ZoneInfo('America/New_York')):%A, %-d %B} at {clock}" in (
            r.content.decode()
        )

    def test_board_places_items_in_their_columns(self, api, owner, owner_client, workspace, linkedin):
        ready = _submit(api, linkedin, source_id="ready-1")
        reworking = _submit(api, linkedin, source_id="rework-1")
        _feedback(reworking, owner)
        draft = Post.objects.create(workspace=workspace, author=owner, caption="Hub draft")
        PlatformPost.objects.create(post=draft, social_account=linkedin)

        r = owner_client.get(_url("board", workspace))
        assert r.status_code == 200
        html = r.content.decode()

        def column_of(post):
            idx = html.index(f'data-item="{post.id}"')
            return html.rfind('data-column="', 0, idx)

        def column_name(post):
            start = column_of(post) + len('data-column="')
            return html[start : html.index('"', start)]

        assert column_name(ready) == "ready"
        assert column_name(reworking) == "reworking"
        assert column_name(draft) == "production"
        assert "<select" not in html

    def test_create_page_links_to_the_review_tab(self, owner_client, workspace):
        r = owner_client.get(reverse("composer:create_landing", kwargs={"workspace_id": workspace.id}))
        assert r.status_code == 200
        assert _url("board", workspace).encode() in r.content


@pytest.mark.django_db
class TestYouTubeThumbnailAndPublicLink:
    def _youtube_api(self, workspace, owner):
        youtube = SocialAccount.objects.create(
            workspace=workspace,
            platform="youtube",
            account_platform_id="yt-1",
            account_name="Cosimo on YouTube",
            connection_status="connected",
        )
        issued = _issue(workspace, owner, [youtube], ["submit_content", "claim_revisions"])
        return youtube, _SecureClient(HTTP_AUTHORIZATION=f"Bearer {issued.plaintext_token}")

    def test_the_item_thumbnail_goes_to_the_youtube_version_and_the_public_link_returns(self, workspace, owner):
        youtube, client = self._youtube_api(workspace, owner)
        video = _asset(workspace, media_type="video", name="ep.mp4", mime="video/mp4")
        thumb = _asset(workspace, name="thumb.png")
        body = {
            "type": "video",
            "producer": "video-clips",
            "source_id": "ep-1",
            "title": "Episode",
            "platform_versions": [
                {"account_id": str(youtube.id), "caption": "Notes", "title": "Episode", "media_ids": [str(video.id)]}
            ],
            "thumbnail_media_id": str(thumb.id),
        }
        r = _post_json(client, "/api/v1/review/items", body)
        assert r.status_code == 201, r.content
        pp = PlatformPost.objects.get(post_id=r.json()["item"]["id"])
        assert pp.platform_extra["thumbnail_asset_id"] == str(thumb.id)
        version = r.json()["item"]["platform_versions"][0]
        assert version["public_url"] is None and version["platform_post_id"] is None

        PlatformPost.objects.filter(id=pp.id).update(
            status="published", platform_post_id="abc123", published_at=timezone.now()
        )
        thread = client.get(f"/api/v1/review/items/{pp.post_id}/thread")
        version = thread.json()["item"]["platform_versions"][0]
        assert version["public_url"] == "https://www.youtube.com/watch?v=abc123"
        assert version["platform_post_id"] == "abc123" and version["published_at"]
