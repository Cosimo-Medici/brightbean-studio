# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""An essay's argument, approved before the essay is written (EXE-282, 8 December 2026).

A pick with Essay ticked queues the argument at once, on any day. The Mac claims it as the kind ``argument``, GPT
drafts it, and it waits for the owner on its own page under Essays. He edits it in place or asks GPT for a change;
each draft, edit, and change is a version he can restore. Nothing is written until he presses "Approve argument":
only then can the essay be claimed as a ``write`` job, which carries the approved text. A failed draft shows its
reason with Try again. Posts and tweets that don't introduce an essay never get an argument. Runs against the real
PostgreSQL test database through the real API, with a real key, and the real pages.
"""

from __future__ import annotations

import datetime as dt
import html as html_lib
import re

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import PlatformPost
from apps.review import essay_arguments, essays
from apps.review.models import EssayArgument, EssayArgumentVersion, IdeaOutput, WorkspaceChatMessage

from .test_essays import _essay_idea, _essay_url, _page, _write_essay
from .test_idea_formats import _board, _chat_request, _claim, _column, _formats, _ideas, _move, _weekly
from .test_review import (  # noqa: F401 - pytest fixtures are found by name
    _post_json,
    api,
    bluesky,
    linkedin,
    owner,
    owner_client,
    workspace,
)

DRAFT = (
    "## The claim\n\nThe chip deal is a floor, so Amazon gains either way.\n\n"
    "## The opening\n\nIn 1998, Intel signed a floor with Dell ([Reuters](https://example.com/reuters)).\n\n"
    "## The points, in order\n\n### 1. The floor is $110 billion\n\n"
    '- The floor runs 8 years ([the 10-K](https://example.com/10k): "a term of 8 years")\n\n'
    "## The strongest counterargument\n\nA Bernstein analyst calls it a bet on demand.\n\n"
    "**The answer:** the floor pays either way.\n\n"
    "## The ending\n\nThe floor protects Amazon, not the investors."
)
STRUCTURED = {"claim": "The chip deal is a floor, so Amazon gains either way.", "points": [{"point": "The floor"}]}
CONTEXT = {"sources": [{"name": "the 10-K", "url": "https://example.com/10k", "quote": "a term of 8 years"}]}


def _arg_url(workspace, arg, action=None):
    if action:
        return reverse(
            "review:essay_argument_action",
            kwargs={"workspace_id": workspace.id, "argument_id": arg.id, "action": action},
        )
    return reverse("review:essay_argument", kwargs={"workspace_id": workspace.id, "argument_id": arg.id})


def _argument_job(api):
    job = _claim(api, kinds=["argument"])
    assert job is not None and job["kind"] == "argument"
    return job


def _drafted(api, workspace, owner_client, n=1):
    """Pick an idea as an essay, and do what the Mac does: claim the draft and send GPT's argument."""
    idea_id = _essay_idea(api, owner_client, workspace, n=n)
    job = _argument_job(api)
    r = _post_json(
        api,
        f"/api/v1/review/essay-arguments/{job['argument']['id']}/drafted",
        {"claim_token": job["argument"]["claim_token"], "text": DRAFT, "structured": STRUCTURED, "context": CONTEXT},
    )
    assert r.status_code == 200, r.content
    return idea_id, EssayArgument.objects.get(id=job["argument"]["id"])


@pytest.mark.django_db
class TestThePickDraftsTheArgument:
    def test_a_pick_queues_the_argument_at_once_and_the_mac_claims_it(self, api, owner_client, workspace):
        idea_id = _essay_idea(api, owner_client, workspace)
        out = IdeaOutput.objects.get(idea_id=idea_id)
        arg = EssayArgument.objects.get(output=out)
        assert (arg.status, out.status, out.not_before, _column(idea_id)) == ("drafting", "queued", None, "Writing")
        board = html_lib.unescape(_board(owner_client, workspace))
        line = board.split('data-format="essay"')[1].split("</li>")[0]
        assert "Your Mac drafts the argument within a minute" in line and "Open the argument" in line
        job = _argument_job(api)
        assert job["action"] == "draft" and job["argument"]["id"] == str(arg.id) and job["change"] is None
        assert job["idea"]["id"] == idea_id and job["idea"]["research"]["headline"].startswith("Anthropic story 1")
        assert job["output"]["format"] == "essay"
        arg.refresh_from_db()
        # Checking the sources takes hours on the M1: the claim lasts four.
        assert arg.claim_expires_at - timezone.now() > dt.timedelta(hours=3, minutes=59)
        # One claim at a time, and the essay itself can't be claimed yet.
        assert _claim(api, kinds=["argument"]) is None
        assert _claim(api, kinds=["write"], shared_argument=True, essays=True) is None
        board = html_lib.unescape(_board(owner_client, workspace))
        assert "Your Mac is drafting the argument." in board

    def test_a_discarded_idea_is_never_drafted(self, api, owner_client, workspace):
        idea_id = _essay_idea(api, owner_client, workspace)
        _move(owner_client, workspace, idea_id, "Discarded")
        assert not EssayArgument.objects.exists() and not IdeaOutput.objects.filter(idea_id=idea_id).exists()
        assert _claim(api, kinds=["argument"]) is None

    def test_an_essay_queued_before_arguments_gets_one_when_the_mac_asks(self, api, owner_client, workspace):
        idea_id = _essay_idea(api, owner_client, workspace)
        EssayArgument.objects.all().delete()
        IdeaOutput.objects.filter(idea_id=idea_id).update(not_before=timezone.now() + dt.timedelta(days=5))
        job = _argument_job(api)
        assert job["idea"]["id"] == idea_id and EssayArgument.objects.get().status == "drafting"
        # Approving it lifts the old Monday wait.
        arg = EssayArgument.objects.get()
        _post_json(
            api,
            f"/api/v1/review/essay-arguments/{arg.id}/drafted",
            {"claim_token": job["argument"]["claim_token"], "text": DRAFT},
        )
        essay_arguments.approve(EssayArgument.objects.get(), None)
        assert IdeaOutput.objects.get(idea_id=idea_id).not_before is None
        assert _claim(api, kinds=["write"], essays=True)["idea"]["id"] == idea_id

    def test_an_older_hub_refuses_the_kind_with_422(self, api):
        r = _post_json(api, "/api/v1/review/jobs/claim", {"kinds": ["argument", "paint"]})
        assert r.status_code == 422 and "paint" in r.content.decode() and "argument" in r.content.decode()


@pytest.mark.django_db
class TestTheArgumentWaitsForTheOwner:
    def test_the_draft_is_ready_with_its_version_message_card_and_page(self, api, owner_client, workspace):
        idea_id, arg = _drafted(api, workspace, owner_client)
        assert (arg.status, arg.text, arg.drafted_text, arg.structured, arg.context) == (
            "ready",
            DRAFT,
            DRAFT,
            STRUCTURED,
            CONTEXT,
        )
        assert [(v.number, v.source) for v in arg.versions.all()] == [(1, "draft")]
        assert WorkspaceChatMessage.objects.filter(
            body__contains="is ready for you on the Essays page", body__endswith="until you approve it."
        ).exists()
        # The board's card: "Argument ready for you" with its link. The card stays in Writing.
        board = html_lib.unescape(_board(owner_client, workspace))
        line = board.split('data-format="essay"')[1].split("</li>")[0]
        assert "Argument ready for you." in line and _arg_url(workspace, arg) in line
        assert _column(idea_id) == "Writing"
        # The Essays page lists it as waiting, and the nav counts it.
        listing = _page(owner_client, reverse("review:essays", kwargs={"workspace_id": workspace.id}))
        writing = listing.split('data-essay-group="writing"')[1].split("</section>")[0]
        assert "Argument ready" in writing and _arg_url(workspace, arg) in writing
        assert 'data-essays-waiting title="Essays waiting for you">1<' in listing
        # Its page: the editor, the preview, the chat, the versions, and Approve argument.
        page = _page(owner_client, _arg_url(workspace, arg))
        assert "data-argument-text" in page and "<h2>The claim</h2>" in page and "data-approve-argument" in page
        assert "Nothing is written until you approve it." in page and "Version 1: Drafted by GPT" in page
        assert 'id="argument-change"' in page and "https://example.com/10k" in page
        # No inline handlers, and every script carries the page's nonce: the hosted hub blocks the rest.
        body = page.split("data-argument-page")[1]
        assert not re.search(r"\son[a-z]+=", body)
        assert all("nonce=" in tag or "src=" in tag for tag in re.findall(r"<script[^>]*>", page))

    def test_a_draft_needs_its_claim(self, api, owner_client, workspace):
        _essay_idea(api, owner_client, workspace)
        arg = EssayArgument.objects.get()
        r = _post_json(
            api,
            f"/api/v1/review/essay-arguments/{arg.id}/drafted",
            {"claim_token": "00000000-0000-0000-0000-000000000000", "text": DRAFT},
        )
        assert r.status_code == 409 and EssayArgument.objects.get().status == "drafting"

    def test_the_chat_lists_the_argument_by_its_idea(self, api, owner_client, workspace):
        idea_id, arg = _drafted(api, workspace, owner_client)
        rows = api.get("/api/v1/review/essays").json()["essays"]
        row = next(r for r in rows if r.get("idea_id") == idea_id)
        assert (row["argument_id"], row["argument_state"]) == (str(arg.id), "ready")
        assert row["state_label"] == "Essay: argument ready for you."


@pytest.mark.django_db
class TestApproval:
    def test_no_essay_job_before_approval_and_the_job_carries_the_approved_text(
        self, api, owner, owner_client, workspace
    ):
        idea_id, arg = _drafted(api, workspace, owner_client)
        assert _claim(api, kinds=["write"], shared_argument=True, essays=True) is None
        edited = DRAFT.replace("Amazon gains either way", "Amazon wins either way")
        owner_client.post(_arg_url(workspace, arg, "save"), {"text": edited})
        assert _claim(api, kinds=["write"], shared_argument=True, essays=True) is None
        r = owner_client.post(_arg_url(workspace, arg, "approve"), follow=True)
        assert "Approved. Your Mac writes the essay from this argument" in html_lib.unescape(r.content.decode())
        arg.refresh_from_db()
        assert arg.status == "approved" and arg.approved_by == owner and arg.approved_at is not None
        job = _claim(api, kinds=["write"], shared_argument=True, essays=True)
        assert job["output"]["format"] == "essay" and job["essay_argument"]["text"] == edited
        assert job["essay_argument"]["edited"] is True
        # Approving the argument schedules nothing and writes nothing on the hub.
        assert not essays.Essay.objects.exists() and not PlatformPost.objects.filter(status="scheduled").exists()
        board = html_lib.unescape(_board(owner_client, workspace))
        assert "Argument approved, essay being written." in board
        page = _page(owner_client, _arg_url(workspace, arg))
        assert "data-approve-argument" not in page and "This argument is approved" in page
        # An approved argument no longer changes.
        again = owner_client.post(_arg_url(workspace, arg, "save"), {"text": "New"}, follow=True)
        assert "This argument is approved, so it no longer changes." in html_lib.unescape(again.content.decode())

    def test_approve_is_refused_while_drafting_or_changing(self, api, owner, owner_client, workspace):
        _essay_idea(api, owner_client, workspace)
        arg = EssayArgument.objects.get()
        with pytest.raises(essay_arguments.ReviewError, match="drafting this argument"):
            essay_arguments.approve(arg, owner)
        _post_json(
            api,
            f"/api/v1/review/essay-arguments/{arg.id}/drafted",
            {"claim_token": _argument_job(api)["argument"]["claim_token"], "text": DRAFT},
        )
        essay_arguments.request_change(EssayArgument.objects.get(), "Shorter", owner)
        with pytest.raises(essay_arguments.ReviewError, match="GPT is changing this argument"):
            essay_arguments.approve(EssayArgument.objects.get(), owner)

    def test_the_chat_approves_the_argument_for_an_idea(self, api, owner_client, workspace):
        _idea_id, arg = _drafted(api, workspace, owner_client)
        request_id = _chat_request(owner_client, api, workspace, "approve the argument for 1")
        r = _post_json(api, f"/api/v1/review/chat/essay-arguments/{arg.id}/approve", {"request_id": request_id})
        assert r.status_code == 200, r.content
        assert "Nothing is scheduled." in r.json()["outcome"] and r.json()["argument"]["status"] == "approved"
        again = _post_json(api, f"/api/v1/review/chat/essay-arguments/{arg.id}/approve", {"request_id": request_id})
        assert again.status_code == 409 and "approved" in again.content.decode()

    def test_the_essay_page_keeps_the_approved_argument_folded(self, api, owner_client, workspace, linkedin):
        idea_id, arg = _drafted(api, workspace, owner_client)
        essay_arguments.approve(arg, None)
        essay, _, _ = _write_essay(api, linkedin, workspace, idea_id)
        page = _page(owner_client, _essay_url(workspace, essay))
        folded = page.split("data-approved-argument")[1].split("</details>")[0]
        assert "The approved argument" in folded and "<h2>The claim</h2>" in folded
        assert _arg_url(workspace, arg) in folded
        arg_page = _page(owner_client, _arg_url(workspace, arg))
        assert "Essay written" in arg_page and _essay_url(workspace, essay) in arg_page
        # The Essays page no longer lists it among those being written.
        listing = _page(owner_client, reverse("review:essays", kwargs={"workspace_id": workspace.id}))
        assert _arg_url(workspace, arg) not in listing.split('data-essay-group="writing"')[1].split("</section>")[0]


@pytest.mark.django_db
class TestDirectEditsAndVersions:
    def test_an_edit_saves_a_version_with_its_checks_and_any_version_restores(
        self, api, owner, owner_client, workspace
    ):
        _idea_id, arg = _drafted(api, workspace, owner_client)
        same = owner_client.post(_arg_url(workspace, arg, "save"), {"text": DRAFT}, follow=True)
        assert "Nothing changed." in html_lib.unescape(same.content.decode())
        assert arg.versions.count() == 1
        edited = DRAFT.replace("## The ending\n\nThe floor protects Amazon, not the investors.", "") + "\n\nIt is 42."
        r = owner_client.post(_arg_url(workspace, arg, "save"), {"text": edited}, follow=True)
        page = html_lib.unescape(r.content.decode())
        arg.refresh_from_db()
        assert arg.text == edited.strip() and arg.drafted_text == DRAFT and arg.status == "ready"
        v2 = arg.versions.get(number=2)
        assert v2.source == "edit" and v2.created_by == owner
        assert any('"The ending"' in w for w in v2.warnings) and any("42" in w for w in v2.warnings)
        # The page shows the warnings, which never block approval, and the edit.
        assert "You can still approve." in page and "Edited by you" in page and "data-approve-argument" in page
        assert "Version 2: Edited by you" in page
        # Restoring GPT's draft makes it the present text, as a new version.
        v1 = arg.versions.get(number=1)
        owner_client.post(_arg_url(workspace, arg, "restore"), {"version": str(v1.id)})
        arg.refresh_from_db()
        assert arg.text == DRAFT and [v.source for v in arg.versions.all()] == ["draft", "edit", "restore"]
        assert arg.versions.get(number=3).note == "Version 1"
        refused = owner_client.post(_arg_url(workspace, arg, "restore"), {"version": str(v1.id)}, follow=True)
        assert "That version is the present text." in html_lib.unescape(refused.content.decode())

    def test_the_preview_renders_what_the_owner_types_sanitized(self, api, owner_client, workspace):
        _idea_id, arg = _drafted(api, workspace, owner_client)
        url = reverse("review:essay_argument_preview", kwargs={"workspace_id": workspace.id, "argument_id": arg.id})
        html = owner_client.post(url, {"text": "## The claim\n\n<script>x</script> **bold**"}).content.decode()
        assert "<h2>The claim</h2>" in html and "<strong>bold</strong>" in html and "<script>" not in html


@pytest.mark.django_db
class TestRevisions:
    def test_a_change_goes_to_gpt_with_the_edited_text_and_comes_back(self, api, owner, owner_client, workspace):
        _idea_id, arg = _drafted(api, workspace, owner_client)
        edited = DRAFT.replace("In 1998, Intel", "In 1998, Intel famously")
        owner_client.post(_arg_url(workspace, arg, "save"), {"text": edited})
        r = owner_client.post(_arg_url(workspace, arg, "change"), {"body": "Answer the bulls harder"}, follow=True)
        page = html_lib.unescape(r.content.decode())
        assert "GPT makes the change on your Mac." in page and "Being revised" in page
        assert "data-approve-argument" not in page and "data-argument-text" not in page
        board = html_lib.unescape(_board(owner_client, workspace))
        assert "Your Mac is revising the argument." in board
        job = _argument_job(api)
        assert job["action"] == "revise" and job["change"] == "Answer the bulls harder"
        # GPT gets the present text, the owner's direct edit included.
        assert job["argument"]["text"] == edited
        revised = edited.replace("calls it a bet on demand", "calls it a bet on demand, and is wrong")
        url = f"/api/v1/review/essay-arguments/{arg.id}/revised"
        no_reply = _post_json(api, url, {"claim_token": job["argument"]["claim_token"], "text": revised, "reply": ""})
        assert no_reply.status_code == 422
        ok = _post_json(
            api,
            url,
            {"claim_token": job["argument"]["claim_token"], "text": revised, "reply": "I answered the bulls."},
        )
        assert ok.status_code == 200, ok.content
        arg.refresh_from_db()
        assert (arg.status, arg.text, arg.drafted_text, arg.change_reply) == (
            "ready",
            revised,
            revised,
            "I answered the bulls.",
        )
        assert [v.source for v in arg.versions.all()] == ["draft", "edit", "revision"]
        assert WorkspaceChatMessage.objects.filter(body__endswith="is changed: I answered the bulls.").exists()
        page = _page(owner_client, _arg_url(workspace, arg))
        assert "Last change:" in page and "I answered the bulls." in page and "data-approve-argument" in page

    def test_a_change_that_wasnt_made_leaves_the_argument_as_it_was(self, api, owner, owner_client, workspace):
        _idea_id, arg = _drafted(api, workspace, owner_client)
        essay_arguments.request_change(arg, "Use a 2027 forecast", owner)
        job = _argument_job(api)
        r = _post_json(
            api,
            f"/api/v1/review/essay-arguments/{arg.id}/fail",
            {"claim_token": job["argument"]["claim_token"], "reason": "No source has a 2027 forecast."},
        )
        assert r.status_code == 200, r.content
        arg.refresh_from_db()
        assert (arg.status, arg.text, arg.change_note) == ("ready", DRAFT, "No source has a 2027 forecast.")
        assert IdeaOutput.objects.get(id=arg.output_id).status == "queued"
        page = _page(owner_client, _arg_url(workspace, arg))
        assert "The last change wasn't made: No source has a 2027 forecast." in page

    def test_the_chat_sends_a_change(self, api, owner_client, workspace):
        _idea_id, arg = _drafted(api, workspace, owner_client)
        request_id = _chat_request(owner_client, api, workspace, "make the argument's ending sharper")
        r = _post_json(
            api,
            f"/api/v1/review/chat/essay-arguments/{arg.id}/change",
            {"request_id": request_id, "body": "Make the ending sharper"},
        )
        assert r.status_code == 200, r.content
        assert EssayArgument.objects.get(id=arg.id).change_request == "Make the ending sharper"
        busy = _post_json(
            api, f"/api/v1/review/chat/essay-arguments/{arg.id}/change", {"request_id": request_id, "body": "More"}
        )
        assert busy.status_code == 409


@pytest.mark.django_db
class TestAFailedDraft:
    def test_the_reason_shows_with_try_again_and_try_again_drafts_it_again(self, api, owner_client, workspace):
        idea_id = _essay_idea(api, owner_client, workspace)
        job = _argument_job(api)
        reason = "Only 3 quoted facts were found on their pages; an essay needs 5."
        r = _post_json(
            api,
            f"/api/v1/review/essay-arguments/{job['argument']['id']}/fail",
            {"claim_token": job["argument"]["claim_token"], "reason": reason},
        )
        assert r.status_code == 200, r.content
        arg = EssayArgument.objects.get()
        out = IdeaOutput.objects.get(idea_id=idea_id)
        assert (arg.status, arg.failure_reason) == ("failed", reason)
        assert (out.status, out.failure_reason, out.failed_step) == ("failed", reason, "essay_argument")
        assert WorkspaceChatMessage.objects.filter(body__contains="wasn't drafted", body__endswith="page.").exists()
        # The card: the reason and Try again, as for any format that wasn't written.
        board = html_lib.unescape(_board(owner_client, workspace))
        line = board.split('data-format="essay"')[1].split("</li>")[0]
        assert f"Argument not drafted: {reason}" in line and "Try again" in line
        # The argument's page: the reason and Try again.
        page = _page(owner_client, _arg_url(workspace, arg))
        assert f"The argument wasn't drafted: {reason}" in page and "data-argument-retry" in page
        r = owner_client.post(_arg_url(workspace, arg, "retry"), follow=True)
        assert "Your Mac drafts the argument again" in html_lib.unescape(r.content.decode())
        arg.refresh_from_db()
        out.refresh_from_db()
        assert (arg.status, arg.failure_reason, out.status, out.failed_step) == ("drafting", "", "queued", None)
        assert _argument_job(api)["action"] == "draft"

    def test_a_failed_shared_argument_fails_the_draft_and_try_again_drafts_it(self, api, owner_client, workspace):
        idea_id = _essay_idea(api, owner_client, workspace)
        _argument_job(api)
        r = _post_json(
            api,
            f"/api/v1/review/ideas/{idea_id}/argument",
            {"status": "failed", "reason": "No source backs the claim."},
        )
        assert r.status_code == 200, r.content
        arg = EssayArgument.objects.get()
        assert (arg.status, arg.failure_reason, arg.claim_token) == ("failed", "No source backs the claim.", None)
        assert IdeaOutput.objects.get(idea_id=idea_id).status == "failed"
        url = reverse(
            "composer:idea_output_retry", kwargs={"workspace_id": workspace.id, "idea_id": idea_id, "fmt": "essay"}
        )
        owner_client.post(url, HTTP_HX_REQUEST="true")
        assert EssayArgument.objects.get().status == "drafting" and _argument_job(api)["action"] == "draft"

    def test_the_card_try_again_drafts_it_again(self, api, owner_client, workspace):
        idea_id = _essay_idea(api, owner_client, workspace)
        job = _argument_job(api)
        _post_json(
            api,
            f"/api/v1/review/essay-arguments/{job['argument']['id']}/fail",
            {"claim_token": job["argument"]["claim_token"], "reason": "GPT stopped."},
        )
        url = reverse(
            "composer:idea_output_retry", kwargs={"workspace_id": workspace.id, "idea_id": idea_id, "fmt": "essay"}
        )
        assert owner_client.post(url, HTTP_HX_REQUEST="true").status_code == 200
        assert EssayArgument.objects.get().status == "drafting"
        assert _argument_job(api)["argument"]["id"] == job["argument"]["id"]

    def test_an_essay_that_failed_after_approval_is_written_again_from_the_same_argument(
        self, api, owner_client, workspace
    ):
        idea_id, arg = _drafted(api, workspace, owner_client)
        essay_arguments.approve(arg, None)
        job = _claim(api, kinds=["write"], essays=True)
        _post_json(
            api,
            f"/api/v1/review/outputs/{job['output']['id']}/fail",
            {"claim_token": job["output"]["claim_token"], "reason": "GPT stopped."},
        )
        url = reverse(
            "composer:idea_output_retry", kwargs={"workspace_id": workspace.id, "idea_id": idea_id, "fmt": "essay"}
        )
        owner_client.post(url, HTTP_HX_REQUEST="true")
        assert EssayArgument.objects.get().status == "approved"
        assert _claim(api, kinds=["argument"]) is None
        assert _claim(api, kinds=["write"], essays=True)["essay_argument"]["id"] == str(arg.id)


@pytest.mark.django_db
class TestPostsAndTweetsAreUnaffected:
    def test_a_post_and_a_tweet_get_no_argument_and_write_as_before(self, api, owner_client, workspace):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        assert _formats(owner_client, workspace, idea_id, ["linkedin", "tweet"]).status_code == 200
        _move(owner_client, workspace, idea_id, "Write these")
        outs = {o.format: o for o in IdeaOutput.objects.filter(idea_id=idea_id)}
        assert set(outs) == {"linkedin", "tweet"} and not EssayArgument.objects.exists()
        assert _claim(api, kinds=["argument"]) is None
        # The tweet is a write job as before; a Mac that doesn't share the argument gets it at once.
        job = _claim(api, kinds=["write"])
        assert job["output"]["format"] == "tweet" and "essay_argument" not in job
        board = html_lib.unescape(_board(owner_client, workspace))
        assert "Open the argument" not in board and not EssayArgumentVersion.objects.exists()
