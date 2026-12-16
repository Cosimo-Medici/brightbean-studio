# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""The Control center Email tab and the sidebar order (EXE-298).

Runs against the real PostgreSQL test database, through the real snapshot API with a real key and the real login.
"""

from __future__ import annotations

import re

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.review import control

from .test_control import _page, _post, _snapshot, control_key  # noqa: F401 - fixtures are found by name
from .test_review import api, bluesky, linkedin, owner, owner_client, workspace  # noqa: F401


def _email_page(workspace):
    return reverse("review:control_email", kwargs={"workspace_id": workspace.id})


def _email_live(workspace):
    return reverse("review:control_email_live", kwargs={"workspace_id": workspace.id})


def _reply(i, person=True, judgement="neutral", type_="Not now"):
    return {
        "id": f"r{i}",
        "firm": f"Fixture Firm {i}",
        "person": f"Fixture Person {i}",
        "receivedAt": "2026-12-08T17:58:32.000Z",
        "channel": "email",
        "type": type_ if person else "Out of office",
        "fromPerson": person,
        "judgement": judgement if person else "automatic",
        "summary": f"Summary {i}.",
    }


def _email(**over):
    group = lambda key, label, emails, rate, tone, word, rank: {  # noqa: E731
        "key": key,
        "label": label,
        "emails": emails,
        "followUps": emails * 2,
        "replies": 0,
        "replyRate": rate,
        "meetings": 0,
        "meetingsPer200": 0,
        "bounces": 0,
        "bounceRate": 0,
        "enough": emails >= 100,
        "judgement": {"tone": tone, "word": word, "rank": rank},
    }
    body = {
        "asOf": timezone.now().isoformat(),
        "today": "2026-12-10",
        "days": 14,
        "gaps": [],
        "engine": {"state": "stopped", "reason": "A send result is unknown", "since": "2026-12-08T20:03:00.519Z"},
        "sentToday": {"value": 0, "cap": 180, "stillToday": 180},
        "month": {"label": "2026-12", "sent": 389, "lastLabel": "2026-11", "lastSent": 826},
        "replies": {
            "fromPeople": 4,
            "all": 6,
            "automatic": 2,
            "interested": 0,
            "declined": 2,
            "repliedFirms": 4,
            "contacted": 690,
            "rate": 4 / 690,
            "rows": [
                _reply(1, judgement="declined", type_="Not interested"),
                _reply(2, person=False),
                _reply(3),
                _reply(4, judgement="interested", type_="Wants a meeting"),
                _reply(5),
                _reply(6, person=False),
            ],
        },
        "bounce": {"rate": 0.0024691, "bounced": 3, "sent": 1215, "limit": 0.02},
        "buyers": {
            "month": 142,
            "target": 1450,
            "today": 3,
            "ready": 366,
            "pending": 2690,
            "businessLeft": 14,
            "perDay": 94,
            "colleagues": {"captured": 4, "queued": 0, "emailed": 0, "skipped": 3},
        },
        "totals": {
            "firstEmails": 640,
            "followUps": 613,
            "linkedin": 50,
            "today": {"first": 0, "followUp": 0, "linkedin": 2},
            "week": {"first": 55, "followUp": 194, "linkedin": 10},
        },
        "targets": {"replyRate": 0.03, "meetingsPer200": 1, "bounceRate": 0.02, "spamRate": 0.001, "minSample": 100},
        "groups": [
            group("v2", "Version 2", 76, 0.0, "quiet", "Too few to judge", 1),
            group("v1", "Version 1", 537, 0.0074, "behind", "Below target", 0),
            group("x:test", "x: test", 0, None, "quiet", "No emails", 3),
            group("x:control", "x: control", 300, 0.05, "good", "Meets target", 2),
        ],
        "daily": [
            {
                "day": f"2026-11-{27 + i:02d}" if i < 4 else f"2026-12-{i - 3:02d}",
                "emails": 0 if i % 3 == 0 else 10 * i,
                "first": 0,
                "followUp": 0,
                "linkedin": 0,
                "leads": i,
                "replies": 1 if i == 5 else 0,
            }
            for i in range(14)
        ],
        "addresses": [
            {
                "address": "b@trycosimo.com",
                "domain": "trycosimo.com",
                "sentToday": 1,
                "cap": 30,
                "stillToday": 29,
                "sent30": 200,
                "bounced30": 6,
                "bounceRate": 0.03,
                "state": {"tone": "warn", "word": "Above limit"},
                "paused": False,
                "firms": 90,
                "firstEmails": 90,
                "followUps": 100,
                "replies": 0,
                "declines": 0,
                "daily": [0] * 14,
            },
            {
                "address": "a@usecosimo.com",
                "domain": "usecosimo.com",
                "sentToday": 0,
                "cap": 30,
                "stillToday": 30,
                "sent30": 200,
                "bounced30": 0,
                "bounceRate": 0.0,
                "state": {"tone": "good", "word": "Healthy"},
                "paused": False,
                "firms": 90,
                "firstEmails": 90,
                "followUps": 100,
                "replies": 1,
                "declines": 1,
                "daily": [0] * 14,
            },
        ],
        "spam": {
            "risk": "watch",
            "minSends": 50,
            "checks": [
                {
                    "key": "bounce30",
                    "label": "Bounces, 30 days",
                    "value": "3 of 1215",
                    "rate": 0.0025,
                    "limit": 0.02,
                    "tone": "good",
                },
                {
                    "key": "bounce7",
                    "label": "Bounces, 7 days",
                    "value": "9 of 100",
                    "rate": 0.09,
                    "limit": 0.02,
                    "tone": "behind",
                },
                {
                    "key": "addresses",
                    "label": "Addresses over limit",
                    "value": "1 of 2",
                    "rate": None,
                    "limit": None,
                    "tone": "warn",
                },
                {"key": "optOuts", "label": "Opt-outs", "value": "2", "rate": 0.003, "limit": None, "tone": "quiet"},
                {
                    "key": "complaints",
                    "label": "Spam complaints",
                    "value": "Not connected",
                    "rate": None,
                    "limit": 0.001,
                    "tone": "quiet",
                },
            ],
        },
        "linkedin": {
            "last30": {
                "people": 49,
                "replies": 0,
                "replyRate": 0.0,
                "meetings": 0,
                "messagesSent": 55,
                "connections": {"sent": 31, "accepted": 1, "rate": 0.032},
                "inmails": {"sent": 22, "replied": 0, "rate": 0.0},
            },
            "versions": {
                "v1": {"people": 48, "replies": 0, "meetings": 0},
                "v2": {"people": 2, "replies": 0, "meetings": 0},
            },
        },
        "declines": [{"firm": "Fixture Firm 1", "at": "2026-11-25T21:03:00Z", "how": "Not interested"}],
        "stops": [{"reason": "Hard bounce", "n": 14}],
        "queue": {
            "scheduledToday": 180,
            "scheduledNext": 0,
            "linkedinReady": 9,
            "nextDay": "2026-12-11",
            "nextPrepared": False,
            "prepareAt": 18,
        },
        "allocation": {
            "date": "2026-12-11",
            "totalCap": 180,
            "followUps": 0,
            "firstEmails": 0,
            "classFirstEmails": 0,
            "steadyState": 30,
            "leadTarget": 66,
            "displaced": 0,
        },
        "checks": [
            {"ok": True, "line": "No lead research run is stuck."},
            {"ok": False, "line": "The emails for Friday are not prepared."},
        ],
        "recent": [
            {
                "channel": "email",
                "what": "Follow-up 2",
                "person": "Fixture Person",
                "firm": "Fixture Firm 1",
                "sentAt": "2026-12-08T19:01:00Z",
            }
        ],
    }
    body.update(over)
    return body


def _post_email(control_key, email=None, **over):
    body = _snapshot(**over)
    if email is not False:
        body["email"] = _email() if email is None else email
    r = _post(control_key, body)
    assert r.status_code == 201, r.content
    return r


@pytest.mark.django_db
class TestSidebarOrder:
    def test_control_center_is_the_first_navigation_item(self, owner_client, workspace):
        html = owner_client.get(_page(workspace)).content.decode()
        nav = html[html.index('<nav class="sidebar-nav') :]
        order = re.findall(r'data-nav="([a-z-]+)"', nav)
        assert order[0] == "control" and order[1] == "scheduled"

    def test_the_item_is_active_on_both_tabs(self, owner_client, control_key, workspace):
        _post_email(control_key)
        for url in (_page(workspace), _email_page(workspace)):
            html = owner_client.get(url).content.decode()
            assert re.search(r'data-nav="control" class="mb-1 sidebar-nav-item active"', html), url


@pytest.mark.django_db
class TestTabs:
    def test_each_tab_has_its_own_url_and_marks_itself_current(self, owner_client, control_key, workspace):
        _post_email(control_key)
        overview = owner_client.get(_page(workspace)).content.decode()
        email = owner_client.get(_email_page(workspace)).content.decode()
        for html, here in ((overview, "Overview"), (email, "Email")):
            nav = re.search(
                r'<nav class="cc-seg cc-tabs" aria-label="Control center views">(.*?)</nav>', html, re.S
            ).group(1)
            current = re.findall(r'aria-current="page"[^>]*>([^<]+)<', nav)
            assert current == [here]
            assert html.index("cc-tabs") < html.index("data-control-section=")
        assert "data-email-tiles" in email and "data-email-tiles" not in overview
        assert 'data-control-section="goals"' in overview and 'data-control-section="goals"' not in email

    def test_the_tab_bar_sits_directly_under_the_title(self, owner_client, control_key, workspace):
        _post_email(control_key)
        html = owner_client.get(_email_page(workspace)).content.decode()
        assert (
            html.index("<h1>Control center</h1>")
            < html.index('aria-label="Control center views"')
            < html.index('data-control-section="engine"')
        )

    def test_each_tab_polls_its_own_live_url(self, owner_client, control_key, workspace):
        _post_email(control_key)
        assert _email_live(workspace) in owner_client.get(_email_page(workspace)).content.decode()
        assert _email_live(workspace) not in owner_client.get(_page(workspace)).content.decode()
        token = control.state_token(workspace)
        assert owner_client.get(_email_live(workspace), {"since": token}).status_code == 204
        _post_email(control_key)
        r = owner_client.get(_email_live(workspace), {"since": token})
        html = r.content.decode()
        assert (
            r.status_code == 200
            and "data-email-tiles" in html
            and 'data-control-section="goals"' not in html
            and "<html" not in html
        )
        r = owner_client.get(reverse("review:control_live", kwargs={"workspace_id": workspace.id}), {"since": token})
        assert "data-email-tiles" not in r.content.decode() and 'data-control-section="goals"' in r.content.decode()


@pytest.mark.django_db
class TestEmailTab:
    def test_an_older_snapshot_without_email_renders_overview_and_the_email_tab_says_no_data(
        self, owner_client, control_key, workspace
    ):
        _post_email(control_key, email=False)
        overview = owner_client.get(_page(workspace))
        assert overview.status_code == 200 and "Needs attention" in overview.content.decode()
        assert "Sections out of date" not in overview.content.decode()
        html = owner_client.get(_email_page(workspace)).content.decode()
        assert "No email data yet" in html and "data-email-tiles" not in html

    def test_an_unreadable_database_shows_why(self, owner_client, control_key, workspace):
        _post_email(control_key, email={"error": "The outreach database is missing."})
        html = owner_client.get(_email_page(workspace)).content.decode()
        assert "No email data yet" in html and "The outreach database is missing." in html

    def test_five_tiles_in_order_with_their_comparisons(self, owner_client, control_key, workspace):
        _post_email(control_key)
        html = owner_client.get(_email_page(workspace)).content.decode()
        tiles = re.findall(
            r'data-tile="([a-z_]+)".*?cc-tile-label">([^<]+)<.*?cc-tile-value">([^<]+)<.*?cc-tile-compare">(.*?)</span>',
            html,
            re.S,
        )
        keys = [t[0] for t in tiles]
        assert keys == ["sent_today", "sent_month", "replies", "bounce", "buyers"]
        by = {t[0]: (t[2], re.sub(r"<[^>]+>", "", t[3]).strip()) for t in tiles}
        assert by["sent_today"] == ("0", "of 180 daily cap")
        assert by["sent_month"] == ("389", "826 last month")
        assert by["replies"] == ("4", "0.6% reply rate")
        assert by["bounce"] == ("0.2%", "limit 2.0%")
        assert by["buyers"] == ("142", "of 1,450 this month")

    def test_groups_sort_worst_first_and_the_reply_rate_is_a_bullet_graph(self, owner_client, control_key, workspace):
        _post_email(control_key)
        html = owner_client.get(_email_page(workspace)).content.decode()
        rows = re.findall(r'data-group="([^"]+)"', html)
        assert rows == ["v1", "v2", "x:control", "x:test"]
        assert html.count("cc-bullet is-sm") + html.count("cc-bullet is-sm is-empty") >= 3
        assert 'aria-label="0.7% of 3.0%"' in html

    def test_the_engine_line_reuses_the_alert_rows_when_they_exist(self, owner_client, control_key, workspace):
        _post_email(control_key)
        html = owner_client.get(_email_page(workspace)).content.decode()
        engine = html[html.index('data-control-section="engine"') : html.index("data-email-tiles")]
        assert 'data-severity="stopped"' in engine and "Email sending stopped" in engine and "Details" in engine

    def test_the_engine_line_stands_alone_without_alerts(self, owner_client, control_key, workspace):
        clear = {"status": "clear", "summary": "Nothing needs attention", "items": []}
        _post_email(control_key, needsAttention=clear)
        html = owner_client.get(_email_page(workspace)).content.decode()
        engine = html[html.index('data-control-section="engine"') : html.index("data-email-tiles")]
        assert (
            'data-email-engine="stopped"' in engine
            and "A send result is unknown" in engine
            and "since 8 Dec" in engine
            and "Details" in engine
        )
        _post_email(
            control_key,
            email=_email(engine={"state": "sending", "reason": "Sending is on", "since": None}),
            needsAttention=clear,
        )
        html = owner_client.get(_email_page(workspace)).content.decode()
        assert 'data-email-engine="sending"' in html and "Sending" in html

    def test_spam_checks_list_failures_first_with_a_word_and_an_icon(self, owner_client, control_key, workspace):
        _post_email(control_key)
        html = owner_client.get(_email_page(workspace)).content.decode()
        block = html[html.index("data-email-spam") : html.index('data-control-section="linkedin"')]
        labels = re.findall(r'cc-line-label"[^>]*>([^<]+)<', block)
        assert labels[0] == "Bounces, 7 days" and labels[1] == "Addresses over limit"
        assert "Fail" in block and "Warning" in block and "Pass" in block and "No data" in block and "No limit" in block
        assert block.count("<svg") >= 5

    def test_addresses_group_by_domain_past_eight(self, owner_client, control_key, workspace):
        base = _email()["addresses"][1]
        many = [
            dict(base, address=f"p{i}@{'x' if i % 2 else 'y'}.test", domain="x.test" if i % 2 else "y.test")
            for i in range(9)
        ]
        _post_email(control_key, email=_email(addresses=many))
        html = owner_client.get(_email_page(workspace)).content.decode()
        assert 'class="cc-dom"' in html and "x.test" in html and "y.test" in html
        _post_email(control_key)
        assert 'class="cc-dom"' not in owner_client.get(_email_page(workspace)).content.decode()

    def test_the_day_chart_keeps_empty_days_and_marks_replies(self, owner_client, control_key, workspace):
        _post_email(control_key)
        html = owner_client.get(_email_page(workspace)).content.decode()
        start = html.index("data-email-days")
        chart = html[start : html.index("data-email-days-table", start)]
        assert len(re.findall(r'class="cc-day( is-zero)?"', chart)) == 14
        assert chart.count("is-zero") >= 4
        assert chart.count("<svg") == 1
        assert "Dec 1" in html and "Peak 130" in html

    def test_replies_default_to_people_with_counts_and_a_read_only_panel(self, owner_client, control_key, workspace):
        _post_email(control_key)
        html = owner_client.get(_email_page(workspace)).content.decode()
        assert "From a person (4)" in html and "All (6)" in html and "Needs a response (0)" in html
        assert 'data-default="people"' in html
        rows = re.findall(r'<tr data-reply-id="(r\d)" data-people="(\d)" data-needs="\d"( hidden)?', html)
        assert [(r[0], r[1], bool(r[2])) for r in rows] == [
            ("r1", "1", False),
            ("r2", "0", True),
            ("r3", "1", False),
            ("r4", "1", False),
            ("r5", "1", False),
            ("r6", "0", True),
        ]
        assert 'id="cc-reply-drawer"' in html and 'id="cc-drawer"' not in html
        panel = html[html.index('id="cc-reply-drawer"') : html.index('id="cc-tooltip"')]
        assert "<input" not in panel and "<form" not in panel and "<button" in panel
        assert 'data-summary="Summary 3."' in html

    def test_no_replies_says_so(self, owner_client, control_key, workspace):
        _post_email(
            control_key,
            email=_email(
                replies={
                    "fromPeople": 0,
                    "all": 0,
                    "automatic": 0,
                    "interested": 0,
                    "declined": 0,
                    "repliedFirms": 0,
                    "contacted": 5,
                    "rate": 0.0,
                    "rows": [],
                }
            ),
        )
        html = owner_client.get(_email_page(workspace)).content.decode()
        assert "No replies yet" in html and "data-reply-segments data-default" not in html

    def test_detail_disclosures_hold_every_old_dashboard_section(self, owner_client, control_key, workspace):
        _post_email(control_key)
        html = owner_client.get(_email_page(workspace)).content.decode()
        detail = html[html.index('data-control-section="email-detail"') :]
        for name in (
            "Engine checks",
            "Sent and scheduled",
            "Address detail",
            "Buyer supply",
            "LinkedIn detail",
            "Declines and stops",
            "Last 12 messages sent",
        ):
            assert name in detail
        assert "<details" in detail
        assert not re.search(r"<details[^>]* open", detail)

    def test_the_tab_has_no_control_that_sends_resumes_or_approves(self, owner_client, control_key, workspace):
        _post_email(control_key)
        html = owner_client.get(_email_page(workspace)).content.decode()
        body = html[html.index('id="control-body"') : html.index('id="cc-reply-drawer"')]
        assert "<form" not in body and "<input" not in body and "<select" not in body
        assert not re.search(r"\b(Resume|Approve|Send now|Clear)\b", body)
        assert "data-test-action" not in body and "data-stall-editor" not in body

    def test_banned_words_and_shortcuts_are_absent(self, owner_client, control_key, workspace):
        _post_email(control_key)
        html = owner_client.get(_email_page(workspace)).content.decode()
        body = html[html.index('id="control-body"') : html.index('id="cc-reply-drawer"')]
        text = re.sub(r"<[^>]+>", " ", re.sub(r"<(script|style)[^>]*>.*?</\1>", "", body, flags=re.S))
        for word in (
            "just",
            "simply",
            "currently",
            "latest",
            "please",
            "soon",
            "should",
            "would",
            "could",
            "leverage",
            "utilize",
            "via",
            "kill",
            "abort",
            "terminate",
            "CRM",
            "&amp;",
        ):
            assert not re.search(rf"\b{re.escape(word)}\b", text, re.I), word
        assert "!" not in text

    def test_inline_scripts_carry_the_nonce(self, owner_client, control_key, workspace):
        _post_email(control_key)
        html = owner_client.get(_email_page(workspace)).content.decode()
        for tag in re.findall(r"<script\b[^>]*>", html):
            assert "src=" in tag or "nonce=" in tag, tag


# ---------------------------------------------------------------------------
# Gap closing (EXE-298): one alert source, needs a response, the contact emailed, names, the chart, the checks
# ---------------------------------------------------------------------------


def _alert_rows(html):
    """The alert list of a page: its rows with their text, from the first alert list to its end tag."""
    start = html.index('class="cc-alerts"')
    block = html[start : html.index("</ul>", start)]
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", block)).strip()


@pytest.mark.django_db
class TestAlertRowsMatchOnBothTabs:
    @pytest.mark.parametrize(
        "facts",
        [
            {"scheduledPastDue": 23, "scheduledEmails": 180},
            {"scheduledPastDue": 0, "scheduledEmails": 180},
            {"scheduledEmails": 180},
            {"scheduledPastDue": 112, "scheduledEmails": 180, "heldEmails": 44},
        ],
    )
    def test_the_overview_and_the_email_tab_show_identical_alert_rows_from_one_snapshot(
        self, owner_client, control_key, workspace, facts
    ):
        body = _snapshot()
        body["needsAttention"]["facts"] = facts
        body["needsAttention"]["items"].append(
            {"id": "first_touch_hold", "severity": "held", "text": "First messages are on hold. The reason recorded: copy rewrite."}
        )
        body["email"] = _email()
        assert _post(control_key, body).status_code == 201
        overview = owner_client.get(_page(workspace)).content.decode()
        email = owner_client.get(_email_page(workspace)).content.decode()
        assert _alert_rows(overview) == _alert_rows(email)
        assert re.findall(r'class="cc-alert-facts">([^<]*)<', overview) == re.findall(r'class="cc-alert-facts">([^<]*)<', email)
        wanted = "23 emails past due" if facts.get("scheduledPastDue") == 23 else None
        if wanted:
            assert wanted in overview and wanted in email

    def test_both_tabs_read_the_alert_rows_from_the_same_snapshot_fields(self, workspace, control_key):
        body = _snapshot()
        body["needsAttention"]["facts"] = {"scheduledPastDue": 23, "scheduledEmails": 180}
        body["email"] = _email()
        _post(control_key, body)
        ctx = control.page_context(workspace)
        assert ctx["alerts"] == control._alerts(ctx["payload"]["needsAttention"])
        # The Email tab's own engine figures never feed an alert row.
        assert "23 emails past due" in ctx["alerts"]["rows"][0]["facts"]
        assert ctx["email"]["engine"]["state"] == "stopped"

    def test_two_snapshots_at_different_times_can_differ_but_each_page_matches_its_own_snapshot(
        self, owner_client, control_key, workspace
    ):
        first = _snapshot()
        first["needsAttention"]["facts"] = {"scheduledPastDue": 0, "scheduledEmails": 180}
        first["email"] = _email()
        _post(control_key, first)
        before = _alert_rows(owner_client.get(_email_page(workspace)).content.decode())
        later = _snapshot()
        later["asOf"] = (timezone.now() + timezone.timedelta(minutes=5)).isoformat()
        later["needsAttention"]["facts"] = {"scheduledPastDue": 23, "scheduledEmails": 180}
        later["email"] = _email()
        _post(control_key, later)
        after = owner_client.get(_email_page(workspace)).content.decode()
        assert "180 emails scheduled, none sent" in before and "23 emails past due" not in before
        assert "23 emails past due" in after
        assert _alert_rows(owner_client.get(_page(workspace)).content.decode()) == _alert_rows(after)


def _replies(rows, **extra):
    return {
        "fromPeople": len([r for r in rows if r.get("fromPerson")]),
        "all": len(rows),
        "automatic": 0,
        "interested": 0,
        "declined": 0,
        "repliedFirms": 1,
        "contacted": 100,
        "rate": 0.01,
        "rows": rows,
        **extra,
    }


@pytest.mark.django_db
class TestNeedsAResponse:
    def test_the_segment_is_the_default_when_a_reply_needs_a_response(self, owner_client, control_key, workspace):
        rows = [
            {**_reply(1), "needsResponse": True, "contactEmail": "one@example.com", "contactBasis": "person"},
            {**_reply(2), "needsResponse": False},
            {**_reply(3, person=False), "needsResponse": False},
        ]
        _post_email(control_key, email=_email(replies=_replies(rows, senderStored=False)))
        html = owner_client.get(_email_page(workspace)).content.decode()
        assert "Needs a response (1)" in html and "From a person (2)" in html and "All (3)" in html
        assert 'data-default="needs"' in html
        seg = re.search(r'<div class="cc-seg"[^>]*data-reply-segments.*?</div>', html, re.S).group(0)
        assert re.search(r'cc-seg-btn is-active" data-rseg="needs" aria-pressed="true"', seg)
        assert 'data-rseg="people" aria-pressed="false"' in seg
        needs = re.findall(r'<tr data-reply-id="(r\d)" data-people="(\d)" data-needs="(\d)"', html)
        assert [(a, c) for a, _, c in needs] == [("r1", "1"), ("r2", "0"), ("r3", "0")]

    def test_with_nothing_waiting_the_default_is_from_a_person(self, owner_client, control_key, workspace):
        rows = [{**_reply(1), "needsResponse": False}, {**_reply(2), "needsResponse": False}]
        _post_email(control_key, email=_email(replies=_replies(rows)))
        html = owner_client.get(_email_page(workspace)).content.decode()
        assert "Needs a response (0)" in html and 'data-default="people"' in html
        assert re.search(r'cc-seg-btn is-active" data-rseg="people" aria-pressed="true"', html)

    def test_an_automatic_reply_never_counts_even_when_flagged(self, workspace, control_key):
        rows = [{**_reply(1, person=False), "needsResponse": True}]
        _post_email(control_key, email=_email(replies=_replies(rows)))
        assert control.page_context(workspace)["email"]["replies"]["counts"]["needs"] == 0


@pytest.mark.django_db
class TestWhoRepliedColumn:
    def test_without_a_stored_sender_the_column_says_contact_emailed_and_explains_why(
        self, owner_client, control_key, workspace
    ):
        rows = [{**_reply(1), "contactEmail": "c@example.com", "contactBasis": "person", "sender": None}]
        _post_email(control_key, email=_email(replies=_replies(rows, senderStored=False)))
        html = owner_client.get(_email_page(workspace)).content.decode()
        assert ">Contact emailed</th>" in html and "Replied from" not in html
        assert "does not store who sent a reply" in html
        row = re.search(r'<tr data-reply-id="r1".*?</tr>', html, re.S).group(0)
        assert 'data-contact="Fixture Person 1"' in row and 'data-contact-email="c@example.com"' in row
        assert "cc-sub" not in row

    def test_with_a_stored_sender_the_sender_leads_and_a_different_contact_shows_muted_underneath(
        self, owner_client, control_key, workspace
    ):
        rows = [
            {**_reply(1), "sender": "Colleague Name", "contactEmail": "c@example.com"},
            {**_reply(2), "sender": "Fixture Person 2"},
        ]
        _post_email(control_key, email=_email(replies=_replies(rows)))
        html = owner_client.get(_email_page(workspace)).content.decode()
        assert ">Replied from</th>" in html
        one = re.search(r'<tr data-reply-id="r1".*?</tr>', html, re.S).group(0)
        two = re.search(r'<tr data-reply-id="r2".*?</tr>', html, re.S).group(0)
        assert 'data-person="Colleague Name"' in one and 'data-second="Fixture Person 1"' in one
        assert '<span class="cc-sub">Fixture Person 1</span>' in one
        assert "cc-sub" not in two, "the same name in both places shows once"
        assert 'data-reply-second' in html and 'data-reply-contact' in html


@pytest.mark.django_db
class TestGroupNamesAndTotals:
    def test_a_group_with_a_title_shows_the_title_and_the_code_name_below_and_no_name_is_cut(
        self, owner_client, control_key, workspace
    ):
        email = _email()
        email["groups"].append(
            {
                "key": "ask-worked-example-v1:control",
                "label": "ask-worked-example-v1 (running): control",
                "title": "Closing ask test",
                "emails": 40,
                "followUps": 0,
                "replies": 0,
                "replyRate": 0.0,
                "meetings": 0,
                "meetingsPer200": 0,
                "enough": False,
                "judgement": {"tone": "quiet", "word": "Too few to judge", "rank": 1},
            }
        )
        _post_email(control_key, email=email)
        html = owner_client.get(_email_page(workspace)).content.decode()
        row = re.search(r'<li class="cc-gr-row" data-group="ask-worked-example-v1:control">.*?</li>', html, re.S).group(0)
        assert '<span class="cc-gr-title">Closing ask test</span>' in row
        assert '<span class="cc-gr-sub">Control, running</span>' in row
        assert '<span class="cc-gr-sub cc-gr-code">ask-worked-example-v1</span>' in row
        assert "…" not in row and "..." not in row

    def test_a_group_without_a_title_shows_its_whole_code_name(self, workspace, control_key):
        _post_email(control_key)
        names = {g["key"]: g["name"] for g in control.page_context(workspace)["email"]["groups"]}
        assert names["x:control"] == "x"
        g = control._group_names({"label": "exp-2026-12-03: control"})
        assert g == {"name": "exp-2026-12-03", "sub": "Control", "code": "exp-2026-12-03", "show_code": False}

    def test_the_follow_up_line_adds_the_groups_and_other_addresses_to_the_overall_figure(
        self, owner_client, control_key, workspace
    ):
        email = _email()
        email["totals"].update({"followUps": 613, "followUpsInGroups": 602, "followUpsOther": 11})
        _post_email(control_key, email=email)
        html = owner_client.get(_email_page(workspace)).content.decode()
        assert "Follow-ups sent: 602 to Version 1 and Version 2, 11 from other sending addresses, 613 in all." in html
        email["totals"].update({"followUpsInGroups": 613, "followUpsOther": 0})
        _post_email(control_key, email=email, asOf=(timezone.now() + timezone.timedelta(minutes=1)).isoformat())
        html = owner_client.get(_email_page(workspace)).content.decode()
        assert "Follow-ups sent: 613 to Version 1 and Version 2, 613 in all." in html


@pytest.mark.django_db
class TestChartLegendAndAlternative:
    def test_the_chart_has_a_legend_a_peak_label_weekday_labels_and_a_text_alternative(
        self, owner_client, control_key, workspace
    ):
        _post_email(control_key)
        html = owner_client.get(_email_page(workspace)).content.decode()
        assert "data-email-days-peak>Peak 130<" in html
        legend = html[html.index("data-email-days-legend") : html.index("</p>", html.index("data-email-days-legend"))]
        assert "Reply from a person" in legend and "<svg" in legend and "Emails sent" in legend
        chart = html[html.index("data-email-days") : html.index("data-email-days-table")]
        assert chart.count("cc-day-label") == 14, "a label under every bar, and CSS hides alternate ones on a phone"
        assert re.search(r'<span class="cc-day-label"><span>[A-Z][a-z]{2}</span><span>\d{1,2}</span></span>', chart)
        assert 'aria-hidden="true"' in html[html.index("data-email-days") - 80 : html.index("data-email-days") + 40]
        table = html[html.index("data-email-days-table") : html.index("</table>", html.index("data-email-days-table"))]
        assert "<caption>Emails sent each day, Nov 27 to Dec 10</caption>" in table
        rows = re.findall(r"<tr><th scope=\"row\">([^<]*)</th><td>(\d+)</td><td>(\d+)</td></tr>", table)
        assert len(rows) == 14 and rows[0][0].endswith("Nov 27") and rows[0][1] == "0"
        assert sum(int(r[2]) for r in rows) == 1, "one reply is counted in the table"


@pytest.mark.django_db
class TestEngineChecksList:
    def test_a_check_that_was_not_run_shows_a_grey_chip_and_its_reason_and_is_not_a_problem(
        self, owner_client, control_key, workspace
    ):
        email = _email()
        email["checks"] = [
            {"ok": True, "line": "No lead research run is stuck.", "key": "stuck"},
            {"ok": False, "line": "The emails for Friday are not prepared.", "key": "prepared"},
            {"ok": None, "line": "The PDF address reader was not checked here. The probe did not run (spawn failed).", "key": "pdf_reader"},
        ]
        _post_email(control_key, email=email)
        html = owner_client.get(_email_page(workspace)).content.decode()
        assert "Engine checks (1 fails) (1 not checked here)" in html
        pdf = re.search(r'<li class="cc-line cc-line-check" data-check="pdf_reader">.*?</li>', html, re.S).group(0)
        assert "Not checked here" in pdf and "is-quiet" in pdf and "spawn failed" in pdf
        assert re.findall(r'data-check="(\w+)"', html) == ["prepared", "pdf_reader", "stuck"]

    def test_a_passing_pdf_check_reads_ok(self, owner_client, control_key, workspace):
        email = _email()
        email["checks"] = [{"ok": True, "line": "The PDF address reader runs on /x/python3 with pypdf 6. Checked by the snapshot job on this Mac.", "key": "pdf_reader"}]
        _post_email(control_key, email=email)
        html = owner_client.get(_email_page(workspace)).content.decode()
        assert "Checked by the snapshot job on this Mac." in html and "Engine checks (" not in html


@pytest.mark.django_db
class TestTooltipAndPhoneMarkup:
    def test_every_tip_trigger_on_the_email_tab_is_focusable_or_made_focusable_by_the_script(
        self, owner_client, control_key, workspace
    ):
        _post_email(control_key)
        html = owner_client.get(_email_page(workspace)).content.decode()
        script = html[html.index("function describe()") :]
        assert "aria-describedby" in script and "FOCUSABLE" in script and "'tabindex', '0'" in script
        assert "aria-description" not in script.split("function showTip")[0].split("el.removeAttribute('aria-description')")[0]
        assert "e.key === 'Escape' && !tip.hidden" in script
        assert "focusin" in script and "mouseover" in script
        # The tooltip element is a tooltip, and nothing opens on hover alone: the tile triggers have tabindex 0.
        for m in re.finditer(r'<div class="cc-tile" data-tile="\w+" tabindex="0" data-tip=', html):
            assert m

    def test_the_addresses_and_groups_carry_labels_for_the_phone_layout(self, owner_client, control_key, workspace):
        _post_email(control_key)
        html = owner_client.get(_email_page(workspace)).content.decode()
        assert 'data-label="Today"' in html and 'data-label="Bounced"' in html
        assert 'data-label="First emails"' in html and 'data-label="Follow-ups"' in html
        assert "cc-trunc" not in html.split('data-control-section="addresses"')[1].split("</section>")[0]
