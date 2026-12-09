# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""The workspace chat: the panel, the queue the Mac worker claims, and the post actions it calls.

Runs against the real PostgreSQL test database, through the real API with a real key.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import PlatformPost, Post
from apps.members.models import WorkspaceMembership
from apps.review import chat, services
from apps.review.models import RevisionRequest, WorkspaceChatMessage, WorkspaceChatRequest

from .test_review import (  # noqa: F401 - pytest fixtures are found by name
    _issue,
    _post_json,
    _SecureClient,
    _submit,
    api,
    bluesky,
    linkedin,
    owner,
    owner_client,
    workspace,
)


def _send(owner_client, workspace, body="Move Tuesday's post to Friday", page="/calendar/"):
    url = reverse("review:chat_send", kwargs={"workspace_id": workspace.id})
    return owner_client.post(url, {"body": body, "page": page}, HTTP_HX_REQUEST="true")


def _claim(api):
    r = _post_json(api, "/api/v1/review/chat/claim", {})
    assert r.status_code == 200, r.content
    return r.json()


def _scheduled(api, linkedin, owner, *, source_id, days=3):
    post = _submit(api, linkedin, source_id=source_id)
    pp = post.platform_posts.get()
    pp.planned_at = (timezone.now() + timedelta(days=days)).replace(microsecond=0)
    pp.save(update_fields=["planned_at"])
    outcomes = services.approve_and_schedule(post, owner)
    pp.refresh_from_db()
    assert pp.status == "scheduled", outcomes
    return post, pp


@pytest.mark.django_db
class TestPanel:
    def test_every_workspace_page_has_the_chat_and_the_chat_button_opens_it(self, owner_client, workspace):
        r = owner_client.get(reverse("calendar:calendar", kwargs={"workspace_id": workspace.id}))
        html = r.content.decode()
        assert r.status_code == 200
        assert 'id="hub-chat-root"' in html
        assert reverse("review:chat_send", kwargs={"workspace_id": workspace.id}) in html
        # The sidebar button that opens the chat is labelled Chat (EXE-282), not New.
        button = html[html.index("$dispatch('open-hub-chat')") :]
        button = button[: button.index("</button>")]
        assert ">Chat</span>" in button and ">New</span>" not in button
        # The old Post / Idea menu is gone.
        assert "Capture a content idea" not in html

    def test_send_stores_the_message_and_queues_it(self, owner_client, workspace, owner):
        r = _send(owner_client, workspace, page="/workspace/x/calendar/")
        assert r.status_code == 200
        assert "Sent. The agent on your Mac starts within a few seconds." in r.content.decode()
        request = WorkspaceChatRequest.objects.get(workspace=workspace)
        assert request.status == "queued" and request.created_by == owner
        assert request.page_path == "/workspace/x/calendar/"
        message = WorkspaceChatMessage.objects.get(workspace=workspace)
        assert message.role == "user" and message.body == "Move Tuesday's post to Friday"

    def test_empty_message_is_refused(self, owner_client, workspace):
        r = _send(owner_client, workspace, body="   ")
        assert r.status_code == 422
        assert not WorkspaceChatRequest.objects.exists()

    def test_live_answers_204_until_the_chat_changes_then_reloads_listings(self, owner_client, workspace, api):
        _send(owner_client, workspace)
        live = reverse("review:chat_live", kwargs={"workspace_id": workspace.id})
        token = chat.state_token(workspace)
        assert owner_client.get(live, {"since": token, "change": ""}).status_code == 204

        claimed = _claim(api)["request"]
        r = _post_json(
            api,
            f"/api/v1/review/chat/{claimed['id']}/complete",
            {"claim_token": claimed["claim_token"], "reply": "Moved it to Friday.", "changed": True},
        )
        assert r.status_code == 200, r.content

        r = owner_client.get(live, {"since": token, "change": ""})
        assert r.status_code == 200
        assert "Moved it to Friday." in r.content.decode()
        assert r["HX-Trigger"] == "hubChanged"
        # The next poll carries the new change ID and doesn't reload again.
        r = owner_client.get(live, {"since": "old", "change": chat.last_change_id(workspace)})
        assert "HX-Trigger" not in r


@pytest.mark.django_db
class TestQueue:
    def test_claim_returns_the_message_and_history_once(self, owner_client, workspace, api):
        _send(owner_client, workspace, body="What's on Thursday?")
        body = _claim(api)
        assert body["request"]["body"] == "What's on Thursday?"
        assert body["request"]["requested_by"] == "Owner"
        assert [m["body"] for m in body["history"]] == ["What's on Thursday?"]
        assert body["workspace"]["id"] == str(workspace.id)
        assert _claim(api)["request"] is None

    def test_expired_claim_is_claimed_again_and_the_old_token_is_refused(self, owner_client, workspace, api):
        _send(owner_client, workspace)
        first = _claim(api)["request"]
        WorkspaceChatRequest.objects.filter(id=first["id"]).update(
            claim_expires_at=timezone.now() - timedelta(seconds=1)
        )
        second = _claim(api)["request"]
        assert second["id"] == first["id"] and second["claim_token"] != first["claim_token"]
        r = _post_json(
            api, f"/api/v1/review/chat/{first['id']}/complete", {"claim_token": first["claim_token"], "reply": "x"}
        )
        assert r.status_code == 409

    def test_fail_says_why_in_the_chat(self, owner_client, workspace, api):
        _send(owner_client, workspace)
        claimed = _claim(api)["request"]
        r = _post_json(
            api,
            f"/api/v1/review/chat/{claimed['id']}/fail",
            {"claim_token": claimed["claim_token"], "reason": "the Mac has no Claude sign-in"},
        )
        assert r.status_code == 200
        assert WorkspaceChatRequest.objects.get(id=claimed["id"]).status == "failed"
        last = WorkspaceChatMessage.objects.filter(workspace=workspace).order_by("-created_at").first()
        assert last.role == "agent" and last.body == "I couldn't do that: the Mac has no Claude sign-in"

    def test_a_later_message_about_a_request(self, owner_client, workspace, api):
        _send(owner_client, workspace, body="Write a post on Buffett for Thursday")
        claimed = _claim(api)["request"]
        _post_json(
            api,
            f"/api/v1/review/chat/{claimed['id']}/complete",
            {"claim_token": claimed["claim_token"], "reply": "Writing it now."},
        )
        r = _post_json(
            api,
            "/api/v1/review/chat/messages",
            {"request_id": claimed["id"], "body": "The Buffett post is ready for review.", "changed": True},
        )
        assert r.status_code == 201, r.content
        assert chat.last_change_id(workspace) == r.json()["id"]

    def test_chat_routes_need_the_claim_scope(self, workspace, owner, linkedin):
        issued = _issue(workspace, owner, [linkedin], ["submit_content"])
        c = _SecureClient(HTTP_AUTHORIZATION=f"Bearer {issued.plaintext_token}")
        assert _post_json(c, "/api/v1/review/chat/claim", {}).status_code == 403
        assert c.get("/api/v1/review/chat/calendar").status_code == 403


@pytest.mark.django_db
class TestActions:
    def _request(self, owner_client, workspace, api, body="do it"):
        _send(owner_client, workspace, body=body)
        return _claim(api)["request"]["id"]

    def test_move_a_post_in_review_moves_its_planned_slot(self, owner_client, workspace, api, linkedin):
        post = _submit(api, linkedin, source_id="weekly:2026-11-30:1")
        rid = self._request(owner_client, workspace, api)
        at = (timezone.now() + timedelta(days=5)).replace(microsecond=0)
        r = _post_json(api, f"/api/v1/review/chat/posts/{post.id}/move", {"request_id": rid, "at": at.isoformat()})
        assert r.status_code == 200, r.content
        assert r.json()["outcome"].startswith("Moved to ")
        pp = post.platform_posts.get()
        assert pp.planned_at == at and pp.scheduled_at is None and pp.status == "pending_review"
        post.refresh_from_db()
        assert post.proposed_publish_at == at
        # Approval schedules it at the new slot.
        services.approve_and_schedule(post, post.author)
        pp.refresh_from_db()
        assert pp.status == "scheduled" and pp.scheduled_at == at

    def test_move_a_scheduled_post_moves_its_publish_time(self, owner_client, workspace, api, linkedin, owner):
        post, pp = _scheduled(api, linkedin, owner, source_id="weekly:2026-11-30:2")
        rid = self._request(owner_client, workspace, api)
        at = pp.scheduled_at + timedelta(days=1)
        r = _post_json(api, f"/api/v1/review/chat/posts/{post.id}/move", {"request_id": rid, "at": at.isoformat()})
        assert r.status_code == 200, r.content
        pp.refresh_from_db()
        post.refresh_from_db()
        assert pp.status == "scheduled" and pp.scheduled_at == at and pp.planned_at == at
        assert post.scheduled_at == at

    def test_move_refuses_an_earlier_minute_and_accepts_the_present_and_next_minute(
        self, owner_client, workspace, api, linkedin, owner
    ):
        post, pp = _scheduled(api, linkedin, owner, source_id="weekly:2026-11-30:3")
        rid = self._request(owner_client, workspace, api)
        url = f"/api/v1/review/chat/posts/{post.id}/move"
        past = timezone.now() - timedelta(minutes=2)
        r = _post_json(api, url, {"request_id": rid, "at": past.isoformat()})
        assert r.status_code == 422
        assert "That time has passed. Pick the present minute or a later one." in r.content.decode()
        for at in (timezone.now() + timedelta(minutes=1, seconds=5), timezone.now() + timedelta(minutes=3)):
            r = _post_json(api, url, {"request_id": rid, "at": at.isoformat()})
            assert r.status_code == 200, r.content
            pp.refresh_from_db()
            assert pp.scheduled_at == at

    def test_revise_a_scheduled_post_returns_it_to_review_and_queues_the_change(
        self, owner_client, workspace, api, linkedin, owner
    ):
        post, pp = _scheduled(api, linkedin, owner, source_id="weekly:2026-11-30:1")
        slot = pp.scheduled_at
        rid = self._request(owner_client, workspace, api)
        r = _post_json(
            api,
            f"/api/v1/review/chat/posts/{post.id}/revise",
            {"request_id": rid, "body": "Make the opening shorter."},
        )
        assert r.status_code == 200, r.content
        assert "back in review" in r.json()["note"]
        pp.refresh_from_db()
        assert pp.status == "changes_requested" and pp.scheduled_at is None and pp.planned_at == slot
        revision = RevisionRequest.objects.get(post=post)
        assert revision.status == "queued" and revision.body == "Make the opening shorter."
        assert revision.created_by == owner and revision.comment.author == owner
        # The existing Mac reviser claims it like a message typed on the item page.
        claimed = _post_json(api, "/api/v1/review/revisions/claim", {})
        assert claimed.json()["revision"]["id"] == str(revision.id)

    def test_revise_refuses_a_post_made_in_the_composer(self, owner_client, workspace, api, linkedin, owner):
        post = Post.objects.create(workspace=workspace, author=owner, caption="Hand-written")
        PlatformPost.objects.create(post=post, social_account=linkedin, status="draft")
        rid = self._request(owner_client, workspace, api)
        r = _post_json(api, f"/api/v1/review/chat/posts/{post.id}/revise", {"request_id": rid, "body": "Shorter."})
        assert r.status_code == 409
        # The owner edits a hub-made post's text in place on its page (EXE-282).
        assert "Edit its text on the post's page" in r.json()["detail"]

    def test_approve_schedules_at_the_planned_slot(self, owner_client, workspace, api, linkedin):
        post = _submit(api, linkedin, source_id="weekly:2026-11-30:2")
        planned = post.platform_posts.get().planned_at
        rid = self._request(owner_client, workspace, api, body="Approve the private credit post")
        r = _post_json(api, f"/api/v1/review/chat/posts/{post.id}/approve", {"request_id": rid})
        assert r.status_code == 200, r.content
        assert r.json()["outcomes"][0].startswith("Eliot on LinkedIn: scheduled for ")
        pp = post.platform_posts.get()
        assert pp.status == "scheduled" and pp.scheduled_at == planned

    def test_remove_unschedules_and_rejects_without_deleting(self, owner_client, workspace, api, linkedin, owner):
        post, pp = _scheduled(api, linkedin, owner, source_id="weekly:2026-11-30:3")
        rid = self._request(owner_client, workspace, api)
        r = _post_json(
            api, f"/api/v1/review/chat/posts/{post.id}/remove", {"request_id": rid, "reason": "Replaced by Buffett"}
        )
        assert r.status_code == 200, r.content
        pp.refresh_from_db()
        post.refresh_from_db()
        assert pp.status == "rejected" and pp.scheduled_at is None
        assert post.scheduled_at is None and post.proposed_publish_at is None
        assert services.board_column([pp.status]) == "rejected"

    def test_actions_run_only_for_a_recent_message_from_a_reviewer(self, owner_client, workspace, api, linkedin, owner):
        post = _submit(api, linkedin, source_id="weekly:2026-11-30:1")
        rid = self._request(owner_client, workspace, api)
        at = (timezone.now() + timedelta(days=4)).isoformat()

        WorkspaceChatRequest.objects.filter(id=rid).update(created_at=timezone.now() - timedelta(hours=13))
        r = _post_json(api, f"/api/v1/review/chat/posts/{post.id}/move", {"request_id": rid, "at": at})
        assert r.status_code == 409

        WorkspaceChatRequest.objects.filter(id=rid).update(created_at=timezone.now())
        WorkspaceMembership.objects.filter(user=owner, workspace=workspace).update(workspace_role="viewer")
        r = _post_json(api, f"/api/v1/review/chat/posts/{post.id}/move", {"request_id": rid, "at": at})
        assert r.status_code == 403
        WorkspaceMembership.objects.filter(user=owner, workspace=workspace).update(workspace_role="owner")

        r = _post_json(api, f"/api/v1/review/chat/posts/{post.id}/move", {"request_id": str(post.id), "at": at})
        assert r.status_code == 404
        assert post.platform_posts.get().planned_at != at

    def test_calendar_lists_posts_with_slots_and_what_the_key_can_change(
        self, owner_client, workspace, api, linkedin, owner
    ):
        scheduled, _ = _scheduled(api, linkedin, owner, source_id="weekly:2026-11-30:1", days=2)
        review = _submit(api, linkedin, source_id="weekly:2026-11-30:2")
        r = api.get("/api/v1/review/chat/calendar")
        assert r.status_code == 200, r.content
        body = r.json()
        by_id = {p["id"]: p for p in body["posts"]}
        assert by_id[str(scheduled.id)]["column"] == "Scheduled"
        assert by_id[str(review.id)]["column"] == "Ready for review"
        assert by_id[str(review.id)]["made_by_agent"] is True and by_id[str(review.id)]["can_act"] is True
        assert by_id[str(scheduled.id)]["slot"] is not None
        assert by_id[str(scheduled.id)]["url"].endswith(f"/create/review/items/{scheduled.id}/")
        assert body["timezone"] and body["now_local"]


@pytest.mark.django_db
class TestCalendarShowsPlannedPosts:
    def test_a_post_in_review_shows_at_its_planned_slot_and_a_rejected_one_doesnt(
        self, owner_client, workspace, api, linkedin
    ):
        review = _submit(api, linkedin, source_id="weekly:2026-11-30:1", caption="Planned post body")
        rejected = _submit(api, linkedin, source_id="weekly:2026-11-30:2", caption="Rejected post body")
        Post.objects.filter(id=review.id).update(title="Planned slot title")
        Post.objects.filter(id=rejected.id).update(title="Rejected slot title")
        rejected.platform_posts.update(status="rejected")
        slot = review.platform_posts.get().planned_at.astimezone(timezone.get_current_timezone())
        url = reverse("calendar:calendar", kwargs={"workspace_id": workspace.id})
        html = owner_client.get(url, {"view": "month", "date": slot.date().isoformat()}).content.decode()
        assert "Planned slot title" in html
        assert "Rejected slot title" not in html

    def test_dragging_a_planned_post_moves_its_slot_and_schedules_nothing(self, owner_client, workspace, api, linkedin):
        post = _submit(api, linkedin, source_id="weekly:2026-11-30:3")
        pp = post.platform_posts.get()
        new = (pp.planned_at + timedelta(days=1)).replace(microsecond=0)
        url = reverse("calendar:reschedule", kwargs={"workspace_id": workspace.id})
        r = owner_client.post(url, {"platform_post_id": str(pp.id), "new_datetime": new.isoformat()})
        assert r.status_code == 204, r.content
        pp.refresh_from_db()
        post.refresh_from_db()
        assert pp.status == "pending_review" and pp.scheduled_at is None and pp.planned_at == new
        assert post.proposed_publish_at == new and post.scheduled_at is None
