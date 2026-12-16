# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""The Control center goal target control and the test loop (EXE-298, phase 3).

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


def _html(client, workspace):
    return client.get(_page(workspace)).content.decode()


def _goal_url(workspace):
    return reverse("review:control_goal_target", kwargs={"workspace_id": workspace.id})


def _test_url(workspace):
    return reverse("review:control_test", kwargs={"workspace_id": workspace.id})


def _change(client, workspace, **fields):
    data = {"goal_key": "g-behind", "measure": "calls", "min": "30", "max": "60", **fields}
    return client.post(_goal_url(workspace), data)


def _press(client, workspace, action, key="test-1", **extra):
    return client.post(_test_url(workspace), {"test_key": key, "action": action, **extra})


def _result(client, request_id, status="applied", reason=""):
    return client.post(
        f"{REQUESTS_URL}/{request_id}/result",
        data=json.dumps({"status": status, "reason": reason}),
        content_type="application/json",
    )


@pytest.fixture
def mac_key(workspace, owner, linkedin):
    issued = _issue(workspace, owner, [linkedin], ["publish_control_snapshot", "apply_control_requests"])
    return _SecureClient(HTTP_AUTHORIZATION=f"Bearer {issued.plaintext_token}")


def _measure(mid="calls", label="Calls", **over):
    return {
        "id": mid,
        "label": label,
        "target": "25 to 50 calls each month",
        "unit": "calls",
        "targetMin": 25,
        "targetMax": 50,
        "editable": ["min", "max"],
        "current": "2 calls",
        "onPace": "8 calls",
        "gap": "Behind pace by 6 calls.",
        "state": "behind",
        "reason": None,
        "earlier": None,
        **over,
    }


def _test(key="test-1", status="proposed", **over):
    base = {
        "key": key,
        "title": "Shorter first email",
        "hypothesis": "A shorter first email raises the reply rate.",
        "evidence": "The reply rate is 1.2%. Shorter emails replied more in the last test.",
        "change": "First emails to banks drop to four sentences.",
        "goal": "Hold 25 calls a month",
        "audience": "Banks",
        "status": status,
        "outcome": None,
        "decidedOn": None,
        "days": 14,
        "windowStart": None,
        "windowEnd": None,
        "daysLeft": None,
        "ended": False,
        "decidingNumber": "Reply rate",
        "direction": "atLeast",
        "unit": "percent",
        "baseline": {"value": 1.2, "text": "1.2%"},
        "win": {"value": 2, "text": "at least 2%"},
        "comparison": "Baseline 1.2%. A win is at least 2%.",
        "current": {"value": 1.2, "text": "1.2%", "reason": None},
        "managerDoes": "Reports the reply rate each Monday and changes nothing else.",
        "recommendation": None,
        "stoppedEarly": False,
    }
    return {**base, **over}


def _running(**over):
    base = {
        "status": "running",
        "windowStart": "2026-12-09",
        "windowEnd": "2026-12-23",
        "daysLeft": 10,
        "current": {"value": 1.6, "text": "1.6%", "reason": None},
        "recommendation": {"action": "drop", "text": "Drop. The number reached 1.6%, which misses the value."},
    }
    return _test(**{**base, **over})


def _with(goals=None, tests=None, **tests_over):
    snap = _snapshot()
    if goals is not None:
        snap["goals"]["items"][0].update(goals)
    snap["tests"] = {"experiments": [], "decisions": [], "proposed": None, "running": None, "finished": []}
    snap["tests"].update(tests or {})
    snap["tests"].update(tests_over)
    return snap


def _goal_snapshot(**goal):
    return _with(goals={"measures": [_measure()], **goal})


@pytest.fixture
def viewer_client(workspace):
    viewer = User.objects.create_user(
        email="viewer3@example.com", password="x", name="Viewer", tos_accepted_at=timezone.now()
    )
    OrgMembership.objects.get_or_create(
        user=viewer, organization=workspace.organization, defaults={"org_role": "member"}
    )
    WorkspaceMembership.objects.update_or_create(
        user=viewer, workspace=workspace, defaults={"workspace_role": "viewer"}
    )
    c = Client()
    c.force_login(viewer)
    return c


@pytest.mark.django_db
class TestGoalTargetAccess:
    def test_it_needs_a_login(self, workspace, mac_key):
        _post(mac_key, _goal_snapshot())
        r = Client().post(_goal_url(workspace), {"goal_key": "g-behind", "measure": "calls", "min": "30"})
        assert r.status_code == 302 and "/login" in r.url
        assert not ControlRequest.objects.exists()

    def test_it_needs_the_posting_permission(self, workspace, mac_key, viewer_client):
        _post(mac_key, _goal_snapshot())
        assert _change(viewer_client, workspace).status_code == 403
        assert not ControlRequest.objects.exists()

    def test_it_refuses_a_post_without_the_csrf_token(self, workspace, owner, mac_key):
        _post(mac_key, _goal_snapshot())
        c = Client(enforce_csrf_checks=True)
        c.force_login(owner)
        assert _change(c, workspace).status_code == 403
        assert not ControlRequest.objects.exists()

    def test_it_refuses_a_get(self, owner_client, workspace):
        assert owner_client.get(_goal_url(workspace)).status_code == 405


@pytest.mark.django_db
class TestGoalTarget:
    def test_a_valid_change_is_stored_as_a_pending_request(self, owner_client, owner, workspace, mac_key):
        _post(mac_key, _goal_snapshot())
        r = _change(owner_client, workspace)
        assert r.status_code == 200, r.content
        body = r.json()
        assert body["ok"] and body["status"] == "pending" and body["note"] == "Saving to your Mac"
        req = ControlRequest.objects.get(id=body["id"])
        assert (req.workspace_id, req.kind, req.firm_id, req.status, req.created_by_id) == (
            workspace.id,
            "goal_target",
            "g-behind",
            "pending",
            owner.id,
        )
        assert req.payload == {"changes": [{"measure": "calls", "min": 30, "max": 60}]}

    def test_only_a_field_that_differs_is_sent_and_a_repeat_stores_nothing_new(self, owner_client, workspace, mac_key):
        _post(mac_key, _goal_snapshot())
        _change(owner_client, workspace, max="50")
        assert ControlRequest.objects.get().payload == {"changes": [{"measure": "calls", "min": 30}]}
        again = _change(owner_client, workspace, max="50").json()
        assert again["status"] == "unchanged" and again["id"] is None
        assert ControlRequest.objects.count() == 1

    def test_the_same_value_as_the_target_stores_nothing(self, owner_client, workspace, mac_key):
        _post(mac_key, _goal_snapshot())
        r = _change(owner_client, workspace, min="25", max="50")
        assert r.status_code == 200
        assert r.json() == {"ok": True, "id": None, "status": "unchanged", "note": "No change"}
        assert not ControlRequest.objects.exists()

    def test_a_pending_change_counts_as_the_current_target(self, owner_client, workspace, mac_key):
        """Going back to the snapshot's value after a pending change must store a request that reverses it."""
        _post(mac_key, _goal_snapshot())
        _change(owner_client, workspace, max="50")
        back = _change(owner_client, workspace, min="25", max="50").json()
        assert back["status"] == "pending" and back["id"]
        assert ControlRequest.objects.count() == 2
        assert ControlRequest.objects.get(id=back["id"]).payload == {"changes": [{"measure": "calls", "min": 25}]}

    def test_a_text_number_with_a_thousands_comma_is_accepted(self, owner_client, workspace, mac_key):
        _post(mac_key, _goal_snapshot(measures=[_measure(targetMin=1450, targetMax=None, editable=["min"])]))
        assert _change(owner_client, workspace, min="1,500").status_code == 200
        assert ControlRequest.objects.get().payload == {"changes": [{"measure": "calls", "min": 1500}]}

    @pytest.mark.parametrize(
        ("change", "message", "status"),
        [
            ({"min": "abc"}, "must be a plain number", 422),
            ({"min": "1e9"}, "must be a plain number", 422),
            ({"min": "Infinity"}, "must be a plain number", 422),
            ({"min": ""}, "needs a number", 422),
            ({"min": "-5"}, "cannot be negative", 422),
            ({"min": "0"}, "cannot be zero", 422),
            ({"min": "5000000"}, "larger than any real target", 422),
            ({"min": "2.5"}, "must be a whole number", 422),
            ({"min": "70"}, "cannot be above its maximum", 422),
            ({"max": "20"}, "cannot be above its maximum", 422),
            ({"goal_key": "g-nope"}, "not on this page", 404),
            ({"measure": "nope"}, "not on this page", 404),
            ({"goal_key": ""}, "not on this page", 404),
        ],
    )
    def test_a_bad_change_is_refused_with_a_plain_reason(
        self, owner_client, workspace, mac_key, change, message, status
    ):
        _post(mac_key, _goal_snapshot())
        r = _change(owner_client, workspace, **change)
        assert r.status_code == status, r.content
        assert not r.json()["ok"] and message in r.json()["error"]
        assert not ControlRequest.objects.exists()

    def test_a_percent_cannot_pass_100(self, owner_client, workspace, mac_key):
        m = _measure(mid="share", label="Share", unit="percent", targetMin=100, targetMax=None, editable=["min"])
        _post(mac_key, _goal_snapshot(measures=[m]))
        r = _change(owner_client, workspace, measure="share", min="150")
        assert r.status_code == 422 and "cannot pass 100" in r.json()["error"]
        assert _change(owner_client, workspace, measure="share", min="95.5").status_code == 200

    def test_a_limit_that_must_stay_under_changes_its_maximum_only_and_can_be_zero(
        self, owner_client, workspace, mac_key
    ):
        m = _measure(mid="spam", label="Spam", unit="percent", targetMin=0, targetMax=0.1, editable=["max"])
        _post(mac_key, _goal_snapshot(measures=[m]))
        r = _change(owner_client, workspace, measure="spam", min="1", max="0.05")
        assert r.status_code == 200, r.content
        assert ControlRequest.objects.get().payload == {"changes": [{"measure": "spam", "max": 0.05}]}
        assert _change(owner_client, workspace, measure="spam", max="0").status_code == 200

    def test_a_measure_the_snapshot_marks_as_fixed_cannot_change(self, owner_client, workspace, mac_key):
        _post(mac_key, _goal_snapshot(measures=[_measure(editable=[])]))
        assert _change(owner_client, workspace).status_code == 404

    def test_no_snapshot_means_no_goal_to_change(self, owner_client, workspace):
        assert _change(owner_client, workspace).status_code == 404

    def test_the_workspace_holds_at_most_200_waiting_changes(self, owner_client, workspace, mac_key, monkeypatch):
        _post(mac_key, _goal_snapshot())
        monkeypatch.setattr(control, "MAX_PENDING", 2)
        assert _change(owner_client, workspace, min="31", max="50").status_code == 200
        assert _change(owner_client, workspace, min="32", max="50").status_code == 200
        assert _change(owner_client, workspace, min="33", max="50").status_code == 429


@pytest.mark.django_db
class TestGoalTargetPage:
    def test_each_goal_has_a_pencil_that_opens_the_target_field_and_no_save_button(
        self, owner_client, workspace, mac_key
    ):
        _post(mac_key, _goal_snapshot())
        html = _html(owner_client, workspace)
        m = re.search(r'<li class="cc-goal-item" data-goal="g-behind" data-goal-editor data-goal-key="g-behind">.*?</li>', html, re.S)
        assert m, "no editor on the behind goal"
        editor = m.group(0)
        assert 'name="min" value="25"' in editor and 'name="max" value="50"' in editor
        assert "calls" in editor and "data-edit-target" in editor and 'aria-label="Change target for' in editor
        assert "<tgt" not in editor and not re.search(r">\s*Save\s*<", editor)
        assert 'class="cc-tgt-edit" hidden' in editor, "the field stays hidden until the pencil is pressed"
        assert 'data-goal-url="' in html and 'role="status"' in editor

    def test_a_goal_with_one_measure_has_the_pencil_beside_the_target_on_the_collapsed_row(
        self, owner_client, workspace, mac_key
    ):
        _post(mac_key, _goal_snapshot())
        html = _html(owner_client, workspace)
        item = re.search(r'<li class="cc-goal-item" data-goal="g-behind".*?</li>', html, re.S).group(0)
        row, detail = item.split("</summary>", 1)
        assert row.count("data-edit-target") == 1 and 'name="min"' in row and 'name="max"' in row
        assert "data-goal-status" in row, "the saved note shows on the collapsed row"
        assert "data-edit-target" not in detail and "<input" not in detail, "the opened row shows the target as text"
        assert detail.count("data-goal-status") == 0
        assert "data-goal-target>25 to 50<" in detail

    def test_a_goal_with_several_measures_keeps_the_pencil_in_the_opened_rows(self, owner_client, workspace, mac_key):
        _post(
            mac_key,
            _goal_snapshot(
                measures=[
                    _measure(),
                    _measure(mid="firms", label="Distinct firms", unit="firms", targetMin=10, targetMax=None, editable=["min"]),
                ]
            ),
        )
        html = _html(owner_client, workspace)
        item = re.search(r'<li class="cc-goal-item" data-goal="g-behind".*?</li>', html, re.S).group(0)
        row, detail = item.split("</summary>", 1)
        assert "data-edit-target" not in row and "<input" not in row
        assert detail.count("data-edit-target") == 2 and detail.count("data-goal-status") == 1

    def test_a_goal_that_is_not_behind_has_the_control_too(self, owner_client, workspace, mac_key):
        snap = _goal_snapshot()
        snap["goals"]["items"][2]["measures"] = [
            _measure(mid="bounce", label="Bounce rate", unit="percent", targetMin=0, targetMax=2.7, editable=["max"])
        ]
        _post(mac_key, snap)
        html = _html(owner_client, workspace)
        assert 'data-goal-key="g-ok"' in html
        assert re.search(r'data-goal-key="g-ok">.*?name="max" value="2.7"', html, re.S)

    def test_a_goal_with_no_editable_measure_shows_no_control(self, owner_client, workspace, mac_key):
        _post(mac_key, _goal_snapshot())
        assert 'data-goal-key="g-unknown"' not in _html(owner_client, workspace)

    def test_the_requested_target_shows_at_once_marked_as_saving(self, owner_client, workspace, mac_key):
        _post(mac_key, _goal_snapshot())
        _change(owner_client, workspace)
        html = _html(owner_client, workspace)
        assert 'name="min" value="30"' in html and 'name="max" value="60"' in html
        assert "Saving to your Mac" in html

    def test_an_applied_request_reads_saved_until_a_newer_snapshot_carries_it(self, owner_client, workspace, mac_key):
        _post(mac_key, _goal_snapshot())
        rid = _change(owner_client, workspace).json()["id"]
        _result(mac_key, rid)
        html = _html(owner_client, workspace)
        assert 'name="min" value="30"' in html and ">Saved<" in html
        # The Mac posts a snapshot built after the apply. It carries the new target and the earlier one.
        later = _goal_snapshot(
            measures=[
                _measure(
                    targetMin=30,
                    targetMax=60,
                    target="30 to 60 calls each month",
                    earlier={"text": "25 to 50 calls each month", "changedOn": "2026-12-09"},
                )
            ]
        )
        later["asOf"] = (timezone.now() + dt.timedelta(minutes=1)).isoformat()
        _post(mac_key, later)
        html = _html(owner_client, workspace)
        assert 'name="min" value="30"' in html
        assert "Earlier target: 25 to 50 calls each month. Changed Dec 9." in html

    def test_a_rejected_request_shows_the_macs_value_and_why(self, owner_client, workspace, mac_key):
        _post(mac_key, _goal_snapshot())
        rid = _change(owner_client, workspace).json()["id"]
        _result(mac_key, rid, "rejected", "That goal is retired, so its target cannot change.")
        html = _html(owner_client, workspace)
        assert 'name="min" value="25"' in html
        assert "Your Mac did not save this change. That goal is retired" in html

    def test_the_page_shows_no_earlier_target_before_a_change(self, owner_client, workspace, mac_key):
        _post(mac_key, _goal_snapshot())
        assert "Earlier target" not in _html(owner_client, workspace)


def _row(html, mark):
    m = re.search(rf'<div class="cc-test" data-test="{mark}".*?</details>\s*</div>', html, re.S)
    assert m, f"no test card for {mark}"
    return m.group(0)


@pytest.mark.django_db
class TestTestAccess:
    def test_it_needs_a_login(self, workspace, mac_key):
        _post(mac_key, _with(proposed=_test()))
        r = Client().post(_test_url(workspace), {"test_key": "test-1", "action": "approve"})
        assert r.status_code == 302 and "/login" in r.url
        assert not ControlRequest.objects.exists()

    def test_it_needs_the_posting_permission(self, workspace, mac_key, viewer_client):
        _post(mac_key, _with(proposed=_test()))
        assert _press(viewer_client, workspace, "approve").status_code == 403
        assert not ControlRequest.objects.exists()

    def test_it_refuses_a_post_without_the_csrf_token(self, workspace, owner, mac_key):
        _post(mac_key, _with(proposed=_test()))
        c = Client(enforce_csrf_checks=True)
        c.force_login(owner)
        assert _press(c, workspace, "approve").status_code == 403
        assert not ControlRequest.objects.exists()

    def test_it_refuses_a_get(self, owner_client, workspace):
        assert owner_client.get(_test_url(workspace)).status_code == 405


@pytest.mark.django_db
class TestTestButtons:
    def test_approve_stores_a_pending_request_for_the_proposed_test(self, owner_client, owner, workspace, mac_key):
        _post(mac_key, _with(proposed=_test()))
        r = _press(owner_client, workspace, "approve")
        assert r.status_code == 200, r.content
        req = ControlRequest.objects.get(id=r.json()["id"])
        assert (req.workspace_id, req.kind, req.firm_id, req.status, req.payload, req.created_by_id) == (
            workspace.id,
            "test_approve",
            "test-1",
            "pending",
            {},
            owner.id,
        )

    def test_drop_works_on_the_proposed_test(self, owner_client, workspace, mac_key):
        _post(mac_key, _with(proposed=_test()))
        assert _press(owner_client, workspace, "drop").status_code == 200
        assert ControlRequest.objects.get().kind == "test_drop"

    @pytest.mark.parametrize(
        ("snapshot_tests", "action", "message", "status"),
        [
            ({"proposed": _test()}, "keep", "can be kept when it reaches its end date", 422),
            ({"proposed": _test()}, "launch", "Pick Approve, Drop, or Keep", 422),
            ({"running": _running()}, "approve", "Only a proposed test can be approved", 422),
            ({"running": _running()}, "keep", "can be kept when it reaches its end date", 422),
            ({"finished": [_test(status="finished", outcome="kept")]}, "drop", "can be dropped while it is proposed or running", 422),
            ({"proposed": _test(key="other")}, "approve", "not on this page", 404),
            (
                {"finished": [_test(status="finished", outcome="kept")]},
                "approve",
                "Only a proposed test can be approved",
                422,
            ),
            ({}, "approve", "not on this page", 404),
        ],
    )
    def test_a_press_that_does_not_fit_the_test_is_refused(
        self, owner_client, workspace, mac_key, snapshot_tests, action, message, status
    ):
        _post(mac_key, _with(**snapshot_tests))
        r = _press(owner_client, workspace, action)
        assert r.status_code == status, r.content
        assert message in r.json()["error"]
        assert not ControlRequest.objects.exists()

    def test_keep_and_drop_work_once_the_running_test_has_ended(self, owner_client, workspace, mac_key):
        _post(mac_key, _with(running=_running(ended=True, daysLeft=0)))
        assert _press(owner_client, workspace, "keep").status_code == 200
        assert ControlRequest.objects.get().kind == "test_keep"
        assert _press(owner_client, workspace, "drop").status_code == 409, "a press for another action waits"

    def test_a_second_press_for_the_same_action_returns_the_waiting_request(self, owner_client, workspace, mac_key):
        _post(mac_key, _with(proposed=_test()))
        first = _press(owner_client, workspace, "approve").json()
        again = _press(owner_client, workspace, "approve").json()
        assert first["id"] == again["id"] and ControlRequest.objects.count() == 1
        other = _press(owner_client, workspace, "drop")
        assert other.status_code == 409 and "already waiting for your Mac" in other.json()["error"]

    def test_the_workspace_holds_at_most_200_waiting_changes(self, owner_client, workspace, mac_key, monkeypatch):
        _post(mac_key, _with(proposed=_test()))
        monkeypatch.setattr(control, "MAX_PENDING", 0)
        assert _press(owner_client, workspace, "approve").status_code == 429


@pytest.mark.django_db
class TestTestsPage:
    def test_with_no_test_the_page_says_so_and_has_no_button(self, owner_client, workspace, mac_key):
        _post(mac_key, _with())
        html = _html(owner_client, workspace)
        assert "No test proposed" in html and "data-control-no-test" in html
        assert 'data-test-action="' not in owner_client.get(_live(workspace)).content.decode()

    def test_the_proposed_test_shows_its_record_and_approve_and_drop_with_a_line_each(
        self, owner_client, workspace, mac_key
    ):
        _post(mac_key, _with(proposed=_test()))
        html = _html(owner_client, workspace)
        card = _row(html, "test-1")
        for text in (
            "Shorter first email",
            "A shorter first email raises the reply rate.",
            "The reply rate is 1.2%. Shorter emails replied more in the last test.",
            "First emails to banks drop to four sentences.",
            "Reply rate",
            "1.2%",
            "at least 2%",
            "14 days from approval",
            "Reports the reply rate each Monday",
            "Hold 25 calls a month",
        ):
            assert text in card, text
        assert 'data-test-action="approve"' in card and 'data-test-action="drop"' in card
        assert 'data-test-action="keep"' not in card
        assert "Starts the test today and runs it for 14 days." in card and "sends nothing" in card
        assert "Ends this proposal and no test runs. It sends nothing." in card
        assert "Proposed" in html and "Running" not in html.split('data-control-section="tests"')[1].split("</section>")[0]

    def test_a_press_hides_the_buttons_and_reads_saving_to_your_mac(self, owner_client, workspace, mac_key):
        _post(mac_key, _with(proposed=_test()))
        _press(owner_client, workspace, "approve")
        card = _row(_html(owner_client, workspace), "test-1")
        assert "<button" not in card and "Saving to your Mac" in card

    def test_an_applied_press_waits_for_the_next_snapshot_before_the_buttons_change(
        self, owner_client, workspace, mac_key
    ):
        _post(mac_key, _with(proposed=_test()))
        rid = _press(owner_client, workspace, "approve").json()["id"]
        _result(mac_key, rid)
        card = _row(_html(owner_client, workspace), "test-1")
        assert "<button" not in card and "Saved. This page shows the new state" in card
        running = _with(running=_running())
        running["asOf"] = (timezone.now() + dt.timedelta(minutes=1)).isoformat()
        _post(mac_key, running)
        html = _html(owner_client, workspace)
        tests = html.split('data-control-section="tests"')[1].split("</section>")[0]
        assert 'data-test-status="running"' in html and "Proposed" not in tests

    def test_a_rejected_press_shows_the_reason_and_keeps_the_buttons(self, owner_client, workspace, mac_key):
        _post(mac_key, _with(proposed=_test()))
        rid = _press(owner_client, workspace, "approve").json()["id"]
        _result(mac_key, rid, "rejected", "Another test is already running. At most one test is running at a time.")
        card = _row(_html(owner_client, workspace), "test-1")
        assert "Another test is already running" in card and 'data-test-action="approve"' in card

    def test_the_running_test_shows_days_left_and_the_number_against_its_baseline_and_no_button(
        self, owner_client, workspace, mac_key
    ):
        _post(mac_key, _with(running=_running()))
        html = _html(owner_client, workspace)
        card = _row(html, "test-1")
        assert "10 days left" in card
        assert "Dec 9 to Dec 23" in card and 'role="progressbar"' in card and "cc-b-target" in card
        assert "1.6%" in card and "1.2%" in card and "data-test-baseline>1.2%" in card
        assert 'data-test-action="approve"' not in card and 'data-test-action="keep"' not in card
        assert "Recommendation" not in card
        assert "Running" in html

    def test_at_the_end_date_the_result_shows_the_recommendation_with_keep_and_drop(
        self, owner_client, workspace, mac_key
    ):
        rec = {"action": "keep", "text": "Keep. The number reached 2.4%, which meets the value that counts as a win."}
        _post(
            mac_key,
            _with(
                running=_running(
                    ended=True, daysLeft=0, recommendation=rec, current={"value": 2.4, "text": "2.4%", "reason": None}
                )
            ),
        )
        card = _row(_html(owner_client, workspace), "test-1")
        assert "Ends today" in card
        assert "Keep. The number reached 2.4%" in card
        assert 'data-test-action="keep"' in card and 'data-test-action="drop"' in card
        assert 'data-test-action="approve"' not in card
        assert "Records that the change stays in place. It sends nothing." in card
        assert "Records that the change is removed and the earlier approach returns. It sends nothing." in card

    def test_finished_tests_list_with_their_outcome(self, owner_client, workspace, mac_key):
        finished = [
            _test(
                key="t-a",
                title="Kept test",
                status="finished",
                outcome="kept",
                decidedOn="2026-12-02",
                windowStart="2026-11-18",
                windowEnd="2026-12-02",
            ),
            _test(
                key="t-b",
                title="Dropped test",
                status="finished",
                outcome="dropped",
                decidedOn="2026-11-20",
                stoppedEarly=True,
            ),
            _test(
                key="t-c",
                title="Early drop",
                status="dropped_before_start",
                decidedOn="2026-11-10",
                current={"value": None, "text": None, "reason": None},
            ),
        ]
        _post(mac_key, _with(finished=finished))
        html = _html(owner_client, workspace)
        table = re.search(r"<ul[^>]*data-control-finished.*?</ul>", html, re.S).group(0)
        assert "Finished tests (3)" in html
        for text in (
            "Kept test",
            "Kept",
            "Dropped test",
            "stopped early",
            "Early drop",
            "Dropped before it started",
            "Dec 2",
            "The test did not start.",
        ):
            assert text in table, text
        assert "No test proposed" in html
        assert "<button" not in table

    def test_a_test_with_an_unknown_number_says_so_and_the_page_never_shows_zero(
        self, owner_client, workspace, mac_key
    ):
        unknown = {"value": None, "text": None, "reason": "The source returned no value."}
        _post(mac_key, _with(running=_running(current=unknown, recommendation=None)))
        card = _row(_html(owner_client, workspace), "test-1")
        assert "No data" in card and "The source returned no value." in card

    def test_the_page_words_follow_the_house_rules(self, owner_client, workspace, mac_key):
        _post(mac_key, _with(proposed=_test(), running=_running(key="test-2"), goals=None))
        html = _html(owner_client, workspace)
        section = re.search(r'<section class="cc-card" data-control-section="tests".*?</section>', html, re.S).group(0)
        text = re.sub(r"<[^>]+>", " ", section)
        for banned in ("Save", "Refresh", "KPI", "JSON", "API"):
            assert banned not in text, banned


@pytest.mark.django_db
class TestRequestsApi:
    def test_the_mac_lists_the_new_kinds_oldest_first_with_their_subject_and_payload(
        self, owner_client, mac_key, workspace
    ):
        _post(mac_key, _with(goals={"measures": [_measure()]}, proposed=_test()))
        _change(owner_client, workspace)
        _press(owner_client, workspace, "approve")
        got = mac_key.get(REQUESTS_URL).json()["requests"]
        assert [(r["kind"], r["firm_id"], r["payload"]) for r in got] == [
            ("goal_target", "g-behind", {"changes": [{"measure": "calls", "min": 30, "max": 60}]}),
            ("test_approve", "test-1", {}),
        ]

    def test_the_result_routes_answer_each_new_kind_once(self, owner_client, mac_key, workspace):
        _post(mac_key, _with(goals={"measures": [_measure()]}, proposed=_test()))
        a = _change(owner_client, workspace).json()["id"]
        b = _press(owner_client, workspace, "approve").json()["id"]
        assert _result(mac_key, a).status_code == 200
        assert _result(mac_key, b, "rejected", "The test is no longer proposed.").status_code == 200
        assert _result(mac_key, a).status_code == 409
        assert ControlRequest.objects.get(id=b).error == "The test is no longer proposed."
        assert mac_key.get(REQUESTS_URL).json() == {"requests": []}

    def test_a_key_with_only_the_snapshot_scope_cannot_read_or_answer_them(
        self, control_key, owner_client, mac_key, workspace
    ):
        _post(mac_key, _with(goals={"measures": [_measure()]}))
        rid = _change(owner_client, workspace).json()["id"]
        assert control_key.get(REQUESTS_URL).status_code == 403
        assert _result(control_key, rid).status_code == 403
        assert ControlRequest.objects.get().status == "pending"

    def test_the_request_routes_need_a_key(self, workspace):
        assert Client().get(REQUESTS_URL).status_code == 401


@pytest.mark.django_db
class TestLiveToken:
    def test_the_token_changes_when_a_goal_request_is_stored_and_when_it_is_answered(
        self, owner_client, mac_key, workspace
    ):
        _post(mac_key, _goal_snapshot())
        t0 = control.state_token(workspace)
        rid = _change(owner_client, workspace).json()["id"]
        t1 = control.state_token(workspace)
        assert t1 != t0
        assert owner_client.get(_live(workspace), {"since": t0}).status_code == 200
        assert owner_client.get(_live(workspace), {"since": t1}).status_code == 204
        _result(mac_key, rid)
        t2 = control.state_token(workspace)
        assert t2 not in (t0, t1)
        assert owner_client.get(_live(workspace), {"since": t1}).status_code == 200

    def test_the_token_changes_when_a_test_press_is_stored_and_when_it_is_answered(
        self, owner_client, mac_key, workspace
    ):
        _post(mac_key, _with(proposed=_test()))
        t0 = control.state_token(workspace)
        rid = _press(owner_client, workspace, "approve").json()["id"]
        t1 = control.state_token(workspace)
        assert t1 != t0
        _result(mac_key, rid, "rejected", "Not now.")
        assert control.state_token(workspace) not in (t0, t1)

    def test_the_token_changes_when_a_pending_test_press_turns_old(self, owner_client, mac_key, workspace):
        _post(mac_key, _with(proposed=_test()))
        _press(owner_client, workspace, "approve")
        now = timezone.now()
        assert control.state_token(workspace, now=now) != control.state_token(
            workspace, now=now + dt.timedelta(minutes=30)
        )


@pytest.mark.django_db
class TestEarlyDrop:
    """Drop a running test before its end date: the reason, the request, the Undo, and the card."""

    def test_a_running_test_can_be_dropped_before_its_end_date_with_a_reason(self, owner_client, workspace, mac_key):
        _post(mac_key, _with(running=_running()))
        r = _press(owner_client, workspace, "drop", reason="  The first replies   came back worse.  ")
        assert r.status_code == 200, r.content
        req = ControlRequest.objects.get(id=r.json()["id"])
        assert (req.kind, req.firm_id, req.status) == ("test_drop", "test-1", "pending")
        assert req.payload == {"reason": "The first replies came back worse."}

    def test_the_reason_is_optional_and_limited_to_200_characters(self, owner_client, workspace, mac_key):
        _post(mac_key, _with(running=_running()))
        assert _press(owner_client, workspace, "drop", reason="x" * 201).status_code == 422
        assert not ControlRequest.objects.exists()
        r = _press(owner_client, workspace, "drop")
        assert r.status_code == 200
        assert ControlRequest.objects.get().payload == {}

    def test_the_mac_receives_the_reason_with_the_waiting_request(self, owner_client, workspace, mac_key):
        _post(mac_key, _with(running=_running()))
        _press(owner_client, workspace, "drop", reason="Stopping early.")
        waiting = [control.request_payload(r) for r in control.pending_requests(workspace)]
        assert [(w["kind"], w["firm_id"], w["payload"]) for w in waiting] == [("test_drop", "test-1", {"reason": "Stopping early."})]

    def test_undo_deletes_the_pending_drop_so_the_mac_never_sees_it(self, owner_client, workspace, mac_key):
        _post(mac_key, _with(running=_running()))
        _press(owner_client, workspace, "drop", reason="Changed my mind soon.")
        r = _press(owner_client, workspace, "undo")
        assert r.status_code == 200 and r.json()["status"] == "cancelled"
        assert not ControlRequest.objects.exists()
        assert control.pending_requests(workspace) == []
        # The buttons return, and the test can be dropped again.
        card = _row(_html(owner_client, workspace), "test-1")
        assert 'data-test-action="drop"' in card
        assert _press(owner_client, workspace, "drop").status_code == 200

    def test_undo_after_the_mac_applied_the_drop_is_refused_and_keeps_the_row(self, owner_client, workspace, mac_key):
        _post(mac_key, _with(running=_running()))
        rid = _press(owner_client, workspace, "drop").json()["id"]
        _result(mac_key, rid, "applied")
        r = _press(owner_client, workspace, "undo")
        assert r.status_code == 409 and "already applied" in r.json()["error"]
        assert ControlRequest.objects.get().status == "applied"

    def test_undo_with_nothing_to_undo_is_not_found_and_never_cancels_an_approve(self, owner_client, workspace, mac_key):
        _post(mac_key, _with(proposed=_test()))
        assert _press(owner_client, workspace, "undo").status_code == 404
        _press(owner_client, workspace, "approve")
        assert _press(owner_client, workspace, "undo").status_code == 404
        assert ControlRequest.objects.get().kind == "test_approve"

    def test_the_running_card_shows_a_drop_button_with_an_inline_reason_field_and_no_modal(
        self, owner_client, workspace, mac_key
    ):
        _post(mac_key, _with(running=_running()))
        card = _row(_html(owner_client, workspace), "test-1")
        assert 'data-test-action="drop"' in card and 'aria-expanded="false"' in card
        box = card.split("data-drop-box", 1)[1].split("</span>", 1)[0]
        assert " hidden" in card.split("data-drop-box", 1)[1][:10]
        assert 'maxlength="200"' in box and "data-drop-reason" in box and "data-drop-confirm" in box and "data-drop-cancel" in box
        assert 'type="submit"' not in card and "<form" not in card and "<dialog" not in card and 'role="dialog"' not in card
        assert "data-undo" in card and "data-undo-button" in card
        assert "Ends the test before its end date" in card

    def test_while_the_drop_waits_the_card_hides_the_buttons_and_the_undo(self, owner_client, workspace, mac_key):
        _post(mac_key, _with(running=_running()))
        _press(owner_client, workspace, "drop", reason="Not working.")
        card = _row(_html(owner_client, workspace), "test-1")
        assert "<button" not in card and "Saving to your Mac" in card
