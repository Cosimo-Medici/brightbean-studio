# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""The Control center stall editor and the Mac's request routes (EXE-298, phase 2).

Runs against the real PostgreSQL test database, through the real API with real keys and the real login.
"""

from __future__ import annotations

import datetime as dt
import json
import re

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.review import control
from apps.review.models import ControlRequest

from .test_control import _live, _page, _post, _snapshot, control_key  # noqa: F401
from .test_review import (  # noqa: F401 - pytest fixtures are found by name
    _issue,
    _SecureClient,
    api,
    bluesky,
    linkedin,
    owner,
    owner_client,
    workspace,
)

REQUESTS_URL = "/api/v1/review/control/requests"


def _stall_url(workspace):
    return reverse("review:control_stall", kwargs={"workspace_id": workspace.id})


def _save(client, workspace, **fields):
    data = {"firm_id": "F-p1", "reason": "timing", "revisit_date": "2027-01-15", "next_step": "Ask again", **fields}
    return client.post(_stall_url(workspace), data)


def _result(client, request_id, status="applied", reason=""):
    return client.post(
        f"{REQUESTS_URL}/{request_id}/result",
        data=json.dumps({"status": status, "reason": reason}),
        content_type="application/json",
    )


@pytest.fixture
def mac_key(workspace, owner, linkedin):
    """The Mac's key: both control scopes and nothing else."""
    issued = _issue(workspace, owner, [linkedin], ["publish_control_snapshot", "apply_control_requests"])
    return _SecureClient(HTTP_AUTHORIZATION=f"Bearer {issued.plaintext_token}")


@pytest.fixture
def requests_only_key(workspace, owner, linkedin):
    issued = _issue(workspace, owner, [linkedin], ["apply_control_requests"])
    return _SecureClient(HTTP_AUTHORIZATION=f"Bearer {issued.plaintext_token}")


def _editor(html, firm_id="F-p1"):
    m = re.search(rf'<div class="stall-editor" data-stall-editor data-firm-id="{firm_id}">.*?</div>', html, re.S)
    assert m, f"no editor for {firm_id}"
    return m.group(0)


@pytest.mark.django_db
class TestEditorView:
    def test_it_needs_a_login(self, workspace, mac_key):
        _post(mac_key, _snapshot())
        r = Client().post(_stall_url(workspace), {"firm_id": "F-p1", "reason": "timing"})
        assert r.status_code == 302 and "/login" in r.url
        assert not ControlRequest.objects.exists()

    def test_it_needs_the_posting_permission(self, workspace, mac_key):
        _post(mac_key, _snapshot())
        viewer = User.objects.create_user(
            email="viewer@example.com", password="x", name="Viewer", tos_accepted_at=timezone.now()
        )
        OrgMembership.objects.get_or_create(
            user=viewer, organization=workspace.organization, defaults={"org_role": "member"}
        )
        WorkspaceMembership.objects.update_or_create(
            user=viewer, workspace=workspace, defaults={"workspace_role": "viewer"}
        )
        c = Client()
        c.force_login(viewer)
        assert _save(c, workspace).status_code == 403
        assert not ControlRequest.objects.exists()

    def test_it_refuses_a_post_without_the_csrf_token(self, workspace, owner, mac_key):
        _post(mac_key, _snapshot())
        c = Client(enforce_csrf_checks=True)
        c.force_login(owner)
        assert _save(c, workspace).status_code == 403
        assert not ControlRequest.objects.exists()

    def test_it_refuses_a_get(self, owner_client, workspace):
        assert owner_client.get(_stall_url(workspace)).status_code == 405

    def test_a_valid_change_is_stored_as_a_pending_request(self, owner_client, owner, workspace, mac_key):
        _post(mac_key, _snapshot())
        r = _save(owner_client, workspace)
        assert r.status_code == 200, r.content
        body = r.json()
        assert body["ok"] and body["status"] == "pending" and body["note"] == "Saving to your Mac"
        req = ControlRequest.objects.get(id=body["id"])
        assert (req.workspace_id, req.kind, req.firm_id, req.status, req.created_by_id) == (
            workspace.id,
            "stall",
            "F-p1",
            "pending",
            owner.id,
        )
        assert req.payload == {"reason": "timing", "revisit_date": "2027-01-15", "next_step": "Ask again"}

    def test_a_repeat_of_the_same_change_stores_nothing_new(self, owner_client, workspace, mac_key):
        _post(mac_key, _snapshot())
        first = _save(owner_client, workspace).json()
        second = _save(owner_client, workspace).json()
        assert first["id"] == second["id"]
        assert ControlRequest.objects.count() == 1

    def test_not_stalled_drops_the_date_and_the_text(self, owner_client, workspace, mac_key):
        _post(mac_key, _snapshot())
        r = _save(owner_client, workspace, reason="not_stalled")
        assert r.status_code == 200
        assert ControlRequest.objects.get().payload == {
            "reason": "not_stalled",
            "revisit_date": None,
            "next_step": None,
        }

    @pytest.mark.parametrize(
        ("change", "message", "status"),
        [
            ({"reason": "because"}, "Pick a reason from the list.", 422),
            ({"reason": ""}, "Pick a reason from the list.", 422),
            ({"revisit_date": "2027-13-45"}, "The revisit date must be a real date.", 422),
            ({"revisit_date": "next week"}, "The revisit date must be a real date.", 422),
            ({"revisit_date": "20270115"}, "The revisit date must be a real date.", 422),
            ({"next_step": "x" * 301}, "The limit is 300.", 422),
            ({"firm_id": "F-not-a-prospect"}, "not in the prospect list", 404),
            ({"firm_id": ""}, "not in the prospect list", 404),
        ],
    )
    def test_a_bad_change_is_refused_with_a_plain_message(
        self, owner_client, workspace, mac_key, change, message, status
    ):
        _post(mac_key, _snapshot())
        r = _save(owner_client, workspace, **change)
        assert r.status_code == status, r.content
        assert not r.json()["ok"] and message in r.json()["error"]
        assert not ControlRequest.objects.exists()

    def test_no_snapshot_means_no_prospect_to_change(self, owner_client, workspace):
        assert _save(owner_client, workspace).status_code == 404
        assert not ControlRequest.objects.exists()

    def test_the_workspace_holds_at_most_200_waiting_changes(self, owner_client, workspace, mac_key, monkeypatch):
        _post(mac_key, _snapshot())
        monkeypatch.setattr(control, "MAX_PENDING", 2)
        assert _save(owner_client, workspace, next_step="one").status_code == 200
        assert _save(owner_client, workspace, next_step="two").status_code == 200
        assert _save(owner_client, workspace, next_step="three").status_code == 429


@pytest.mark.django_db
class TestRequestsApi:
    def test_no_key_is_401(self, workspace):
        assert _SecureClient().get(REQUESTS_URL).status_code == 401
        assert _result(_SecureClient(), "00000000-0000-4000-8000-000000000000").status_code == 401

    def test_the_snapshot_scope_alone_cannot_read_or_answer_requests(self, control_key, workspace):
        assert control_key.get(REQUESTS_URL).status_code == 403
        assert _result(control_key, "00000000-0000-4000-8000-000000000000").status_code == 403

    def test_the_other_scopes_cannot_read_or_answer_requests(self, api, workspace):
        assert api.get(REQUESTS_URL).status_code == 403
        assert _result(api, "00000000-0000-4000-8000-000000000000").status_code == 403

    def test_the_request_scope_alone_cannot_post_a_snapshot(self, requests_only_key, workspace):
        assert _post(requests_only_key, _snapshot()).status_code == 403

    def test_two_control_scopes_open_nothing_else(self, mac_key, workspace):
        for path in ("/ideas", "/rules", "/tweets", "/chat/calendar", "/essays"):
            assert mac_key.get(f"/api/v1/review{path}").status_code == 403, path
        assert mac_key.post("/api/v1/review/jobs/claim", data="{}", content_type="application/json").status_code == 403
        assert (
            mac_key.post("/api/v1/review/tweets/claim", data="{}", content_type="application/json").status_code == 403
        )

    def test_the_mac_lists_pending_requests_oldest_first(self, owner_client, mac_key, workspace):
        _post(mac_key, _snapshot())
        a = _save(owner_client, workspace, next_step="first").json()["id"]
        b = _save(owner_client, workspace, firm_id="F-p2", reason="budget", revisit_date="", next_step="").json()["id"]
        got = mac_key.get(REQUESTS_URL).json()["requests"]
        assert [g["id"] for g in got] == [a, b]
        assert got[0]["kind"] == "stall" and got[0]["firm_id"] == "F-p1"
        assert got[1]["payload"] == {"reason": "budget", "revisit_date": None, "next_step": None}
        assert set(got[0]) == {"id", "kind", "firm_id", "payload", "created_at"}

    def test_the_request_lifecycle(self, owner_client, mac_key, workspace):
        _post(mac_key, _snapshot())
        rid = _save(owner_client, workspace).json()["id"]
        r = _result(mac_key, rid)
        assert r.status_code == 200 and r.json() == {"id": rid, "status": "applied"}
        req = ControlRequest.objects.get(id=rid)
        assert req.status == "applied" and req.applied_at is not None and req.error == ""
        assert mac_key.get(REQUESTS_URL).json()["requests"] == []
        assert _result(mac_key, rid).status_code == 409, "an answered request takes no second answer"

    def test_a_rejected_request_keeps_its_reason(self, owner_client, mac_key, workspace):
        _post(mac_key, _snapshot())
        rid = _save(owner_client, workspace).json()["id"]
        assert _result(mac_key, rid, "rejected", "That firm is not a prospect.").status_code == 200
        req = ControlRequest.objects.get(id=rid)
        assert (req.status, req.error) == ("rejected", "That firm is not a prospect.")

    def test_a_bad_answer_is_refused(self, owner_client, mac_key, workspace):
        _post(mac_key, _snapshot())
        rid = _save(owner_client, workspace).json()["id"]
        assert _result(mac_key, rid, "rejected", "").status_code == 422
        assert _result(mac_key, rid, "done").status_code == 422
        assert _result(mac_key, "00000000-0000-4000-8000-000000000000").status_code == 404
        assert ControlRequest.objects.get(id=rid).status == "pending"


@pytest.mark.django_db
class TestPageShowsTheEditor:
    def test_every_prospect_row_has_an_editor_and_no_button(self, owner_client, mac_key, workspace):
        _post(mac_key, _snapshot())
        html = owner_client.get(_page(workspace)).content.decode()
        assert "Why it stalled" in html and "data-stall-editor" in html
        e = _editor(html)
        assert '<option value="timing">Timing: asked to wait</option>' in e
        assert '<option value="not_stalled" selected>Not stalled</option>' in e
        for label in (
            "Budget",
            "Security review",
            "Busy with an internal event",
            "Pain is not urgent",
            "No reply",
        ):
            assert f">{label}</option>" in e
        assert "<button" not in html.split('data-control-section="prospects"')[1].split("</section>")[0]
        body = owner_client.get(_live(workspace)).content.decode()
        assert not re.search(r">\s*Save\s*<", html) and "Refresh" not in body and "<button" not in body

    def test_the_requested_value_shows_at_once_marked_as_saving(self, owner_client, mac_key, workspace):
        _post(mac_key, _snapshot())
        _save(owner_client, workspace)
        e = _editor(owner_client.get(_page(workspace)).content.decode())
        assert '<option value="timing" selected>' in e
        assert 'value="2027-01-15"' in e and 'value="Ask again"' in e
        assert "Saving to your Mac" in e and "is-pending" in e

    def test_an_applied_request_reads_saved_with_its_value(self, owner_client, mac_key, workspace):
        _post(mac_key, _snapshot())
        rid = _save(owner_client, workspace).json()["id"]
        _result(mac_key, rid)
        e = _editor(owner_client.get(_page(workspace)).content.decode())
        assert "Saved" in e and "is-saved" in e and '<option value="timing" selected>' in e
        assert "Saving to your Mac" not in e

    def test_a_newer_snapshot_carries_the_value_and_the_row_still_reads_saved(self, owner_client, mac_key, workspace):
        _post(mac_key, _snapshot())
        rid = _save(owner_client, workspace).json()["id"]
        _result(mac_key, rid)
        stall = {
            "reason": "timing",
            "reasonLabel": "Timing: asked to wait",
            "revisitDate": "2027-01-15",
            "nextStep": "Ask again",
            "updatedAt": "x",
        }
        snap = _snapshot()
        snap["prospects"]["rows"][0]["stall"] = stall
        _post(mac_key, snap)
        e = _editor(owner_client.get(_page(workspace)).content.decode())
        assert '<option value="timing" selected>' in e and "Saved" in e

    def test_a_rejected_request_shows_the_macs_value_and_why(self, owner_client, mac_key, workspace):
        _post(mac_key, _snapshot())
        rid = _save(owner_client, workspace).json()["id"]
        _result(mac_key, rid, "rejected", "That firm is not a prospect.")
        e = _editor(owner_client.get(_page(workspace)).content.decode())
        assert '<option value="not_stalled" selected>' in e
        assert "Your Mac did not save this change. That firm is not a prospect." in e and "is-rejected" in e

    def test_a_request_the_mac_has_not_picked_up_says_so(self, owner_client, mac_key, workspace):
        _post(mac_key, _snapshot())
        rid = _save(owner_client, workspace).json()["id"]
        ControlRequest.objects.filter(id=rid).update(created_at=timezone.now() - dt.timedelta(minutes=45))
        e = _editor(owner_client.get(_page(workspace)).content.decode())
        assert "Waiting for your Mac. It has not picked this up for 45 minutes." in e

    def test_the_summary_counts_stalls_by_reason_and_buyer_type_and_lists_revisits(
        self, owner_client, mac_key, workspace
    ):
        snap = _snapshot()
        stall = {
            "reason": "budget",
            "reasonLabel": "Budget",
            "revisitDate": "2026-12-20",
            "nextStep": "Send pricing",
            "updatedAt": "x",
        }
        snap["prospects"]["rows"][0]["stall"] = stall
        snap["prospects"]["stallSummary"] = {
            "stalledCount": 1,
            "prospectCount": 2,
            "byReason": [{"reason": "budget", "label": "Budget", "count": 1}],
            "byBuyerType": [{"buyerType": "Banks", "count": 1}],
            "dueToRevisit": [
                {
                    "firmId": "F-p1",
                    "firm": "Fixture Bank One",
                    "reason": "budget",
                    "reasonLabel": "Budget",
                    "revisitDate": "2026-12-01",
                    "nextStep": "Send pricing",
                    "overdue": True,
                }
            ],
            "revisitWindowDays": 14,
        }
        _post(mac_key, snap)
        html = owner_client.get(_page(workspace)).content.decode()
        assert (
            html.index("Why prospects stall")
            < html.index("Fixture Bank One")
            < html.index('data-control-section="prospects"')
        )
        assert "1 of 2 prospects marked as stalled" in html
        assert "data-stall-by-reason" in html and '<td>Budget</td><td class="num">1</td>' in html
        assert '<td>Banks</td><td class="num">1</td>' in html
        assert "Due to revisit" in html and "Dec 1" in html and "Past" in html and "Send pricing" in html

    def test_an_empty_summary_says_so(self, owner_client, mac_key, workspace):
        snap = _snapshot()
        snap["prospects"]["stallSummary"] = {
            "stalledCount": 0,
            "prospectCount": 2,
            "byReason": [],
            "byBuyerType": [],
            "dueToRevisit": [],
            "revisitWindowDays": 14,
        }
        _post(mac_key, snap)
        html = owner_client.get(_page(workspace)).content.decode()
        assert (
            "No prospect is marked as stalled" in html
            and "No stalled prospect has a revisit date in the next 14 days." in html
        )

    def test_prospects_without_recent_contact_sit_in_a_collapsed_group(self, owner_client, mac_key, workspace):
        _post(mac_key, _snapshot())
        html = owner_client.get(_page(workspace)).content.decode()
        assert "<details" in html and "<details open" not in html
        assert "No contact in 60 days" in html and "(1)" in html
        group = html.split("data-idle-group")[1]
        assert "Fixture Fund Two" in group and "Fixture Bank One" not in group
        assert html.index("Fixture Bank One", html.index('data-control-section="prospects"')) < html.index(
            "data-idle-group"
        )

    def test_the_page_names_no_acronym_or_firm_id_in_its_words(self, owner_client, mac_key, workspace):
        _post(mac_key, _snapshot())
        html = owner_client.get(_page(workspace)).content.decode()
        text = re.sub(r"<script.*?</script>|<style.*?</style>|<[^>]+>", " ", html, flags=re.S)
        assert "F-p1" not in text
        assert html.count("<script") == html.count("<script nonce=") + html.count("<script src=")


@pytest.mark.django_db
class TestLiveToken:
    def test_the_token_changes_when_a_request_is_stored_and_when_it_is_answered(self, owner_client, mac_key, workspace):
        _post(mac_key, _snapshot())
        t0 = control.state_token(workspace)
        rid = _save(owner_client, workspace).json()["id"]
        t1 = control.state_token(workspace)
        assert t1 != t0
        assert owner_client.get(_live(workspace), {"since": t0}).status_code == 200
        assert owner_client.get(_live(workspace), {"since": t1}).status_code == 204
        _result(mac_key, rid)
        t2 = control.state_token(workspace)
        assert t2 not in (t0, t1)
        assert owner_client.get(_live(workspace), {"since": t1}).status_code == 200

    def test_the_token_changes_when_a_pending_request_turns_old(self, owner_client, mac_key, workspace):
        _post(mac_key, _snapshot())
        _save(owner_client, workspace)
        now = timezone.now()
        assert control.state_token(workspace, now=now) != control.state_token(
            workspace, now=now + dt.timedelta(minutes=30)
        )
