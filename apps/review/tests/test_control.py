# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""The Control center (EXE-298): the snapshot API, its scope, and the page.

Runs against the real PostgreSQL test database, through the real API with real keys and the real login.
"""

from __future__ import annotations

import datetime as dt
import json

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import Idea, IdeaGroup
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.review import control
from apps.review.models import ControlSnapshot, Tweet

from .test_review import (  # noqa: F401 - pytest fixtures are found by name
    _issue,
    _post_json,
    _SecureClient,
    api,
    bluesky,
    linkedin,
    owner,
    owner_client,
    workspace,
)

SNAPSHOT_URL = "/api/v1/review/control/snapshot"


def _cell(value=None, reason="The source returned no value."):
    return {"value": value, "reason": None} if value is not None else {"value": None, "reason": reason}


def _snapshot(as_of=None, **over):
    as_of = as_of or timezone.now()
    row = lambda key, label, n: {  # noqa: E731
        "key": key,
        "label": label,
        "note": None,
        "thisMonth": {
            "emailsSent": _cell(n),
            "replies": _cell(0),
            "meetingsBooked": _cell(n),
            "callsHeld": _cell(None, "Fixture reason for calls."),
            "firms": _cell(0),
        },
        "lastMonth": {
            "emailsSent": _cell(n + 1),
            "replies": _cell(1),
            "meetingsBooked": _cell(0),
            "callsHeld": _cell(2),
            "firms": _cell(1),
        },
    }
    body = {
        "schemaVersion": 1,
        "asOf": as_of.isoformat(),
        "timezone": "America/New_York",
        "freshness": {
            "needsAttention": {"collectedAt": as_of.isoformat(), "stale": False, "known": True, "reason": None},
            "goals": {"collectedAt": as_of.isoformat(), "stale": False, "known": True, "reason": None},
            "funnel": {"collectedAt": as_of.isoformat(), "stale": False, "known": True, "reason": None},
            "prospects": {"collectedAt": as_of.isoformat(), "stale": False, "known": True, "reason": None},
            "tests": {"collectedAt": as_of.isoformat(), "stale": False, "known": True, "reason": None},
        },
        "needsAttention": {
            "status": "attention",
            "summary": "2 engine conditions need attention.",
            "items": [
                {"id": "sending_stopped", "severity": "stopped", "text": "Email sending is stopped since December 8."},
                {
                    "id": "scheduled_not_sent",
                    "severity": "stopped",
                    "text": "112 emails are scheduled, 112 past the send time.",
                },
            ],
            "rule": "The control center reports these. Only you resume or clear them.",
        },
        "goals": {
            "count": 3,
            "items": [
                {
                    "rank": 1,
                    "key": "g-behind",
                    "title": "Hold 25 calls a month",
                    "audience": "Funds",
                    "state": "behind",
                    "stateLabel": "Behind pace",
                    "behindSharePercent": 40,
                    "measures": [
                        {
                            "label": "Calls",
                            "target": "25 calls each month",
                            "current": "2 calls",
                            "onPace": "8 calls",
                            "gap": "Behind pace by 6 calls.",
                            "state": "behind",
                            "reason": None,
                        }
                    ],
                },
                {
                    "rank": 2,
                    "key": "g-unknown",
                    "title": "Sign contracts",
                    "audience": "All",
                    "state": "unknown",
                    "stateLabel": "Not known yet",
                    "behindSharePercent": None,
                    "measures": [
                        {
                            "label": "Contracts",
                            "target": "1 contract",
                            "current": "Not known yet",
                            "onPace": "Not known yet",
                            "gap": "Not known yet. No ledger.",
                            "state": "unknown",
                            "reason": "No ledger.",
                        }
                    ],
                },
                {
                    "rank": 3,
                    "key": "g-ok",
                    "title": "Keep bounces low",
                    "audience": "All",
                    "state": "on_pace",
                    "stateLabel": "On pace",
                    "behindSharePercent": 0,
                    "measures": [
                        {
                            "label": "Bounce rate",
                            "target": "below 2.7%",
                            "current": "0%",
                            "onPace": "2.7%",
                            "gap": "None. The target is met.",
                            "state": "met",
                            "reason": None,
                        }
                    ],
                },
            ],
        },
        "funnel": {
            "periods": {"thisMonth": {"label": "December 2026 so far"}, "lastMonth": {"label": "November 2026"}},
            "definitions": {"emailsSent": "Emails sent in the month."},
            "rows": [row("banks", "Banks", 5), row("funds", "Funds", 7)],
            "totals": {
                "thisMonth": {
                    "emailsSent": _cell(12),
                    "replies": _cell(0),
                    "meetingsBooked": _cell(12),
                    "callsHeld": _cell(None, "Fixture reason for calls."),
                    "firms": _cell(0),
                },
                "lastMonth": {
                    "emailsSent": _cell(14),
                    "replies": _cell(2),
                    "meetingsBooked": _cell(0),
                    "callsHeld": _cell(4),
                    "firms": _cell(2),
                },
            },
        },
        "prospects": {
            "count": 2,
            "rows": [
                {
                    "firmId": "F-p1",
                    "recent": True,
                    "firm": "Fixture Bank One",
                    "buyerType": "Banks",
                    "stage": "Intro call",
                    "lastContact": "2026-12-08",
                    "nextStep": "Send the one-pager",
                    "dueDate": "2026-12-14",
                    "callsThisMonth": 1,
                    "callsTotal": 2,
                    "stall": None,
                },
                {
                    "firmId": "F-p2",
                    "recent": False,
                    "firm": "Fixture Fund Two",
                    "buyerType": "Funds",
                    "stage": None,
                    "lastContact": None,
                    "nextStep": None,
                    "dueDate": None,
                    "callsThisMonth": 0,
                    "callsTotal": 0,
                    "stall": None,
                },
            ],
        },
        "tests": {
            "experiments": [],
            "decisions": [
                {
                    "key": "d1",
                    "what": "Wait for the engine to clear.",
                    "why": "Sending is stopped.",
                    "goal": "Hold 25 calls a month",
                    "evaluateOn": "2026-12-16",
                    "due": False,
                }
            ],
        },
    }
    body.update(over)
    return body


def _post(client, body):
    return client.post(SNAPSHOT_URL, data=json.dumps(body), content_type="application/json")


@pytest.fixture
def control_key(workspace, owner, linkedin):
    issued = _issue(workspace, owner, [linkedin], ["publish_control_snapshot"])
    return _SecureClient(HTTP_AUTHORIZATION=f"Bearer {issued.plaintext_token}")


def _page(workspace):
    return reverse("review:control", kwargs={"workspace_id": workspace.id})


def _live(workspace):
    return reverse("review:control_live", kwargs={"workspace_id": workspace.id})


# ---------------------------------------------------------------------------
# The snapshot API and its scope
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSnapshotApi:
    def test_no_key_is_401(self, workspace):
        r = _post(_SecureClient(), _snapshot())
        assert r.status_code == 401
        assert not ControlSnapshot.objects.exists()

    def test_a_key_without_the_scope_is_403(self, api, workspace):
        r = _post(api, _snapshot())  # api holds submit_content and claim_revisions only
        assert r.status_code == 403
        assert not ControlSnapshot.objects.filter(workspace=workspace).exists()

    def test_the_scope_posts_a_snapshot(self, control_key, workspace):
        r = _post(control_key, _snapshot())
        assert r.status_code == 201, r.content
        body = r.json()
        snap = ControlSnapshot.objects.get(id=body["id"])
        assert snap.workspace_id == workspace.id
        assert body["state"] == snap.state_token
        assert snap.payload["goals"]["count"] == 3

    def test_the_scope_opens_nothing_else(self, control_key, workspace):
        assert control_key.get("/api/v1/review/ideas").status_code == 403
        assert control_key.get("/api/v1/review/rules").status_code == 403
        assert control_key.get("/api/v1/review/tweets").status_code == 403
        assert _post_json(control_key, "/api/v1/review/ideas", {"batch": "2026-12-07", "ideas": []}).status_code == 403
        assert _post_json(control_key, "/api/v1/review/jobs/claim", {}).status_code == 403
        assert control_key.get("/api/v1/review/chat/calendar").status_code == 403

    def test_the_other_scopes_cannot_post_a_snapshot(self, workspace, owner, linkedin):
        issued = _issue(workspace, owner, [linkedin], ["submit_content", "claim_revisions", "create_posts"])
        c = _SecureClient(HTTP_AUTHORIZATION=f"Bearer {issued.plaintext_token}")
        assert _post(c, _snapshot()).status_code == 403

    def test_the_newest_snapshot_replaces_the_latest(self, control_key, workspace):
        first = _post(control_key, _snapshot(timezone.now() - dt.timedelta(minutes=5))).json()
        second = _post(control_key, _snapshot()).json()
        assert first["state"] != second["state"]
        assert control.latest(workspace).id.hex == second["id"].replace("-", "")
        assert ControlSnapshot.objects.filter(workspace=workspace).count() == 2

    def test_the_hub_keeps_the_last_20_snapshots(self, control_key, workspace):
        ids = [_post(control_key, _snapshot()).json()["id"] for _ in range(23)]
        kept = set(map(str, ControlSnapshot.objects.filter(workspace=workspace).values_list("id", flat=True)))
        assert len(kept) == 20
        assert kept == set(ids[-20:])

    @pytest.mark.parametrize(
        "change",
        [
            {"schemaVersion": 2},
            {"schemaVersion": None},
            {"asOf": "yesterday"},
            {"asOf": "2026-12-09T10:00:00"},
            {"goals": None},
            {"funnel": []},
        ],
    )
    def test_a_bad_snapshot_is_refused_and_stored_nowhere(self, control_key, workspace, change):
        r = _post(control_key, {**_snapshot(), **change})
        assert r.status_code == 422, r.content
        assert not ControlSnapshot.objects.exists()

    def test_a_snapshot_over_1_mb_is_refused(self, control_key, workspace):
        big = _snapshot()
        big["tests"]["padding"] = "x" * control.MAX_BYTES
        r = _post(control_key, big)
        assert r.status_code == 413, r.content
        assert not ControlSnapshot.objects.exists()


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestPage:
    def test_the_page_needs_a_login(self, workspace):
        r = Client().get(_page(workspace))
        assert r.status_code == 302 and "/login" in r.url
        r = Client().get(_live(workspace))
        assert r.status_code == 302

    def test_a_member_without_the_posting_permission_is_refused(self, workspace):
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
        assert c.get(_page(workspace)).status_code == 403
        assert c.get(_live(workspace)).status_code == 403

    def test_the_page_without_a_snapshot_says_so_and_still_shows_content(self, owner_client, workspace):
        r = owner_client.get(_page(workspace))
        assert r.status_code == 200
        html = r.content.decode()
        assert "The Mac has not posted a snapshot yet" in html
        assert 'data-control-section="content"' in html
        assert "<button" not in owner_client.get(_live(workspace)).content.decode()

    def test_the_page_shows_every_section(self, owner_client, control_key, workspace):
        _post(control_key, _snapshot())
        html = owner_client.get(_page(workspace)).content.decode()
        assert "Updated less than a minute ago" in html or "Updated 0 minute" in html or "Updated" in html
        for text in (
            "Needs attention",
            "Email sending is stopped since December 8.",
            "112 emails are scheduled",
            "Goals behind pace",
            "Hold 25 calls a month",
            "Behind pace by 6 calls.",
            "8 calls",
            "25 calls each month",
            "Sales funnel",
            "December 2026 so far",
            "November 2026",
            "Banks",
            "Funds",
            "All buyer types",
            "Prospects",
            "Fixture Bank One",
            "Send the one-pager",
            "Dec 14",
            "No stage recorded",
            "None recorded",
            "Content",
            "Ideas waiting",
            "Tests in progress",
            "No test is running. The manager proposes one at a time.",
            "Wait for the engine to clear.",
        ):
            assert text in html, text
        # An unknown figure reads "Not known yet" with its reason, and never as zero.
        assert "Not known yet" in html and "Fixture reason for calls." in html
        assert "Sign contracts" in html
        # Goals that are not behind pace are listed apart from the behind list.
        assert html.index("Goals behind pace") < html.index("Other goals") < html.index("Keep bounces low")
        # No refresh button, and every inline script carries the nonce.
        assert (
            "<button" not in owner_client.get(_live(workspace)).content.decode()
        )  # no Refresh button, and no control of any kind
        assert html.count("<script") == html.count("<script nonce=") + html.count("<script src=")

    def test_a_current_snapshot_has_no_stale_banner(self, owner_client, control_key, workspace):
        _post(control_key, _snapshot(timezone.now() - dt.timedelta(minutes=5)))
        html = owner_client.get(_page(workspace)).content.decode()
        assert "Updated 5 minutes ago" in html
        assert "data-control-stale" not in html
        assert "control-updated mt-4 is-stale" not in html

    def test_an_old_snapshot_turns_amber_and_names_the_stale_section(self, owner_client, control_key, workspace):
        old = timezone.now() - dt.timedelta(minutes=25)
        body = _snapshot(old)
        body["freshness"]["goals"] = {
            "collectedAt": old.isoformat(),
            "stale": True,
            "known": True,
            "reason": "The last collection is 7 hours old.",
        }
        body["freshness"]["prospects"] = {
            "collectedAt": None,
            "stale": True,
            "known": False,
            "reason": "The customer records were not read.",
        }
        _post(control_key, body)
        html = owner_client.get(_page(workspace)).content.decode()
        assert "Updated 25 minutes ago" in html
        assert "control-updated mt-4 is-stale" in html
        assert "data-control-stale" in html
        assert "more than 20 minutes old" in html
        assert "<strong>Goals.</strong> The last collection is 7 hours old." in html
        assert "<strong>Prospects.</strong> The customer records were not read." in html

    def test_a_fresh_snapshot_still_names_a_stale_section(self, owner_client, control_key, workspace):
        body = _snapshot()
        body["freshness"]["funnel"] = {
            "collectedAt": None,
            "stale": True,
            "known": False,
            "reason": "No meeting figure is stored yet.",
        }
        _post(control_key, body)
        html = owner_client.get(_page(workspace)).content.decode()
        assert "data-control-stale" in html and "more than 20 minutes old" not in html
        assert "<strong>Sales funnel.</strong> No meeting figure is stored yet." in html

    def test_the_prospect_list_is_not_known_when_the_mac_could_not_read_it(self, owner_client, control_key, workspace):
        body = _snapshot()
        body["prospects"] = {"count": None, "rows": []}
        body["freshness"]["prospects"] = {
            "collectedAt": None,
            "stale": True,
            "known": False,
            "reason": "The customer records were not read.",
        }
        _post(control_key, body)
        html = owner_client.get(_page(workspace)).content.decode()
        assert "Not known yet. The customer records were not read." in html
        assert "No firm is tagged Prospect yet." not in html

    def test_content_is_read_from_the_hubs_own_tables(self, owner_client, workspace):
        group = IdeaGroup.objects.create(workspace=workspace, name="Ideas", position=0)
        written = IdeaGroup.objects.create(workspace=workspace, name="Written", position=4)
        for n in range(3):
            Idea.objects.create(workspace=workspace, title=f"Idea {n}", group=group)
        Idea.objects.create(workspace=workspace, title="Done", group=written)
        now = timezone.now()
        Tweet.objects.create(
            workspace=workspace,
            source_id="t1",
            text="a",
            status=Tweet.Status.SCHEDULED,
            scheduled_at=now + dt.timedelta(days=1),
        )
        Tweet.objects.create(
            workspace=workspace,
            source_id="t2",
            text="b",
            status=Tweet.Status.POSTED,
            posted_at=now - dt.timedelta(days=3),
        )
        Tweet.objects.create(
            workspace=workspace,
            source_id="t3",
            text="c",
            status=Tweet.Status.POSTED,
            posted_at=now - dt.timedelta(days=40),
        )
        counts = control.content(workspace, now)
        assert counts["ideas_waiting"] == 3
        tweets = next(r for r in counts["rows"] if r["label"] == "Tweets")
        assert (tweets["scheduled"], tweets["published"]) == (1, 1)
        html = owner_client.get(_page(workspace)).content.decode()
        assert "data-content-ideas>3<" in html

    def test_the_sidebar_links_to_the_page(self, owner_client, workspace):
        html = owner_client.get(_page(workspace)).content.decode()
        assert f'href="{_page(workspace)}"' in html and "Control center" in html


# ---------------------------------------------------------------------------
# The live poll
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestLive:
    def test_an_unchanged_token_answers_204(self, owner_client, control_key, workspace):
        _post(control_key, _snapshot())
        token = control.page_context(workspace)["token"]
        assert f"since={token}" in owner_client.get(_page(workspace)).content.decode()
        r = owner_client.get(_live(workspace), {"since": token})
        assert r.status_code == 204 and r.content == b""

    def test_a_new_snapshot_answers_with_the_page_body(self, owner_client, control_key, workspace):
        _post(control_key, _snapshot())
        token = control.state_token(workspace)
        _post(control_key, _snapshot())
        r = owner_client.get(_live(workspace), {"since": token})
        assert r.status_code == 200
        html = r.content.decode()
        assert 'id="control-body"' in html and "Needs attention" in html and "<html" not in html
        assert f"since={control.state_token(workspace)}" in html

    def test_a_missing_or_old_token_answers_with_the_body(self, owner_client, workspace):
        assert owner_client.get(_live(workspace)).status_code == 200
        assert owner_client.get(_live(workspace), {"since": "old"}).status_code == 200

    def test_the_token_changes_when_the_snapshot_turns_stale(self, workspace, control_key):
        snap = control.store(workspace, _snapshot(timezone.now() - dt.timedelta(minutes=19)), size=1000)
        fresh = control.state_token(workspace, now=snap.as_of + dt.timedelta(minutes=19))
        assert control.state_token(workspace, now=snap.as_of + dt.timedelta(minutes=19)) == fresh
        assert control.state_token(workspace, now=snap.as_of + dt.timedelta(minutes=21)) != fresh

    def test_the_token_changes_when_content_changes(self, workspace):
        before = control.state_token(workspace)
        Tweet.objects.create(
            workspace=workspace, source_id="t1", text="a", status=Tweet.Status.SCHEDULED, scheduled_at=timezone.now()
        )
        assert control.state_token(workspace) != before
