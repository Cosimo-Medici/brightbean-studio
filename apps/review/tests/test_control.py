# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""The Control center (EXE-298): the snapshot API, its scope, and the page.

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
        assert "Waiting for the first snapshot from your Mac" in html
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
            "Goals",
            "Hold 25 calls a month",
            "Pace today 8",
            "Funnel, this month",
            "By buyer type",
            "Banks",
            "Funds",
            "Prospects",
            "Needs action (",
            "Active (",
            "Quiet 60+ days (",
            "Fixture Bank One",
            "Send the one-pager",
            "Dec 14",
            "No stage recorded",
            "None recorded",
            "Content",
            "Ideas waiting",
            "Scheduled",
            "Published in 30 days",
            "Test",
            "No test proposed",
            "Recent decisions (",
            "Wait for the engine to clear.",
        ):
            assert text in html, text
        # An unknown figure is a grey No data chip with its reason, and never zero.
        assert "No data" in html and "Fixture reason for calls." in html
        assert "Sign contracts" in html
        # Goals that are not behind pace are listed apart from the behind list.
        assert html.index("data-control-goals") < html.index("data-other-goals") < html.index("Keep bounces low")
        assert "other goals" in html
        # The page keeps its order: alerts, tiles, goals, prospects, decisions.
        order = [html.index(m) for m in ('data-control-section="attention"', "data-control-tiles", 'data-control-section="goals"', 'data-control-section="prospects"', "data-control-decisions")]
        assert order == sorted(order)
        # No refresh button, and every inline script carries the nonce.
        # No Refresh button, and no control that sends, resumes, posts, or schedules.
        live = owner_client.get(_live(workspace)).content.decode()
        labels = [re.sub(r"<[^>]+>|\s+", " ", b).strip() for b in re.findall(r"<button\b[^>]*>(.*?)</button>", live, re.S)]
        assert labels and not any(re.search(r"refresh|send|resume|post\b|schedule|clear", t, re.I) for t in labels), labels
        assert html.count("<script") == html.count("<script nonce=") + html.count("<script src=")

    def test_a_current_snapshot_has_no_stale_banner(self, owner_client, control_key, workspace):
        _post(control_key, _snapshot(timezone.now() - dt.timedelta(minutes=5)))
        html = owner_client.get(_page(workspace)).content.decode()
        assert "Updated 5 min ago" in html
        assert "data-control-stale>" not in html
        assert re.search(r"data-control-stale-chip hidden", html), "no Stale chip while the snapshot is under 10 minutes old"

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
        assert "Updated 25 min ago" in html
        assert "data-control-stale-chip hidden" not in html and ">Stale<" in html.replace("</svg>", ">").replace("\n", "")
        assert "data-control-stale>" in html
        assert "Snapshot over 20 min old" in html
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
        assert "data-control-stale>" in html and "Snapshot over 20 min old" not in html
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
        assert "No data. The customer records were not read." in html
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


# ---------------------------------------------------------------------------
# The redesigned page: scan in seconds, then act
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestRedesign:
    def _html(self, owner_client, control_key, workspace, mutate=None):
        body = _snapshot()
        if mutate:
            mutate(body)
        _post(control_key, body)
        return owner_client.get(_page(workspace)).content.decode()

    def test_alerts_that_share_a_cause_merge_into_one_row_that_keeps_every_sentence(
        self, owner_client, control_key, workspace
    ):
        def add(body):
            body["needsAttention"]["items"].append(
                {"id": "stop_not_cleared", "severity": "stopped", "text": "The stop is still set."}
            )
            body["needsAttention"]["items"].append(
                {"id": "first_touch_hold", "severity": "held", "text": "First messages are on hold. The reason recorded: copy rewrite."}
            )
            body["needsAttention"]["facts"] = {"scheduledPastDue": 112, "heldEmails": 44}

        html = self._html(owner_client, control_key, workspace, add)
        assert html.count('data-severity="stopped"') == 1 and html.count('data-severity="held"') == 1
        assert "Email sending stopped" in html and "112 emails past due" in html
        assert "44 emails held" in html and "copy rewrite" in html
        for sentence in ("Email sending is stopped since December 8.", "The stop is still set.", "112 emails are scheduled"):
            assert sentence in html
        assert html.index('data-severity="stopped"') < html.index('data-severity="held"')

    def test_no_alert_shows_one_quiet_green_line(self, owner_client, control_key, workspace):
        def clear(body):
            body["needsAttention"] = {"status": "clear", "summary": "No engine condition needs attention.", "items": []}

        html = self._html(owner_client, control_key, workspace, clear)
        assert "Nothing needs attention" in html and 'data-severity="' not in html

    def test_at_most_three_alert_rows(self, owner_client, control_key, workspace):
        def many(body):
            body["needsAttention"]["items"] += [
                {"id": f"other_{n}", "severity": "held", "text": f"Condition {n} is held."} for n in range(5)
            ]

        html = self._html(owner_client, control_key, workspace, many)
        assert html.count("data-severity=") == 3
        assert "more conditions" in html and "Condition 4 is held." in html

    def test_five_tiles_with_a_number_and_a_comparison(self, owner_client, control_key, workspace):
        html = self._html(owner_client, control_key, workspace)
        tiles = re.findall(r'data-tile="([^"]+)"', html)
        assert tiles == ["goals", "emailsSent", "replies", "callsHeld", "prospects"]
        ctx = control.page_context(workspace)
        assert ctx["tiles"][0]["value"] == "1 of 3"
        assert ctx["tiles"][1]["compare"]["dir"] in ("up", "down", "same")
        assert "#i-" in html

    def test_a_goal_row_shows_the_short_label_and_falls_back_to_the_full_title(
        self, owner_client, control_key, workspace
    ):
        def label(body):
            body["goals"]["items"][0]["shortLabel"] = "Calls held"

        html = self._html(owner_client, control_key, workspace, label)
        assert 'class="cc-goal-name">Calls held<' in html
        assert 'class="cc-goal-name">Sign contracts<' in html, "no short label, so the title shows"

    def test_goal_rows_carry_a_bullet_graph_a_status_chip_and_the_worst_measure(
        self, owner_client, control_key, workspace
    ):
        html = self._html(owner_client, control_key, workspace)
        assert "cc-b-bar" in html and "cc-b-target" in html and "cc-b-pace" in html
        assert "Behind</span>" in html and "No data</span>" in html and "On pace</span>" in html
        goals = control.page_context(workspace)["goals"]
        behind = goals["behind"][0]
        assert behind["worst"]["actual_text"] == "2" and behind["worst"]["target_text"] == "25"
        assert [g["key"] for g in goals["rest"]] == ["g-unknown", "g-ok"]

    def test_the_funnel_marks_a_zero_after_a_stage_above_zero(self, owner_client, control_key, workspace):
        _post(control_key, _snapshot())
        card = control.page_context(workspace)["funnel_card"]
        assert [s["key"] for s in card["stages"]] == ["emailsSent", "replies", "meetingsBooked", "callsHeld", "firms"]
        replies = card["stages"][1]
        assert replies["this"] == "0" and replies["zero"] is True and replies["share"] == 0
        assert card["stages"][0]["width"] == 100

    def test_prospect_segments_carry_counts_and_the_default_filter(self, owner_client, control_key, workspace):
        html = self._html(owner_client, control_key, workspace)
        counts = control.page_context(workspace)["prospects"]["counts"]
        assert counts["all"] == 2 and counts["active"] + counts["quiet"] == 2
        assert f"All ({counts['all']})" in html and f"Needs action ({counts['needs']})" in html
        assert 'aria-pressed="true"' in html and "No prospects need action" in html and "Show all" in html
        assert 'role="complementary"' in html or "cc-drawer" in html

    def test_a_prospect_row_has_no_form_field_and_opens_the_side_panel(self, owner_client, control_key, workspace):
        html = self._html(owner_client, control_key, workspace)
        table = html.split("data-control-prospects")[1].split("</table>")[0]
        assert "<input" not in table and "<select" not in table and "<textarea" not in table
        assert "data-open-prospect" in table
        assert 'id="cc-drawer"' in html and 'data-stall-editor data-firm-id=""' in html
        assert "data-drawer-close" in html

    def test_a_stalled_prospect_needs_action_and_shows_its_reason_chip(self, owner_client, control_key, workspace):
        def stall(body):
            body["prospects"]["rows"][0]["stall"] = {
                "reason": "budget",
                "reasonLabel": "Budget",
                "revisitDate": "2020-01-01",
                "nextStep": "x",
                "updatedAt": "x",
            }

        self._html(owner_client, control_key, workspace, stall)
        rows = control.page_context(workspace)["prospects"]["rows"]
        assert rows[0]["firm"] == "Fixture Bank One" and rows[0]["stalled"] and rows[0]["needs_action"]
        assert rows[0]["stall_label"] == "Budget"

    def test_recent_decisions_are_collapsed_with_a_short_line_and_a_more_control(
        self, owner_client, control_key, workspace
    ):
        html = self._html(owner_client, control_key, workspace)
        block = html.split("data-control-decisions")[1]
        assert "<details" in html and "<details open" not in html
        assert "Recent decisions (" in block and "More" in block
        for d in control.page_context(workspace)["tests"]["decision_rows"]:
            assert len(d["short"].split()) <= 13

    def test_the_content_card_links_to_the_hub_pages(self, owner_client, workspace):
        html = owner_client.get(_page(workspace)).content.decode()
        assert "Ideas waiting" in html and "Scheduled" in html and "Published in 30 days" in html
        assert reverse("composer:create_landing", kwargs={"workspace_id": workspace.id}) in html
        assert reverse("review:board", kwargs={"workspace_id": workspace.id}) in html

    def test_the_default_page_has_no_paragraph_of_prose(self, owner_client, control_key, workspace):
        html = self._html(owner_client, control_key, workspace)
        text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html, flags=re.S)
        banned = r"\b(just|simply|currently|should|would|could|please|soon|via|leverage|utilize)\b"
        body = text.split('id="control-body"')[1]
        visible = re.sub(r"<details.*?</details>", " ", body, flags=re.S)
        assert not re.search(banned, re.sub(r"<[^>]+>", " ", visible), re.I)
        assert not re.search(r"<p[ >][^<]{140,}", visible), "a long paragraph is visible by default"


def _goal(key, state, measures, rank=1, **extra):
    return {"rank": rank, "key": key, "title": f"Title {key}", "audience": "All", "state": state, "stateLabel": state, "measures": measures, **extra}


def _m(label, state, current, on_pace, gap, behind_by=None, target="3 items", reason=None):
    return {"label": label, "target": target, "current": current, "onPace": on_pace, "gap": gap, "state": state, "behindBy": behind_by, "reason": reason}


@pytest.mark.django_db
class TestGoalStatusAndGaps:
    """The page shows the status the snapshot gives. It never recomputes pace."""

    def _post_goals(self, control_key, items):
        body = _snapshot()
        body["goals"] = {"count": len(items), "items": items}
        _post(control_key, body)

    def test_a_deadline_goal_at_zero_that_the_snapshot_calls_on_pace_is_not_behind(
        self, owner_client, control_key, workspace
    ):
        self._post_goals(
            control_key,
            [
                _goal("g-deadline", "on_pace", [_m("Offer items done", "on_pace", "0 items", "0.1 items", "None. At or above pace.", 0)], rank=1),
                _goal("g-late", "behind", [_m("Calls", "behind", "1 call", "8 calls", "Behind pace by 7 calls.", 7)], rank=2),
                _goal("g-met", "met", [_m("Rate", "met", "100%", "100%", "None. The target is met.", 0)], rank=3),
            ],
        )
        goals = control.page_context(workspace)["goals"]
        assert [g["key"] for g in goals["behind"]] == ["g-late"]
        assert [g["key"] for g in goals["rest"]] == ["g-deadline", "g-met"]
        assert goals["on_pace"] == 2
        tiles = control.page_context(workspace)["tiles"]
        assert tiles[0]["value"] == "2 of 3" and tiles[0]["compare"]["text"] == "1 behind pace"
        html = owner_client.get(_page(workspace)).content.decode()
        row = html.split('data-goal="g-deadline"')[1].split("</li>")[0]
        assert "On pace</span>" in row and "Behind</span>" not in row

    def test_a_behind_row_shows_the_gap_from_the_snapshot_and_rows_sort_by_gap_over_pace(
        self, owner_client, control_key, workspace
    ):
        self._post_goals(
            control_key,
            [
                _goal("g-small", "behind", [_m("Leads", "behind", "142 leads", "467.7 leads", "Behind pace by 325.7 leads.", 325.7)], rank=1),
                _goal("g-big", "behind", [_m("Calls", "behind", "0 calls", "2.6 calls", "Behind pace by 2.6 calls.", 2.6)], rank=2),
                _goal("g-rate", "behind", [_m("Reply rate", "behind", "0%", "1.8%", "Under the target by 1.8 points.", 1.8)], rank=3),
            ],
        )
        goals = control.page_context(workspace)["goals"]
        assert [g["key"] for g in goals["behind"]] == ["g-big", "g-rate", "g-small"]
        figures = {g["key"]: g["gap_figure"] for g in goals["behind"]}
        assert figures == {"g-small": "325.7 behind pace", "g-big": "2.6 behind pace", "g-rate": "1.8 points under"}
        html = owner_client.get(_page(workspace)).content.decode()
        assert html.count("data-goal-gap>") == 3 and "2.6 behind pace" in html

    def test_the_detail_shows_structured_fragments_and_never_a_none_sentence(self, owner_client, control_key, workspace):
        long_reason = "Not supported: the customer records hold no dated entry for this. " * 3
        self._post_goals(
            control_key,
            [
                _goal(
                    "g-mix",
                    "behind",
                    [
                        _m("Bounce rate", "met", "0%", "2.7%", "None. The target is met.", 0),
                        _m("Reply rate", "behind", "0%", "1.8%", "Under the target by 1.8 points.", 1.8),
                        _m("Spam rate", "unknown", "Not known yet", "Not known yet", "Not known yet. x", None, reason=long_reason),
                    ],
                )
            ],
        )
        html = owner_client.get(_page(workspace)).content.decode()
        detail = html.split('data-goal="g-mix"')[1].split("</li>")[0]
        assert "Pace today 2.7" in detail and "1.8 points under" in detail
        assert "None. The target is met." not in detail and "Pace today 2.7. None" not in detail
        assert "data-reason-more" in detail and "aria-expanded=\"false\"" in detail
        assert long_reason.strip()[:40] in detail

    def test_the_merged_sending_row_keeps_its_count_fact(self, owner_client, control_key, workspace):
        def facts(body):
            body["needsAttention"]["facts"] = {"scheduledPastDue": 112, "scheduledEmails": 180}

        html = TestRedesign()._html(owner_client, control_key, workspace, facts)
        assert "112 emails past due" in html

        def none_due(body):
            body["needsAttention"]["facts"] = {"scheduledPastDue": 0, "scheduledEmails": 180}

        html = TestRedesign()._html(owner_client, control_key, workspace, none_due)
        assert "180 emails scheduled, none sent" in html and "112 emails past due" not in html


@pytest.mark.django_db
class TestNeedsActionAndNextReview:
    def _rows(self, control_key, workspace, rows):
        body = _snapshot()
        base = body["prospects"]["rows"][0]
        body["prospects"]["rows"] = [{**base, "firmId": f"F-{i}", **r} for i, r in enumerate(rows)]
        body["prospects"]["count"] = len(rows)
        _post(control_key, body)
        return control.page_context(workspace)["prospects"]

    def test_needs_action_means_a_due_revisit_or_a_past_due_date_with_recent_contact(self, control_key, workspace):
        today = timezone.now().astimezone(control.POSTING_ZONE).date()
        d = lambda n: (today + dt.timedelta(days=n)).isoformat()  # noqa: E731
        p = self._rows(
            control_key,
            workspace,
            [
                {"firm": "Recent and late", "lastContact": d(-3), "dueDate": d(-5), "recent": True},
                {"firm": "Older recent and late", "lastContact": d(-30), "dueDate": d(-5), "recent": True},
                {"firm": "Never contacted late", "lastContact": None, "dueDate": d(-60), "recent": False},
                {"firm": "Quiet and late", "lastContact": d(-90), "dueDate": d(-60), "recent": False},
                {"firm": "Recent not late", "lastContact": d(-2), "dueDate": d(10), "recent": True},
                {
                    "firm": "Stalled revisit due",
                    "lastContact": d(-100),
                    "dueDate": None,
                    "recent": False,
                    "stall": {"reason": "budget", "reasonLabel": "Budget", "revisitDate": d(5), "nextStep": "x", "updatedAt": "x"},
                },
                {
                    "firm": "Stalled revisit far",
                    "lastContact": d(-1),
                    "dueDate": None,
                    "recent": True,
                    "stall": {"reason": "budget", "reasonLabel": "Budget", "revisitDate": d(40), "nextStep": "x", "updatedAt": "x"},
                },
            ],
        )
        needs = [r["firm"] for r in p["rows"] if r["needs_action"]]
        assert needs == ["Recent and late", "Older recent and late", "Stalled revisit due"]
        assert p["counts"]["needs"] == 3
        assert [r["firm"] for r in p["rows"]][:2] == ["Recent and late", "Older recent and late"], "most recent contact first"
        quiet = {r["firm"] for r in p["rows"] if r["quiet"]}
        assert {"Never contacted late", "Quiet and late"} <= quiet

    def test_empty_cells_show_a_muted_dash_and_keep_the_words_for_screen_readers(self, owner_client, control_key, workspace):
        self._rows(control_key, workspace, [{"firm": "Blank firm", "stage": None, "lastContact": None, "nextStep": None, "dueDate": None, "recent": False}])
        html = owner_client.get(_page(workspace)).content.decode()
        row = html.split('data-firm="Blank firm"')[1].split("</tr>")[0]
        assert row.count("&mdash;") >= 4 and "No stage recorded</span>" in row and ">None recorded<" not in row.split("</td>")[2]

    def test_next_review_comes_from_the_snapshot_and_is_left_out_without_one(self, owner_client, control_key, workspace):
        def monday(body):
            body["tests"] = {"experiments": [], "decisions": [], "nextReviewOn": "2026-12-14"}

        html = TestRedesign()._html(owner_client, control_key, workspace, monday)
        assert "Next weekly review: 14 Dec" in html

        def none(body):
            body["tests"] = {"experiments": [], "decisions": [{"what": "x", "why": "", "evaluateOn": "2026-12-16"}]}

        html = TestRedesign()._html(owner_client, control_key, workspace, none)
        assert "No test proposed" in html and "Next weekly review" not in html
