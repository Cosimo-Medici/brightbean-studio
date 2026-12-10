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
    """The prospect row's opening tag. It carries the stall values the side panel shows."""
    m = re.search(rf'<tr data-firm-id="{firm_id}"[^>]*>', html, re.S)
    assert m, f"no row for {firm_id}"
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
    def test_the_side_panel_holds_the_editor_and_a_row_has_no_form_field(self, owner_client, mac_key, workspace):
        _post(mac_key, _snapshot())
        html = owner_client.get(_page(workspace)).content.decode()
        panel = html.split('id="cc-drawer"')[1].split("</aside>")[0]
        assert "Why it stalled" in panel and "data-stall-editor" in panel
        assert '<option value="timing">Timing: asked to wait</option>' in panel
        for label in ("Budget", "Security review", "Busy with an internal event", "Pain is not urgent", "No reply"):
            assert f">{label}</option>" in panel
        assert 'name="revisit_date"' in panel and 'name="next_step"' in panel
        body = owner_client.get(_live(workspace)).content.decode()
        assert not re.search(r">\s*Save\s*<", html) and "Refresh" not in body
        table = html.split("data-control-prospects")[1].split("</table>")[0]
        assert "<input" not in table and "<select" not in table
        row = _editor(html)
        assert 'data-reason="not_stalled"' in row and 'data-has-stall="1"' in row

    def test_the_requested_value_shows_at_once_marked_as_saving(self, owner_client, mac_key, workspace):
        _post(mac_key, _snapshot())
        _save(owner_client, workspace)
        e = _editor(owner_client.get(_page(workspace)).content.decode())
        assert 'data-reason="timing"' in e
        assert 'data-revisit="2027-01-15"' in e and 'data-stall-next="Ask again"' in e
        assert 'data-note="Saving to your Mac"' in e and 'data-state="pending"' in e

    def test_an_applied_request_reads_saved_with_its_value(self, owner_client, mac_key, workspace):
        _post(mac_key, _snapshot())
        rid = _save(owner_client, workspace).json()["id"]
        _result(mac_key, rid)
        e = _editor(owner_client.get(_page(workspace)).content.decode())
        assert 'data-note="Saved"' in e and 'data-state="saved"' in e and 'data-reason="timing"' in e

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
        assert 'data-reason="timing"' in e and 'data-note="Saved"' in e

    def test_a_rejected_request_shows_the_macs_value_and_why(self, owner_client, mac_key, workspace):
        _post(mac_key, _snapshot())
        rid = _save(owner_client, workspace).json()["id"]
        _result(mac_key, rid, "rejected", "That firm is not a prospect.")
        e = _editor(owner_client.get(_page(workspace)).content.decode())
        assert 'data-reason="not_stalled"' in e
        assert "Your Mac did not save this change. That firm is not a prospect." in e and 'data-state="rejected"' in e

    def test_a_request_the_mac_has_not_picked_up_says_so(self, owner_client, mac_key, workspace):
        _post(mac_key, _snapshot())
        rid = _save(owner_client, workspace).json()["id"]
        ControlRequest.objects.filter(id=rid).update(created_at=timezone.now() - dt.timedelta(minutes=45))
        e = _editor(owner_client.get(_page(workspace)).content.decode())
        assert "Waiting for your Mac. It has not picked this up for 45 minutes." in e and 'data-state="pending"' in e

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
        assert "Stall reasons (1 of 2 stalled)" in html
        assert "data-stall-by-reason" in html and '<span class="cc-chip is-held">Budget</span> 1' in html
        assert '<span class="cc-chip is-plain">Banks</span> 1' in html
        assert "data-stall-due" in html and "Fixture Bank One" in html and "Dec 1" in html
        assert "Past" in html and "Send pricing" in html
        assert html.index("data-control-stalls") < html.index("data-control-prospects")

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
        assert "data-control-stalls" not in html, "no stalls and nothing due, so no stall detail"

    def test_prospects_without_recent_contact_are_in_the_quiet_segment(self, owner_client, mac_key, workspace):
        _post(mac_key, _snapshot())
        html = owner_client.get(_page(workspace)).content.decode()
        assert "Quiet 60+ days (1)" in html and "Active (1)" in html and "All (2)" in html
        rows = {m.group(1): m.group(0) for m in re.finditer(r'<tr data-firm-id="([^"]+)"[^>]*>', html)}
        quiet = [r for r in rows.values() if 'data-quiet="1"' in r]
        assert len(quiet) == 1 and 'data-firm="Fixture Fund Two"' in quiet[0]
        active = [r for r in rows.values() if 'data-active="1"' in r]
        assert len(active) == 1 and 'data-firm="Fixture Bank One"' in active[0]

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
