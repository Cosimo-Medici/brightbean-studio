# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""The Show board: guest interviews and solo videos, from idea to published.

The Mac submits cards with stable keys, the owner drags a card from stage to
stage, and two moves queue work for the Mac: Reach out (an outreach draft for a
guest, a script for a solo video) and Recorded (production). Runs against the
real PostgreSQL test database, through the real API with a real key and the
real page views.
"""

from __future__ import annotations

import datetime as dt
import re

import pytest
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from apps.members.models import WorkspaceMembership
from apps.review import show
from apps.review.models import ShowCard, ShowJob
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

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

CARDS = "/api/v1/review/show/cards"
CLAIM = "/api/v1/review/show/jobs/claim"

GUEST_DETAILS = {
    "name": "Helen Toner",
    "role": "Executive Director, Center for Security and Emerging Technology",
    "kind": "job",
    "title_draw": "The OpenAI Director Who Voted to Fire Sam Altman",
    "audience": [
        {
            "what": "Plays of her TED talk on governing AI",
            "figure": "628,089",
            "as_of": "2026-12-08",
            "url": "https://www.ted.com/talks/helen_toner",
        }
    ],
    "recent_interviews": [{"show": "Decoder", "date": "2026-11-14", "url": "https://example.com/decoder"}],
    "works": [{"title": "Decoding Intentions", "year": "2023", "url": "https://example.com/decoding"}],
    "conversation": "Give Toner an OpenAI board seat again and ask which information rights she would insist on.",
    "disagreement": {
        "claim": "Toner argues that labs build capable models faster than they learn to control them.",
        "url": "https://example.com/claim",
    },
    "promoting": None,
    "contact": {
        "route": "University email",
        "detail": "helen.toner@example.edu",
        "url": "https://example.com/profile",
    },
    "landable": "medium",
    "landable_reason": "She gave two long interviews in one week in November.",
    "sources": ["https://example.com/profile", "javascript:alert(1)"],
}


def _guest(n=1, **extra):
    return {
        "key": f"guest:person-{n}",
        "kind": "guest",
        "title": f"Person {n}",
        "summary": f"Director, Fund {n}\nPlays of a talk: 628,089",
        "details": GUEST_DETAILS,
        **extra,
    }


def _solo(n=1, **extra):
    return {
        "key": f"solo:video-{n}",
        "kind": "solo",
        "title": f"Solo video {n}",
        "summary": "Why private credit marks lag.",
        "details": "Open with the mark.\nThen show the filing.",
        **extra,
    }


def _submit(api, cards, picked=True):
    """Submit cards. By default each card also holds a picked title, so a move to Booked or Recorded isn't refused."""
    r = _post_json(api, CARDS, {"cards": cards})
    assert r.status_code == 200, r.content
    if picked:
        ShowCard.objects.filter(id__in=[c["id"] for c in r.json()["cards"]]).update(
            title_plan={"titles": [{"title": "A picked title"}]}, picked_title="A picked title"
        )
    return r.json()


def _list(api):
    r = api.get(CARDS)
    assert r.status_code == 200, r.content
    return r.json()


def _update(api, card_id, **body):
    return _post_json(api, f"{CARDS}/{card_id}/update", body)


def _claim(api, **body):
    r = _post_json(api, CLAIM, body)
    assert r.status_code == 200, r.content
    return r.json()["job"]


def _done(api, job_id, **body):
    return _post_json(api, f"/api/v1/review/show/jobs/{job_id}/done", body)


def _drag(owner_client, workspace, card_id, stage):
    url = reverse("review:show_move", kwargs={"workspace_id": workspace.id, "card_id": card_id})
    return owner_client.post(url, {"stage": stage}, HTTP_ACCEPT="application/json")


def _jobs(card_id, *statuses):
    rows = ShowJob.objects.filter(card_id=card_id)
    if statuses:
        rows = rows.filter(status__in=statuses)
    return [(j.kind, j.status) for j in rows.order_by("created_at")]


@pytest.fixture
def guest(api):
    return _submit(api, [_guest()])["cards"][0]


@pytest.fixture
def solo(api):
    return _submit(api, [_solo()])["cards"][0]


@pytest.mark.django_db
class TestTheModel:
    def test_a_key_names_one_card_in_a_workspace(self, workspace):
        ShowCard.objects.create(workspace=workspace, key="guest:a", kind="guest", title="A")
        with pytest.raises(IntegrityError), transaction.atomic():
            ShowCard.objects.create(workspace=workspace, key="guest:a", kind="guest", title="A again")

    def test_a_new_card_starts_in_ideas_with_empty_fields(self, workspace):
        card = ShowCard.objects.create(workspace=workspace, key="solo:a", kind="solo", title="A")
        assert (card.stage, card.links, card.details, card.draft, card.note) == ("ideas", [], {}, "", "")

    def test_a_card_holds_one_open_job_of_a_kind(self, workspace):
        card = ShowCard.objects.create(workspace=workspace, key="guest:a", kind="guest", title="A")
        ShowJob.objects.create(workspace=workspace, card=card, kind="outreach")
        with pytest.raises(IntegrityError), transaction.atomic():
            ShowJob.objects.create(workspace=workspace, card=card, kind="outreach")
        # A finished job leaves room for the next one, and another kind is its own job.
        ShowJob.objects.filter(card=card).update(status="done")
        ShowJob.objects.create(workspace=workspace, card=card, kind="outreach")
        ShowJob.objects.create(workspace=workspace, card=card, kind="produce")
        assert ShowJob.objects.filter(card=card).count() == 3

    def test_the_stages_are_the_nine_columns_in_order(self):
        assert [s["label"] for s in show.stages()] == [
            "Ideas",
            "Reach out",
            "In conversation",
            "Booked",
            "Recorded",
            "Editing",
            "Review",
            "Published",
            "Discarded",
        ]


@pytest.mark.django_db
class TestSubmitAndList:
    def test_cards_land_in_ideas_in_the_order_sent(self, api, workspace):
        body = _submit(api, [_guest(1), _guest(2), _solo(1)])
        assert (body["created"], body["existing"]) == (3, 0)
        listed = _list(api)
        assert [c["key"] for c in listed["cards"]] == ["guest:person-1", "guest:person-2", "solo:video-1"]
        assert {c["stage"] for c in listed["cards"]} == {"ideas"}
        assert listed["stages"][0] == {"key": "ideas", "label": "Ideas"}
        assert len(listed["stages"]) == 9

    def test_a_listed_card_carries_every_field(self, api, guest):
        card = _list(api)["cards"][0]
        assert card["details"] == GUEST_DETAILS
        assert card["kind"] == "guest"
        assert card["stage_label"] == "Ideas"
        for field in ("id", "key", "title", "summary", "position", "links", "draft", "note", "jobs", "created_at"):
            assert field in card, field

    def test_a_repeat_key_changes_nothing_and_makes_no_second_card(self, api, workspace, guest):
        _update(api, guest["id"], stage="booked", note="Booked for 12 January.")
        body = _submit(api, [_guest(1, title="A different title", summary="Changed"), _guest(2)])
        assert (body["created"], body["existing"]) == (1, 1)
        assert ShowCard.objects.filter(workspace=workspace).count() == 2
        kept = ShowCard.objects.get(id=guest["id"])
        assert (kept.title, kept.stage, kept.note) == ("Person 1", "booked", "Booked for 12 January.")

    def test_a_later_batch_goes_below_the_cards_in_ideas(self, api):
        _submit(api, [_guest(1), _guest(2)])
        _submit(api, [_guest(3)])
        assert [c["key"] for c in _list(api)["cards"]] == ["guest:person-1", "guest:person-2", "guest:person-3"]

    @pytest.mark.parametrize(
        ("card", "words"),
        [
            ({"kind": "guest", "title": "No key"}, "needs a key"),
            ({"key": "x", "kind": "panel", "title": "Wrong kind"}, "guest or solo"),
            ({"key": "x", "kind": "guest"}, "needs a title"),
            ({"key": "x", "kind": "guest", "title": "T", "links": [{"label": "L", "url": "javascript:x"}]}, "https://"),
            ({"key": "x", "kind": "guest", "title": "T", "details": [1, 2]}, "details"),
        ],
    )
    def test_a_bad_card_refuses_the_whole_call(self, api, workspace, card, words):
        r = _post_json(api, CARDS, {"cards": [_guest(1), card]})
        assert r.status_code == 422
        assert words in r.json()["detail"]
        assert ShowCard.objects.filter(workspace=workspace).count() == 0

    def test_links_arrive_with_the_card(self, api):
        link = {"label": "Booking page", "url": "https://example.com/book"}
        card = _submit(api, [_guest(1, links=[link])])["cards"][0]
        assert card["links"] == [link]

    def test_the_scopes_gate_each_call(self, api, workspace, owner, linkedin):
        submit_only = _SecureClient(
            HTTP_AUTHORIZATION=f"Bearer {_issue(workspace, owner, [linkedin], ['submit_content']).plaintext_token}"
        )
        claim_only = _SecureClient(
            HTTP_AUTHORIZATION=f"Bearer {_issue(workspace, owner, [linkedin], ['claim_revisions']).plaintext_token}"
        )
        assert _post_json(claim_only, CARDS, {"cards": [_guest()]}).status_code == 403
        assert _post_json(submit_only, CARDS, {"cards": [_guest()]}).status_code == 200
        assert claim_only.get(CARDS).status_code == 200
        assert _post_json(submit_only, CLAIM, {}).status_code == 403
        assert _post_json(_SecureClient(), CARDS, {"cards": [_guest()]}).status_code == 401

    def test_a_key_for_another_workspace_reads_none_of_these_cards(self, api, workspace, guest, owner):
        other = Workspace.objects.create(organization=workspace.organization, name="Other")
        WorkspaceMembership.objects.create(user=owner, workspace=other, workspace_role="owner")
        account = SocialAccount.objects.create(
            workspace=other,
            platform="linkedin_personal",
            account_platform_id="li-other",
            account_name="Other",
            connection_status="connected",
        )
        issued = _issue(other, owner, [account], ["submit_content", "claim_revisions"])
        other_api = _SecureClient(HTTP_AUTHORIZATION=f"Bearer {issued.plaintext_token}")
        assert _list(other_api)["cards"] == []
        assert _update(other_api, guest["id"], note="x").status_code == 404
        # The same key in another workspace is that workspace's own card.
        assert _submit(other_api, [_guest()])["created"] == 1


@pytest.mark.django_db
class TestUpdate:
    def test_an_update_changes_only_the_fields_sent(self, api, guest):
        link = {"label": "Recording", "url": "https://example.com/recording"}
        r = _update(api, guest["id"], draft="Dear Helen,\nA short ask.", links=[link], note="Draft ready.")
        assert r.status_code == 200, r.content
        card = r.json()["card"]
        assert (card["draft"], card["links"], card["note"]) == ("Dear Helen,\nA short ask.", [link], "Draft ready.")
        assert (card["summary"], card["details"], card["stage"]) == (guest["summary"], GUEST_DETAILS, "ideas")

    def test_an_empty_value_clears_a_field(self, api, guest):
        _update(api, guest["id"], note="Draft ready.", draft="Text")
        card = _update(api, guest["id"], note="", draft="").json()["card"]
        assert (card["note"], card["draft"]) == ("", "")

    def test_a_stage_is_named_by_key_or_label(self, api, guest):
        assert _update(api, guest["id"], stage="In conversation").json()["card"]["stage"] == "in_conversation"
        assert _update(api, guest["id"], stage="booked").json()["card"]["stage"] == "booked"

    def test_an_unknown_stage_is_refused(self, api, guest):
        r = _update(api, guest["id"], stage="Maybe", note="Not saved")
        assert r.status_code == 422
        assert "Unknown stage" in r.json()["detail"]
        assert ShowCard.objects.get(id=guest["id"]).note == ""

    def test_a_card_that_is_not_on_the_board_answers_404(self, api):
        assert _update(api, "00000000-0000-4000-8000-000000000000", note="x").status_code == 404


@pytest.mark.django_db
class TestMovesAndJobs:
    def test_reach_out_queues_outreach_for_a_guest(self, api, guest):
        card = _update(api, guest["id"], stage="reach_out").json()["card"]
        assert [(j["kind"], j["status"]) for j in card["jobs"]] == [("outreach", "queued")]

    def test_reach_out_queues_a_script_for_a_solo_video(self, api, solo):
        _update(api, solo["id"], stage="reach_out")
        assert _jobs(solo["id"]) == [("script", "queued")]

    def test_recorded_queues_production(self, api, guest):
        _update(api, guest["id"], stage="recorded")
        assert _jobs(guest["id"]) == [("produce", "queued")]

    def test_the_other_stages_queue_nothing(self, api, guest):
        for stage in ("editing", "review", "ideas"):
            _update(api, guest["id"], stage=stage)
        assert _jobs(guest["id"]) == []

    @pytest.mark.parametrize(
        "stage, kind", [("in_conversation", "followup"), ("booked", "prepare"), ("published", "share")]
    )
    def test_a_guest_card_queues_followup_preparation_and_share_work(self, api, guest, stage, kind):
        _update(api, guest["id"], stage=stage)
        assert _jobs(guest["id"]) == [(kind, "queued")]

    @pytest.mark.parametrize("stage", ["in_conversation", "booked", "published"])
    def test_a_solo_card_queues_nothing_at_those_stages(self, api, solo, stage):
        _update(api, solo["id"], stage=stage)
        assert _jobs(solo["id"]) == []

    def test_a_move_to_ideas_cancels_queued_jobs_and_keeps_a_claimed_one(self, api, guest):
        _update(api, guest["id"], stage="booked")
        assert _claim(api)["kind"] == "prepare"
        _update(api, guest["id"], stage="in_conversation")
        _update(api, guest["id"], stage="ideas")
        assert _jobs(guest["id"]) == [("prepare", "claimed"), ("followup", "cancelled")]

    def test_the_card_names_the_job_and_the_draft(self, api, guest):
        _update(api, guest["id"], stage="booked")
        from apps.review import show

        view = show.card_view(ShowCard.objects.get(id=guest["id"]))
        assert view["job_line"] == "Interview preparation queued"
        assert view["draft_label"] == "Latest email draft and notes"

    def test_a_second_move_queues_nothing_while_a_job_is_queued(self, api, guest):
        _update(api, guest["id"], stage="reach_out")
        _update(api, guest["id"], stage="editing")
        _update(api, guest["id"], stage="reach_out")
        assert _jobs(guest["id"]) == [("outreach", "queued")]

    def test_a_second_move_queues_nothing_while_a_job_is_claimed(self, api, guest):
        _update(api, guest["id"], stage="reach_out")
        assert _claim(api)["kind"] == "outreach"
        _update(api, guest["id"], stage="ideas")
        _update(api, guest["id"], stage="reach_out")
        assert _jobs(guest["id"]) == [("outreach", "claimed")]

    def test_a_move_after_the_job_ended_queues_a_new_one(self, api, guest):
        _update(api, guest["id"], stage="reach_out")
        job = _claim(api)
        assert _done(api, job["id"], ok=True).status_code == 200
        _update(api, guest["id"], stage="ideas")
        _update(api, guest["id"], stage="reach_out")
        assert _jobs(guest["id"]) == [("outreach", "done"), ("outreach", "queued")]

    def test_a_card_moved_to_its_own_stage_stays_put_and_queues_nothing(self, api, guest):
        _update(api, guest["id"], stage="reach_out")
        ShowJob.objects.filter(card_id=guest["id"]).update(status="done")
        before = ShowCard.objects.get(id=guest["id"]).position
        _update(api, guest["id"], stage="reach_out")
        assert ShowCard.objects.get(id=guest["id"]).position == before
        assert _jobs(guest["id"]) == [("outreach", "done")]

    def test_discarded_cancels_the_queued_jobs_and_keeps_a_claimed_one(self, api, guest, solo):
        _update(api, guest["id"], stage="recorded")
        claimed = _claim(api)
        _update(api, guest["id"], stage="reach_out")
        _update(api, solo["id"], stage="reach_out")
        _update(api, guest["id"], stage="discarded")
        assert _jobs(guest["id"]) == [("produce", "claimed"), ("outreach", "cancelled")]
        # Another card's job stays queued, and it is the next one claimed.
        assert _jobs(solo["id"]) == [("script", "queued")]
        nxt = _claim(api)
        assert (nxt["kind"], nxt["card"]["id"]) == ("script", solo["id"])
        assert _done(api, claimed["id"], ok=True).status_code == 200

    def test_a_moved_card_goes_to_the_top_of_its_column(self, api):
        cards = _submit(api, [_guest(1), _guest(2), _guest(3)])["cards"]
        for card in cards:
            _update(api, card["id"], stage="booked")
        booked = [c["key"] for c in _list(api)["cards"] if c["stage"] == "booked"]
        assert booked == ["guest:person-3", "guest:person-2", "guest:person-1"]

    def test_a_drag_on_the_page_follows_the_same_rules(self, api, owner_client, workspace, guest):
        r = _drag(owner_client, workspace, guest["id"], "reach_out")
        assert r.status_code == 200, r.content
        body = r.json()
        assert (body["ok"], body["card_id"], body["stage"]) == (True, guest["id"], "reach_out")
        assert "Outreach draft queued" in body["card_html"]
        _drag(owner_client, workspace, guest["id"], "editing")
        _drag(owner_client, workspace, guest["id"], "reach_out")
        assert _jobs(guest["id"]) == [("outreach", "queued")]
        job = ShowJob.objects.get(card_id=guest["id"])
        assert job.created_by.email == "owner@example.com"
        assert _drag(owner_client, workspace, guest["id"], "discarded").status_code == 200
        assert _jobs(guest["id"]) == [("outreach", "cancelled")]

    def test_a_drag_to_an_unknown_stage_is_refused(self, owner_client, workspace, guest):
        r = _drag(owner_client, workspace, guest["id"], "maybe")
        assert r.status_code == 422
        assert ShowCard.objects.get(id=guest["id"]).stage == "ideas"


@pytest.mark.django_db
class TestClaimAndDone:
    def test_nothing_queued_answers_no_job(self, api, guest):
        assert _claim(api) is None

    def test_a_claim_carries_the_job_and_its_whole_card(self, api, guest):
        _update(api, guest["id"], stage="reach_out")
        job = _claim(api)
        assert job["kind"] == "outreach"
        assert job["card"]["id"] == guest["id"]
        assert job["card"]["details"] == GUEST_DETAILS
        assert job["card"]["stage"] == "reach_out"
        assert job["claim_token"]
        assert ShowJob.objects.get(id=job["id"]).status == "claimed"
        # A claimed job isn't handed out twice.
        assert _claim(api) is None

    def test_jobs_are_claimed_oldest_first(self, api, guest, solo):
        _update(api, solo["id"], stage="reach_out")
        _update(api, guest["id"], stage="recorded")
        assert [_claim(api)["kind"], _claim(api)["kind"]] == ["script", "produce"]

    def test_a_claim_that_ran_out_is_handed_out_again(self, api, guest):
        _update(api, guest["id"], stage="reach_out")
        first = _claim(api)
        ShowJob.objects.filter(id=first["id"]).update(claim_expires_at=timezone.now() - dt.timedelta(seconds=1))
        second = _claim(api)
        assert second["id"] == first["id"]
        assert second["claim_token"] != first["claim_token"]
        # The first run's result is refused when it names its old claim.
        assert _done(api, first["id"], ok=True, claim_token=first["claim_token"]).status_code == 409
        assert _done(api, first["id"], ok=True, claim_token=second["claim_token"]).status_code == 200

    def test_done_ends_the_job_and_puts_the_note_on_the_card(self, api, guest):
        _update(api, guest["id"], stage="reach_out")
        job = _claim(api)
        r = _done(api, job["id"], ok=True, note="Outreach draft ready.")
        assert r.status_code == 200, r.content
        assert r.json()["job"]["status"] == "done"
        assert r.json()["card"]["note"] == "Outreach draft ready."
        assert r.json()["card"]["jobs"][0]["status"] == "done"

    def test_done_with_no_note_keeps_the_card_note(self, api, guest):
        _update(api, guest["id"], stage="reach_out", note="Asked on 8 December.")
        _done(api, _claim(api)["id"], ok=True)
        assert ShowCard.objects.get(id=guest["id"]).note == "Asked on 8 December."

    def test_a_failed_job_says_why_on_the_card(self, api, guest):
        _update(api, guest["id"], stage="reach_out")
        job = _claim(api)
        r = _done(api, job["id"], ok=False, note="The writer timed out.")
        assert r.json()["job"]["status"] == "failed"
        assert r.json()["card"]["note"] == "The writer timed out."
        # A failed job is over, so the next move queues a new one.
        _update(api, guest["id"], stage="ideas")
        _update(api, guest["id"], stage="reach_out")
        assert _jobs(guest["id"], "queued") == [("outreach", "queued")]

    def test_a_failed_job_with_no_reason_still_marks_the_card(self, api, guest):
        _update(api, guest["id"], stage="recorded")
        r = _done(api, _claim(api)["id"], ok=False)
        assert r.json()["card"]["note"] == "Production failed. The Mac gave no reason."

    def test_a_job_that_is_not_claimed_refuses_a_result(self, api, guest):
        _update(api, guest["id"], stage="reach_out")
        queued = ShowJob.objects.get(card_id=guest["id"])
        assert _done(api, queued.id, ok=True).status_code == 409
        job = _claim(api)
        assert _done(api, job["id"], ok=True).status_code == 200
        assert _done(api, job["id"], ok=True).status_code == 409
        assert _done(api, "00000000-0000-4000-8000-000000000000", ok=True).status_code == 404

    def test_a_cancelled_job_is_never_claimed(self, api, guest):
        _update(api, guest["id"], stage="reach_out")
        _update(api, guest["id"], stage="discarded")
        assert _claim(api) is None


@pytest.mark.django_db
class TestThePage:
    def _page(self, owner_client, workspace):
        r = owner_client.get(reverse("review:show", kwargs={"workspace_id": workspace.id}))
        assert r.status_code == 200
        return r.content.decode()

    def test_the_page_lists_the_nine_columns_in_order(self, owner_client, workspace, guest):
        html = self._page(owner_client, workspace)
        labels = re.findall(r'class="group-label[^"]*">([^<]+)<', html)
        assert labels == [s["label"] for s in show.stages()]
        assert re.findall(r'data-stage="([a-z_]+)"', html) == [s["key"] for s in show.stages()]

    def test_a_card_shows_its_kind_title_summary_and_age(self, api, owner_client, workspace, guest, solo):
        html = self._page(owner_client, workspace)
        card = html[html.index(f'data-card-id="{guest["id"]}"') :]
        card = card[: card.index("</div>")]
        assert '<span class="show-kind font-semibold text-stone-600">Guest</span>' in card
        assert '<span class="show-age">Today</span>' in card
        assert "Person 1" in card
        assert "Director, Fund 1" in card
        assert '<span class="show-kind font-semibold text-stone-600">Solo</span>' in html

    def test_the_script_carries_the_nonce_and_the_page_has_no_inline_handlers(self, owner_client, workspace, guest):
        r = owner_client.get(reverse("review:show", kwargs={"workspace_id": workspace.id}))
        html = r.content.decode()
        script = html[: html.index("function showBoard()")]
        tag = script[script.rindex("<script") :]
        nonce = re.search(r'nonce="([^"]+)"', tag)
        assert nonce and nonce.group(1), tag
        policy = r.headers.get("Content-Security-Policy") or r.headers.get("Content-Security-Policy-Report-Only")
        assert f"'nonce-{nonce.group(1)}'" in policy
        body = html[html.index('x-data="showBoard()"') : html.index("function showBoard()")]
        assert not re.search(r"\son[a-z]+=", body)

    def test_the_navigation_marks_show_as_the_open_page(self, owner_client, workspace):
        html = self._page(owner_client, workspace)
        link = re.search(r'<a [^>]*data-nav="show"[^>]*>', html).group(0)
        assert reverse("review:show", kwargs={"workspace_id": workspace.id}) in link
        assert re.search(r"sidebar-nav-item\s+active", link)

    def test_an_open_guest_card_shows_the_research(self, api, owner_client, workspace, guest):
        link = {"label": "Booking page", "url": "https://example.com/book"}
        _update(api, guest["id"], draft="Dear Helen,\nA short ask.", links=[link], note="Draft ready.")
        url = reverse("review:show_card", kwargs={"workspace_id": workspace.id, "card_id": guest["id"]})
        r = owner_client.get(url)
        assert r.status_code == 200
        html = r.content.decode()
        headings = [h for h in re.findall(r"<h3>([^<]+)</h3>", html) if h != "Title for the video"]
        assert headings == [
            "Status",
            "Links",
            "Latest email draft and notes",
            "Role",
            "Why they draw viewers",
            "Audience",
            "Recent interviews",
            "Work",
            "The conversation",
            "The claim to challenge",
            "What they&#x27;re promoting",
            "Contact route",
            "Chance of a yes",
            "Sources",
        ]
        for text in (
            "Executive Director, Center for Security and Emerging Technology",
            "The OpenAI Director Who Voted to Fire Sam Altman",
            "Plays of her TED talk on governing AI: 628,089 (as of 2026-12-08)",
            "Give Toner an OpenAI board seat again",
            "Toner argues that labs build capable models faster",
            "Nothing found.",
            "University email: helen.toner@example.edu",
            "Medium. She gave two long interviews",
            "Dear Helen,\nA short ask.",
            "Draft ready.",
            '<a href="https://example.com/book" target="_blank" rel="noopener noreferrer">Booking page</a>',
            # A source reads as its plain address.
            '<a href="https://example.com/profile" target="_blank" rel="noopener noreferrer">https://example.com/profile</a>',
        ):
            assert text in html, text
        # An address that isn't a web address never becomes a link.
        assert 'href="javascript:' not in html
        # The Stage list names every stage, with the card's own selected.
        assert html.count("<option") == 9
        assert '<option value="ideas" selected>' in html

    def test_an_open_solo_card_shows_its_script_and_text_details(self, api, owner_client, workspace, solo):
        _update(api, solo["id"], draft="Cold open: the mark.")
        url = reverse("review:show_card", kwargs={"workspace_id": workspace.id, "card_id": solo["id"]})
        html = owner_client.get(url).content.decode()
        assert [h for h in re.findall(r"<h3>([^<]+)</h3>", html) if h != "Title for the video"] == ["Script", "Details"]
        assert "Open with the mark.\nThen show the filing." in html

    def test_the_board_partial_shows_a_job_and_a_note_on_the_card(self, api, owner_client, workspace, guest):
        _update(api, guest["id"], stage="recorded", note="Recorded on 8 December.")
        url = reverse("review:show_board", kwargs={"workspace_id": workspace.id})
        html = owner_client.get(url).content.decode()
        assert "<html" not in html
        column = html[html.index('data-stage="recorded"') : html.index('data-stage="editing"')]
        assert guest["id"] in column
        assert "Production queued" in column
        assert "Recorded on 8 December." in column
        _claim(api)
        assert "Production is running" in owner_client.get(url).content.decode()

    def test_the_page_needs_a_signed_in_member(self, client, workspace, guest, django_user_model):
        url = reverse("review:show", kwargs={"workspace_id": workspace.id})
        assert client.get(url).status_code == 302
        stranger = django_user_model.objects.create_user(
            email="stranger@example.com", password="testpass123", name="Stranger", tos_accepted_at=timezone.now()
        )
        client.force_login(stranger)
        assert client.get(url).status_code in (403, 404)
        move = reverse("review:show_move", kwargs={"workspace_id": workspace.id, "card_id": guest["id"]})
        assert client.post(move, {"stage": "booked"}).status_code in (403, 404)
        assert ShowCard.objects.get(id=guest["id"]).stage == "ideas"


PLAN = {
    "evidence": {
        "status": "found",
        "videos": [
            {
                "title": "I sold my company for $40 million",
                "channel": "Small Channel",
                "link": "https://www.youtube.com/watch?v=abc123",
                "views": 120000,
                "published": "2026-03-01",
                "channel_median_views": 30000,
                "ratio": 4.0,
                "subscribers": 8000,
                "small_channel": True,
            }
        ],
    },
    "titles": [
        {"title": "Why buyers cut your price in diligence", "format_used": "A cost named in the title"},
        {"title": "The deal that never closed", "format_used": "A named case"},
    ],
    "thumbnail_texts": [{"text": "Price cut", "evidence_url": "https://www.youtube.com/watch?v=abc123"}],
}


@pytest.mark.django_db
class TestTheTitleStep:
    @pytest.fixture
    def bare_guest(self, api):
        return _submit(api, [_guest()], picked=False)["cards"][0]

    @pytest.fixture
    def bare_solo(self, api):
        return _submit(api, [_solo()], picked=False)["cards"][0]

    def test_a_guest_card_without_a_picked_title_cannot_move_to_booked(self, api, bare_guest):
        _update(api, bare_guest["id"], title_plan=PLAN)
        r = _update(api, bare_guest["id"], stage="booked")
        assert r.status_code == 409
        assert "Pick a title for Person 1 before you move it to Booked" in r.json()["detail"]
        card = ShowCard.objects.get(id=bare_guest["id"])
        assert card.stage == "ideas"
        assert _jobs(card.id) == []

    def test_the_reason_differs_when_no_options_exist(self, api, bare_guest):
        r = _update(api, bare_guest["id"], stage="booked")
        assert r.status_code == 409
        assert "has no title options yet" in r.json()["detail"]

    def test_a_pick_lets_the_guest_card_move_and_queues_the_questions(self, api, owner_client, workspace, bare_guest):
        _update(api, bare_guest["id"], title_plan=PLAN)
        url = reverse("review:show_pick_title", kwargs={"workspace_id": workspace.id, "card_id": bare_guest["id"]})
        r = owner_client.post(url, {"title": "The deal that never closed"})
        assert r.status_code == 200 and r.json()["picked_title"] == "The deal that never closed"
        assert _update(api, bare_guest["id"], stage="booked").json()["card"]["stage"] == "booked"
        assert _jobs(bare_guest["id"]) == [("prepare", "queued")]
        claimed = _claim(api)
        assert claimed["card"]["picked_title"] == "The deal that never closed"

    def test_a_title_that_is_not_an_option_is_refused(self, api, owner_client, workspace, bare_guest):
        _update(api, bare_guest["id"], title_plan=PLAN)
        url = reverse("review:show_pick_title", kwargs={"workspace_id": workspace.id, "card_id": bare_guest["id"]})
        r = owner_client.post(url, {"title": "A title I typed myself"})
        assert r.status_code == 422
        assert ShowCard.objects.get(id=bare_guest["id"]).picked_title == ""

    def test_pressing_the_picked_title_again_clears_it(self, api, owner_client, workspace, bare_guest):
        _update(api, bare_guest["id"], title_plan=PLAN)
        url = reverse("review:show_pick_title", kwargs={"workspace_id": workspace.id, "card_id": bare_guest["id"]})
        owner_client.post(url, {"title": "The deal that never closed"})
        owner_client.post(url, {"title": ""})
        assert ShowCard.objects.get(id=bare_guest["id"]).picked_title == ""

    def test_the_mac_cannot_set_the_pick(self, api, bare_guest):
        _update(api, bare_guest["id"], title_plan=PLAN, picked_title="The deal that never closed")
        assert ShowCard.objects.get(id=bare_guest["id"]).picked_title == ""

    def test_new_options_keep_a_pick_they_still_hold_and_clear_one_they_dropped(self, api, bare_guest):
        _update(api, bare_guest["id"], title_plan=PLAN)
        ShowCard.objects.filter(id=bare_guest["id"]).update(picked_title="The deal that never closed")
        _update(api, bare_guest["id"], title_plan={**PLAN, "thumbnail_texts": []})
        assert ShowCard.objects.get(id=bare_guest["id"]).picked_title == "The deal that never closed"
        _update(api, bare_guest["id"], title_plan={**PLAN, "titles": [{"title": "A different title"}]})
        assert ShowCard.objects.get(id=bare_guest["id"]).picked_title == ""

    def test_a_solo_card_can_reach_out_without_a_title_but_not_record(self, api, bare_solo):
        assert _update(api, bare_solo["id"], stage="reach_out").json()["card"]["stage"] == "reach_out"
        r = _update(api, bare_solo["id"], stage="recorded")
        assert r.status_code == 409
        assert "so it can't move to Recorded" in r.json()["detail"]

    def test_a_drag_without_a_pick_answers_with_the_reason(self, api, owner_client, workspace, bare_guest):
        r = _drag(owner_client, workspace, bare_guest["id"], "booked")
        assert r.status_code == 409
        assert r.json()["ok"] is False and "title options" in r.json()["error"]
        assert ShowCard.objects.get(id=bare_guest["id"]).stage == "ideas"

    def test_the_open_card_shows_the_evidence_and_the_options(self, api, owner_client, workspace, bare_guest):
        _update(api, bare_guest["id"], title_plan=PLAN)
        url = reverse("review:show_card", kwargs={"workspace_id": workspace.id, "card_id": bare_guest["id"]})
        html = owner_client.get(url).content.decode()
        assert "Why buyers cut your price in diligence" in html
        assert "8,000 subscribers" in html and "4.0 times the channel" in html
        assert "https://www.youtube.com/watch?v=abc123" in html
        assert "Pick one before you move this card to Booked" in html

    def test_a_card_with_no_qualifying_video_says_so(self, api, owner_client, workspace, bare_guest):
        _update(
            api,
            bare_guest["id"],
            title_plan={"evidence": {"status": "no demand evidence found", "videos": []}, "titles": []},
        )
        url = reverse("review:show_card", kwargs={"workspace_id": workspace.id, "card_id": bare_guest["id"]})
        assert "No demand evidence found" in owner_client.get(url).content.decode()
