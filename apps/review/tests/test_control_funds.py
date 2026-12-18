# ruff: noqa: F811 - imported pytest fixtures
"""Real snapshot API, workspace page and live refresh for fund sales."""

from __future__ import annotations

import pytest
from django.utils import timezone

from .test_control import _live, _page, _post, _snapshot, control_key  # noqa: F401
from .test_review import linkedin, owner, owner_client, workspace  # noqa: F401


def _payload():
    snap = _snapshot()
    snap["freshness"]["funds"] = dict(snap["freshness"]["funnel"])
    row = {
        "firm": "EXAMPLE CAPITAL LLC",
        "name": "Alex Example",
        "title": "COO",
        "kind": "fund_launch",
        "contactStatus": "Already contacted",
        "change": "*First close <script>example</script>",
        "url": "https://example.org/fund",
        "timing": "December 2026",
        "callQuestion": "Who handles subscriptions?",
        "relevance": "Onboarding",
        "nextStep": "Scheduled",
        "related": {"change": "Expanding distribution", "url": "https://example.org/team", "timing": "November 2026"},
    }
    counts = {"firms": 4, "repliedFirms": 1, "paidFirms": 0, "heldCalls": 0}
    snap["funds"] = {
        "asOf": timezone.now().isoformat(),
        "brief": [row],
        "watch": {"activeEvents": 2, "activeFirms": 1, "checkedSites": 7, "successfulSites": 5},
        "results": {
            "counts": counts,
            "cohorts": [{"dimension": "Role", "label": "Finance", **counts}],
            "windows": [
                {"days": 7, "counts": counts, "cohorts": [], "immatureFirms": 0},
                {"days": 30, "counts": {"firms": 0}, "immatureFirms": 4},
            ],
            "coverage": {"unknownTiming": 2, "verifiedReceiptRecords": 0},
        },
    }
    return snap


@pytest.mark.django_db
def test_fund_snapshot_reaches_the_page_and_live_poll(owner_client, workspace, control_key):
    assert _post(control_key, _payload()).status_code < 300
    for path in (_page(workspace), _live(workspace)):
        html = owner_client.get(path).content.decode()
        assert 'id="fund-brief"' in html and 'id="fund-results"' in html
        assert "Example Capital LLC" in html and "Who handles subscriptions?" in html
        assert "Already contacted" in html and "https://example.org/team" in html
        assert "5 of 7 sites" in html and "1 (25%)" in html and "4 firms too recent" in html
        assert "2 firms lack a timing record" in html
        assert "First close &lt;script&gt;" in html
        assert "First close <script>" not in html


@pytest.mark.django_db
def test_invalid_sources_are_omitted_and_an_empty_brief_can_still_show_results(owner_client, workspace, control_key):
    snap = _payload()
    row = snap["funds"]["brief"][0]
    snap["funds"]["brief"] = [
        {**row, "url": url} for url in ("javascript:alert(1)", "https://user:password@example.org", "https://[bad")
    ]
    assert _post(control_key, snap).status_code < 300
    html = owner_client.get(_live(workspace)).content.decode()
    assert "No current developments" in html and 'id="fund-results"' in html
    assert "Alex Example" not in html and "javascript:alert" not in html


@pytest.mark.django_db
def test_older_and_failed_snapshots_do_not_claim_zero_sales(owner_client, workspace, control_key):
    assert _post(control_key, _snapshot()).status_code < 300
    assert 'id="fund-brief"' not in owner_client.get(_page(workspace)).content.decode()
    snap = _payload()
    snap["funds"] = {"error": "Internal error including a private path"}
    assert _post(control_key, snap).status_code < 300
    html = owner_client.get(_live(workspace)).content.decode()
    assert "couldn’t read the fund data" in html and "private path" not in html
    assert 'id="fund-results"' not in html and "control-goals" in html
