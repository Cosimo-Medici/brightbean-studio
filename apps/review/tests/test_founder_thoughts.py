# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""Founder Thoughts: one idea written as a LinkedIn post, a tweet, and a video script (EXE-329).

Runs against the real PostgreSQL test database, through the real API with a real key and the real pages. The Mac
is played by the test: it claims jobs, writes, reports, and downloads the recording the way the contract says.
"""

from __future__ import annotations

import json
import re
from html import escape

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import Idea
from apps.media_library.models import MediaAsset
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.review import ideas, thoughts
from apps.review.models import IdeaOutput, ThoughtScript, Tweet, WorkspaceChatMessage

from .test_idea_formats import _board, _chat_move, _claim, _column, _daily, _ideas, _move, _weekly
from .test_review import (  # noqa: F401 - pytest fixtures are found by name
    _post_json,
    _submit,
    _submit_payload,
    api,
    bluesky,
    linkedin,
    owner,
    owner_client,
    workspace,
)
from .test_shared_argument import _report, _written_post

MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 2048
FOLDER = "/Users/owner/Library/Application Support/cosimo-content/ideas/the-thought"
MAC = {"shared_argument": True, "scripts": True}


def _fresh(idea_id):
    return (
        Idea.objects.select_related("group", "review_idea", "workspace")
        .prefetch_related("outputs", "essays__piece_jobs")
        .get(id=idea_id)
    )


def _thought(api, owner_client, workspace, n=1, *, pick=True):
    """A Founder Thought from the research, dragged to Write these as the owner does."""
    rows = _ideas(
        api,
        f"2026-12-14-{n}",
        [
            _daily(
                n,
                pipeline="thought",
                surprise_url=f"https://example.com/10q-{n}",
                angle=f"The demand is {n} buyers.",
                news_date="2026-12-16",
                expires_on="2027-01-31",
                suggested_formats=["linkedin", "tweet"],
            )
        ],
        "daily",
    )
    idea_id = rows[0]["id"]
    if pick:
        assert _move(owner_client, workspace, idea_id, "Write these").status_code == 200
    return idea_id


def _outs(idea_id):
    return {o.format: o for o in IdeaOutput.objects.filter(idea_id=idea_id)}


def _statuses(idea_id):
    return {f: o.status for f, o in _outs(idea_id).items()}


def _script_row(**extra):
    return {
        "title": "Two customers, 39 percent",
        "hook": "Nvidia's demand story is two buyers.",
        "body": "Nvidia's demand story is two buyers. " + "Two customers made 39 percent of revenue. " * 10,
        "on_screen": ["39%", "Two buyers"],
        "estimated_seconds": 40,
        "sources": [{"label": "10-Q", "url": "https://example.com/10q"}],
        "context": {"take": "The demand is two buyers."},
        **extra,
    }


def _write_script(api, job, **extra):
    body = {"claim_token": job["output"]["claim_token"], "script": _script_row(**extra), "written_from": "argument"}
    r = _post_json(api, f"/api/v1/review/outputs/{job['output']['id']}/script", body)
    assert r.status_code == 200, r.content
    return r.json()


def _write_tweet_for(api, job):
    body = {
        "claim_token": job["output"]["claim_token"],
        "tweet": {"text": "Two buyers took 39% of Nvidia's revenue.", "max_chars": 280, "context": {"fact": "39%"}},
        "written_from": "argument",
    }
    r = _post_json(api, f"/api/v1/review/outputs/{job['output']['id']}/tweet", body)
    assert r.status_code == 200, r.content
    return r.json()


def _written_thought(api, owner_client, workspace, linkedin):
    """A Founder Thought with all three pieces written, the way a new Mac writes them."""
    idea_id = _thought(api, owner_client, workspace)
    _written_post(api, owner_client, workspace, linkedin, idea_id)
    _report(api, idea_id, "passed", folder=FOLDER)
    tweet_job = _claim(api, kinds=["write"], **MAC)
    assert tweet_job["output"]["format"] == "tweet"
    _write_tweet_for(api, tweet_job)
    script_job = _claim(api, kinds=["write"], **MAC)
    assert script_job["output"]["format"] == "script"
    _write_script(api, script_job)
    return idea_id


def _url(name, workspace, idea_id=None, **kw):
    kwargs = {"workspace_id": workspace.id, **({"idea_id": idea_id} if idea_id else {}), **kw}
    return reverse(f"review:{name}", kwargs=kwargs)


def _client_for(workspace, role, email):
    user = User.objects.create_user(email=email, password="x-pass-123", name="U", tos_accepted_at=timezone.now())
    OrgMembership.objects.filter(user=user).delete()
    OrgMembership.objects.create(user=user, organization=workspace.organization, org_role="member")
    WorkspaceMembership.objects.filter(user=user).delete()
    WorkspaceMembership.objects.create(user=user, workspace=workspace, workspace_role=role)
    client = Client()
    client.force_login(user)
    return client


# ---------------------------------------------------------------------------
# The pipeline and its board
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestThePipeline:
    def test_research_submits_a_thought_and_it_shows_only_on_its_own_board(self, api, owner_client, workspace):
        rows = _ideas(api, "2026-12-14-am", [_daily(1, pipeline="thought")], "daily")
        assert rows[0]["pipeline"] == "thought" and rows[0]["origin"] == "daily"
        assert rows[0]["columns"] == {"thought": "Ideas"}
        assert "Nvidia story 1" in _board(owner_client, workspace, "thought")
        for other in ("linkedin", "essay"):
            assert "Nvidia story 1" not in _board(owner_client, workspace, other)
        # The origin rules stay the same: a weekly thought reads as the Sunday research.
        weekly = _ideas(api, "2026-12-07", [_weekly(1, pipeline="thought")])[0]
        assert weekly["origin"] == "weekly"
        page = owner_client.get(reverse("composer:ideas_thoughts", kwargs={"workspace_id": workspace.id}))
        assert page.status_code == 200 and "Sunday research" in page.content.decode()

    def test_the_digest_names_the_type_and_the_three_pieces(self, api, workspace):
        _ideas(api, "2026-12-14-am", [_daily(1, pipeline="thought"), _daily(2, pipeline="linkedin")], "daily")
        digest = WorkspaceChatMessage.objects.filter(workspace=workspace, role="agent").latest("created_at").body
        assert "Nvidia story 1 (Founder Thought)" in digest and "Nvidia story 2 (LinkedIn post)" in digest
        assert 'A Founder Thought writes a LinkedIn post, a tweet, and a video script together, so "write 2"' in digest

    def test_the_founder_thoughts_digest_names_the_week_and_the_board_not_the_batch_label(self, api, workspace):
        _ideas(api, "2026-12-21-thoughts", [_weekly(n, pipeline="thought") for n in (1, 2, 3, 4, 5)])
        digest = WorkspaceChatMessage.objects.filter(workspace=workspace, role="agent").latest("created_at").body
        assert digest.startswith(
            "5 Founder Thoughts ideas for the week of 2026-12-21 are at the top of the Founder Thoughts board."
        )
        assert "-thoughts" not in digest

    def test_pipelines_are_a_list_of_objects_with_a_key_as_the_mac_reads_them(self, api):
        from apps.review import ideas as ideas_module

        info = ideas_module.pipeline_info()
        assert isinstance(info, list) and all(set(p) == {"key", "label", "writes"} for p in info)
        thought = next(p for p in info if p["key"] == "thought")
        assert thought["writes"] == ["linkedin", "tweet", "script"]
        listed = api.get("/api/v1/review/ideas").json()["pipelines"]
        assert listed == info

    def test_an_unknown_pipeline_is_refused_and_thought_is_listed(self, api):
        r = _post_json(
            api,
            "/api/v1/review/ideas",
            {"batch": "2026-12-14-am", "origin": "daily", "ideas": [_daily(1, pipeline="x")]},
        )
        assert r.status_code == 422 and "thought" in r.content.decode()
        listed = api.get("/api/v1/review/ideas").json()
        assert listed["pipelines"][0] == {
            "key": "thought",
            "label": "Founder Thought",
            "writes": ["linkedin", "tweet", "script"],
        }
        assert [f["key"] for f in listed["formats"]] == ["essay", "linkedin", "tweet"]

    def test_a_new_idea_the_type_select_and_a_tag_filter_work_on_the_thoughts_board(self, owner_client, workspace):
        create = reverse("composer:idea_create", kwargs={"workspace_id": workspace.id})
        r = owner_client.post(
            create,
            {"title": "My own thought", "tags": "Anthropic", "pipeline": "thought"},
            HTTP_ACCEPT="application/json",
        )
        assert r.status_code == 200, r.content
        idea = Idea.objects.get(title="My own thought")
        assert ideas.pipeline_of(idea) == "thought" and ideas.origin_of(idea.review_idea) == "owner"
        assert "My own thought" in _board(owner_client, workspace, "thought")
        assert "My own thought" not in _board(owner_client, workspace, "linkedin")
        filtered = owner_client.get(
            reverse("composer:idea_board", kwargs={"workspace_id": workspace.id}),
            {"pipeline": "thought", "tag": "Nope"},
        ).content.decode()
        assert "My own thought" not in filtered
        # The Type select moves an idea with no work between a thought and any other type.
        edit = reverse("composer:idea_edit", kwargs={"workspace_id": workspace.id, "idea_id": idea.id})
        assert (
            owner_client.post(edit, {"title": "My own thought", "type": "essay"}, HTTP_HX_REQUEST="true").status_code
            == 204
        )
        assert ideas.pipeline_of(_fresh(idea.id)) == "essay"
        assert (
            owner_client.post(edit, {"title": "My own thought", "type": "thought"}, HTTP_HX_REQUEST="true").status_code
            == 204
        )
        assert ideas.pipeline_of(_fresh(idea.id)) == "thought"

    def test_the_navigation_lists_founder_thoughts_first_among_the_types(self, owner_client, workspace):
        html = owner_client.get(reverse("calendar:calendar", kwargs={"workspace_id": workspace.id})).content.decode()
        keys = re.findall(r'data-nav="([a-z-]+)"', html)
        assert keys.index("founder-thoughts") < keys.index("essays") < keys.index("linkedin-posts")
        board = owner_client.get(
            reverse("composer:ideas_thoughts", kwargs={"workspace_id": workspace.id})
        ).content.decode()
        assert 'data-tab="ideas"' in board and 'data-tab="review"' in board
        assert re.search(r'data-nav="founder-thoughts" class="mb-1 sidebar-nav-item active"', board)


# ---------------------------------------------------------------------------
# The pick
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestThePick:
    def test_a_drag_to_write_these_queues_the_three_pieces_from_one_argument(self, api, owner_client, workspace):
        idea_id = _thought(api, owner_client, workspace)
        outs = _outs(idea_id)
        assert set(outs) == {"linkedin", "tweet", "script"}
        assert all(o.status == "queued" and o.uses_argument is True for o in outs.values())
        assert _column(idea_id) == "Write these"
        # The post is written through a chat request that names the idea, as every post is.
        assert outs["linkedin"].request_id is not None

    def test_a_chat_pick_of_a_thought_queues_all_three_whatever_types_it_names(self, api, owner_client, workspace):
        idea_id = _thought(api, owner_client, workspace, pick=False)
        body = _chat_move(owner_client, api, workspace, idea_id, "write 1", None)
        assert sorted(o["format"] for o in body["outputs"]) == ["linkedin", "script", "tweet"]
        # Naming one type doesn't change the idea's own type or drop a piece.
        other = _thought(api, owner_client, workspace, 2, pick=False)
        _chat_move(owner_client, api, workspace, other, "write 2 as a tweet", ["tweet"])
        assert set(_outs(other)) == {"linkedin", "tweet", "script"} and ideas.pipeline_of(_fresh(other)) == "thought"

    def test_the_pieces_stay_off_the_post_and_tweet_ideas_boards(self, api, owner_client, workspace):
        idea_id = _thought(api, owner_client, workspace)
        idea = _fresh(idea_id)
        assert ideas.board_column(idea, "thought") == "Write these"
        assert ideas.board_column(idea, "linkedin") is None and ideas.board_column(idea, "tweet") is None
        for other in ("linkedin", "tweet"):
            assert "Nvidia story 1" not in _board(owner_client, workspace, other)
        assert "Nvidia story 1" in _board(owner_client, workspace, "thought")

    def test_a_drag_to_discarded_sets_aside_all_three_pieces_that_have_not_started(self, api, owner_client, workspace):
        idea_id = _thought(api, owner_client, workspace)
        assert _move(owner_client, workspace, idea_id, "Discarded").status_code == 200
        assert _outs(idea_id) == {} and _column(idea_id) == "Discarded"
        assert _claim(api, kinds=["write"], **MAC) is None and _claim(api, kinds=["chat"]) is None
        assert "Nvidia story 1" in _board(owner_client, workspace, "thought")

    def test_a_discard_while_the_script_is_claimed_adds_no_script(self, api, owner_client, workspace):
        idea_id = _thought(api, owner_client, workspace)
        _report(api, idea_id, "passed", folder=FOLDER)
        _claim(api, kinds=["chat"])
        job = _claim(api, kinds=["write"], scripts=True)
        assert job["output"]["format"] in ("tweet", "script")
        while job["output"]["format"] != "script":
            job = _claim(api, kinds=["write"], scripts=True)
        _move(owner_client, workspace, idea_id, "Discarded")
        body = {"claim_token": job["output"]["claim_token"], "script": _script_row()}
        r = _post_json(api, f"/api/v1/review/outputs/{job['output']['id']}/script", body)
        assert r.status_code == 409 and not ThoughtScript.objects.exists()

    def test_an_idea_can_be_moved_back_and_picked_again(self, api, owner_client, workspace):
        idea_id = _thought(api, owner_client, workspace)
        _move(owner_client, workspace, idea_id, "Discarded")
        _move(owner_client, workspace, idea_id, "Write these")
        assert set(_outs(idea_id)) == {"linkedin", "tweet", "script"}


# ---------------------------------------------------------------------------
# The Mac, old and new
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestTheMac:
    def test_a_mac_without_scripts_never_receives_a_script_or_a_video_job(self, api, owner_client, workspace, linkedin):
        idea_id = _written_thought(api, owner_client, workspace, linkedin)
        # Everything the new Mac wrote is on the hub. Queue more work of each new kind.
        script = ThoughtScript.objects.get(idea_id=idea_id)
        thoughts.request_change(script, "Shorter.")
        asset = MediaAsset.objects.create(
            organization=workspace.organization,
            workspace=workspace,
            file="test/r.mp4",
            filename="r.mp4",
            media_type="video",
            mime_type="video/mp4",
            file_size=10,
        )
        thoughts.add_recording(ThoughtScript.objects.get(id=script.id), asset)
        # Asking for every kind, or for the new kinds by name, gets nothing without the flag.
        assert _claim(api) is None
        assert _claim(api, kinds=["script", "video"]) is None
        assert _claim(api, kinds=["write", "script", "video"], shared_argument=True, essays=True) is None
        # The same Mac with the flag gets them.
        assert _claim(api, kinds=["script"], scripts=True)["kind"] == "script"
        assert _claim(api, kinds=["video"], scripts=True)["kind"] == "video"

    def test_an_old_mac_gets_the_post_and_the_tweet_and_the_script_waits(self, api, owner_client, workspace, linkedin):
        idea_id = _thought(api, owner_client, workspace)
        _written_post(api, owner_client, workspace, linkedin, idea_id)
        # The old Mac sends no scripts flag, and may send the older flags.
        for flags in ({}, {"shared_argument": True, "essays": True}):
            if flags:
                _report(api, idea_id, "passed", folder=FOLDER)
            job = _claim(api, kinds=["write"], **flags)
            if job is not None:
                assert job["output"]["format"] == "tweet"
                _write_tweet_for(api, job)
        assert _claim(api, kinds=["write"], shared_argument=True, essays=True) is None
        assert _statuses(idea_id) == {"linkedin": "written", "tweet": "written", "script": "queued"}
        # The card stays in Write these, because its least finished piece is queued, and the page says why.
        assert _column(idea_id) == "Write these"
        assert "the script waits" in _board(owner_client, workspace, "thought")
        page = owner_client.get(_url("thought", workspace, idea_id)).content.decode()
        assert "Until it has the update, the script waits" in page and "The post and the tweet don't wait" in page
        # An old Mac's tweet submission behaved as it does today: a tweet on the Tweets page.
        assert Tweet.objects.filter(workspace=workspace, idea_output__idea_id=idea_id).count() == 1

    def test_the_script_waits_for_the_shared_argument_like_the_tweet(self, api, owner_client, workspace, linkedin):
        idea_id = _thought(api, owner_client, workspace)
        _claim(api, kinds=["chat"])
        _report(api, idea_id, "running", folder=FOLDER)
        assert _claim(api, kinds=["write"], **MAC) is None
        assert "Waits for the sources and the argument." in _board(owner_client, workspace, "thought")
        _report(api, idea_id, "passed", folder=FOLDER)
        formats = {
            _claim(api, kinds=["write"], **MAC)["output"]["format"],
            _claim(api, kinds=["write"], **MAC)["output"]["format"],
        }
        assert formats == {"tweet", "script"}

    def test_the_script_arrives_with_its_fields_and_is_repeat_safe(self, api, owner_client, workspace, linkedin):
        idea_id = _written_thought(api, owner_client, workspace, linkedin)
        script = ThoughtScript.objects.get(idea_id=idea_id)
        assert (script.title, script.hook) == ("Two customers, 39 percent", "Nvidia's demand story is two buyers.")
        assert script.on_screen == ["39%", "Two buyers"] and script.estimated_seconds == 40
        assert script.sources == [{"label": "10-Q", "url": "https://example.com/10q"}]
        assert script.context == {"take": "The demand is two buyers."}
        assert _outs(idea_id)["script"].written_from == "argument"
        again = _post_json(
            api,
            f"/api/v1/review/outputs/{_outs(idea_id)['script'].id}/script",
            {"claim_token": "8f1d1f64-9d4e-4f55-a04e-0a2f0b1f3a11", "script": _script_row(title="Other")},
        )
        assert again.status_code == 409
        assert ThoughtScript.objects.filter(idea_id=idea_id).count() == 1

    def test_the_script_api_refuses_bad_input_with_a_reason(self, api, owner_client, workspace):
        idea_id = _thought(api, owner_client, workspace)
        _claim(api, kinds=["chat"])
        _report(api, idea_id, "passed", folder=FOLDER)
        job = _claim(api, kinds=["write"], scripts=True)
        while job["output"]["format"] != "script":
            job = _claim(api, kinds=["write"], scripts=True)
        path = f"/api/v1/review/outputs/{job['output']['id']}/script"
        token = job["output"]["claim_token"]
        for bad, reason in (
            ({"title": "", "body": "Words."}, "no title"),
            ({"title": "T", "body": "  "}, "no words to read"),
            ({"title": "T", "body": "Words.", "estimated_seconds": "soon"}, "whole number"),
            ({"title": "T", "body": "Words.", "on_screen": "text"}, "list of short lines"),
        ):
            r = _post_json(api, path, {"claim_token": token, "script": bad})
            assert r.status_code == 422 and reason in r.content.decode(), (bad, r.content)
        assert (
            _post_json(
                api, path, {"claim_token": "8f1d1f64-9d4e-4f55-a04e-0a2f0b1f3a11", "script": _script_row()}
            ).status_code
            == 409
        )
        assert not ThoughtScript.objects.exists()
        # The first valid call succeeds, and a repeat returns the same output.
        assert _post_json(api, path, {"claim_token": token, "script": _script_row()}).status_code == 200
        assert _post_json(api, path, {"claim_token": token, "script": _script_row()}).status_code == 200
        assert ThoughtScript.objects.count() == 1


# ---------------------------------------------------------------------------
# Failures and the column rule
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestFailuresAndColumns:
    def test_a_failed_argument_fails_all_three_with_one_reason_and_one_try_again(self, api, owner_client, workspace):
        idea_id = _thought(api, owner_client, workspace)
        _claim(api, kinds=["chat"])
        _report(api, idea_id, "running", folder=FOLDER)
        reason = "The sources and the argument didn't pass: the quote isn't on its page."
        _report(api, idea_id, "failed", folder=FOLDER, reason=reason)
        outs = _outs(idea_id)
        assert {o.status for o in outs.values()} == {"failed"} and {o.failure_reason for o in outs.values()} == {reason}
        assert {o.failed_step for o in outs.values()} == {"argument"}
        assert _column(idea_id) == "Write these"
        page = owner_client.get(_url("thought", workspace, idea_id)).content.decode()
        assert page.count(escape(reason)) >= 3 and page.count('data-piece-retry="') == 3
        # One Try again queues the three together, and clears the gate's result.
        r = owner_client.post(_url("thought_script_action", workspace, idea_id, action="retry"), {"format": "tweet"})
        assert r.status_code == 302
        assert _statuses(idea_id) == {"linkedin": "queued", "tweet": "queued", "script": "queued"}
        assert ideas.pipeline_of(_fresh(idea_id)) == "thought"
        assert _fresh(idea_id).review_idea.argument_status is None

    def test_each_piece_can_fail_alone_with_its_own_try_again(self, api, owner_client, workspace, linkedin):
        idea_id = _thought(api, owner_client, workspace)
        _written_post(api, owner_client, workspace, linkedin, idea_id)
        _report(api, idea_id, "passed", folder=FOLDER)
        tweet_job = _claim(api, kinds=["write"], **MAC)
        script_job = _claim(api, kinds=["write"], **MAC)
        assert {tweet_job["output"]["format"], script_job["output"]["format"]} == {"tweet", "script"}
        # The script fails alone. The tweet is still written, and the post stays written.
        for job in (tweet_job, script_job):
            if job["output"]["format"] == "script":
                r = _post_json(
                    api,
                    f"/api/v1/review/outputs/{job['output']['id']}/fail",
                    {"claim_token": job["output"]["claim_token"], "reason": "GPT returned no script."},
                )
                assert r.status_code == 200
            else:
                _write_tweet_for(api, job)
        assert _statuses(idea_id) == {"linkedin": "written", "tweet": "written", "script": "failed"}
        assert _column(idea_id) == "Write these"
        page = owner_client.get(_url("thought", workspace, idea_id)).content.decode()
        assert "Not written: GPT returned no script." in page and page.count('data-piece-retry="') == 1
        owner_client.post(_url("thought_script_action", workspace, idea_id, action="retry"), {"format": "script"})
        assert _statuses(idea_id) == {"linkedin": "written", "tweet": "written", "script": "queued"}
        # The tweet fails alone, on its own claim.
        idea2 = _thought(api, owner_client, workspace, 2)
        _report(api, idea2, "passed", folder=FOLDER)
        _claim(api, kinds=["chat"])
        job = None
        for _ in range(6):
            candidate = _claim(api, kinds=["write"], scripts=True)
            if candidate and candidate["idea"]["id"] == idea2 and candidate["output"]["format"] == "tweet":
                job = candidate
                break
        assert job is not None
        _post_json(
            api,
            f"/api/v1/review/outputs/{job['output']['id']}/fail",
            {"claim_token": job["output"]["claim_token"], "reason": "The tweet check failed."},
        )
        statuses = _statuses(idea2)
        assert statuses["tweet"] == "failed" and statuses["script"] != "failed" and statuses["linkedin"] != "failed"

    def test_a_post_that_fails_alone_has_its_own_try_again(self, api, owner_client, workspace):
        idea_id = _thought(api, owner_client, workspace)
        request_id = _claim(api, kinds=["chat"])["request"]["id"]
        r = _post_json(
            api,
            f"/api/v1/review/outputs/{_outs(idea_id)['linkedin'].id}/fail",
            {"request_id": request_id, "reason": "The post writer stopped."},
        )
        assert r.status_code == 200
        assert _statuses(idea_id) == {"linkedin": "failed", "tweet": "queued", "script": "queued"}
        page = owner_client.get(_url("thought", workspace, idea_id)).content.decode()
        assert "Not written: The post writer stopped." in page and page.count('data-piece-retry="') == 1

    def test_the_column_is_the_least_finished_piece(self, api, owner_client, workspace):
        idea_id = _thought(api, owner_client, workspace)
        columns = []
        for states in (
            ("queued", "queued", "queued"),
            ("writing", "queued", "queued"),
            ("writing", "writing", "writing"),
            ("written", "writing", "queued"),
            ("written", "written", "queued"),
            ("written", "written", "failed"),
            ("failed", "writing", "writing"),
            ("written", "written", "written"),
        ):
            for fmt, status in zip(("linkedin", "tweet", "script"), states, strict=True):
                IdeaOutput.objects.filter(idea_id=idea_id, format=fmt).update(status=status)
            idea = ideas.settle(_fresh(idea_id))
            columns.append((states, idea.group.name, ideas.board_column(_fresh(idea_id), "thought")))
        assert [c[1] for c in columns] == [
            "Write these",
            "Writing",
            "Writing",
            "Writing",
            "Write these",
            "Write these",
            "Write these",
            "Written",
        ]
        assert all(c[1] == c[2] for c in columns)

    def test_a_thought_the_owner_set_aside_stays_aside_whatever_the_pieces_do(self, api, owner_client, workspace):
        idea_id = _thought(api, owner_client, workspace)
        _move(owner_client, workspace, idea_id, "Discarded")
        assert ideas.board_column(_fresh(idea_id), "thought") == "Discarded"


# ---------------------------------------------------------------------------
# The script: edits, changes, the recording, and the video
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestTheScript:
    def test_the_page_shows_all_three_pieces_with_their_states(self, api, owner_client, workspace, linkedin):
        idea_id = _written_thought(api, owner_client, workspace, linkedin)
        page = owner_client.get(_url("thought", workspace, idea_id)).content.decode()
        assert 'data-piece="linkedin"' in page and 'data-piece="tweet"' in page and 'data-piece="script"' in page
        assert "Two buyers took 39% of Nvidia" in page  # the tweet, embedded with its editor
        assert "data-tweet-form" in page and "data-schedule" in page
        assert "Two customers made 39 percent of revenue." in page  # the script
        assert "data-open-post" in page and "Not scheduled." in page
        assert re.search(r"[0-9]:[0-9]{2} spoken, [0-9,]+ words at 150 words a minute", page)
        assert "Open the teleprompter" in page and "No recording" in page and "Add recording" in page
        assert 'class="review-chip accent" data-thought-column>Written<' in page
        assert "csp_nonce" not in page and "onclick=" not in page

    def test_the_spoken_length_is_150_words_a_minute(self, workspace):
        assert thoughts.spoken_seconds(" ".join(["word"] * 150)) == 60
        assert thoughts.spoken_seconds(" ".join(["word"] * 75)) == 30
        assert thoughts.spoken_seconds("") == 0
        assert thoughts.spoken_label(" ".join(["word"] * 105)) == "0:42 spoken, 105 words at 150 words a minute"

    def test_a_direct_edit_autosaves_and_a_change_goes_to_the_mac(self, api, owner_client, workspace, linkedin):
        idea_id = _written_thought(api, owner_client, workspace, linkedin)
        save = _url("thought_script_action", workspace, idea_id, action="save")
        r = owner_client.post(save, {"body": "Two buyers. 39 percent."}, HTTP_X_AUTOSAVE="1")
        assert r.status_code == 200 and r["X-Autosave"] == "saved"
        body = r.content.decode()
        assert 'id="script-spoken"' in body and "Edited by you" in body and "<textarea" not in body
        script = ThoughtScript.objects.get(idea_id=idea_id)
        assert script.body == "Two buyers. 39 percent." and script.written_body != script.body
        # An empty script isn't saved.
        assert owner_client.post(save, {"body": "  "}, HTTP_X_AUTOSAVE="1").status_code == 422
        # A change request is claimed as the job kind script and answered.
        owner_client.post(
            _url("thought_script_action", workspace, idea_id, action="change"), {"body": "Open with the number."}
        )
        assert owner_client.post(save, {"body": "x"}, HTTP_X_AUTOSAVE="1").status_code == 409
        job = _claim(api, kinds=["script"], scripts=True)
        assert job["script"]["claim_token"] and job["change"] == "Open with the number."
        r = _post_json(
            api,
            f"/api/v1/review/thought-scripts/{job['script']['id']}/changed",
            {
                "claim_token": job["script"]["claim_token"],
                "body": "39 percent. Two buyers.",
                "reply": "Opens with the number.",
            },
        )
        assert r.status_code == 200 and r.json()["script"]["body"] == "39 percent. Two buyers."
        script.refresh_from_db()
        assert script.change_request == "" and script.change_reply == "Opens with the number."
        # A change the Mac can't make is recorded and the words stay.
        owner_client.post(
            _url("thought_script_action", workspace, idea_id, action="change"), {"body": "Make it French."}
        )
        job = _claim(api, kinds=["script"], scripts=True)
        r = _post_json(
            api,
            f"/api/v1/review/thought-scripts/{job['script']['id']}/change-failed",
            {"claim_token": job["script"]["claim_token"], "reason": "GPT refused the change."},
        )
        assert r.status_code == 200
        page = owner_client.get(_url("thought", workspace, idea_id)).content.decode()
        assert "The last change wasn't made: GPT refused the change." in page
        # A stale claim is refused.
        r = _post_json(
            api,
            f"/api/v1/review/thought-scripts/{script.id}/changed",
            {"claim_token": job["script"]["claim_token"], "body": "x", "reply": "x"},
        )
        assert r.status_code == 409

    def test_the_chat_can_send_a_change_to_a_script(self, api, owner_client, workspace, linkedin):
        from .test_idea_formats import _chat_request

        idea_id = _written_thought(api, owner_client, workspace, linkedin)
        script = ThoughtScript.objects.get(idea_id=idea_id)
        calendar = api.get("/api/v1/review/chat/calendar").json()
        assert calendar["thoughts"][0]["id"] == str(script.id)
        request_id = _chat_request(owner_client, api, workspace, "shorten the script")
        r = _post_json(
            api,
            f"/api/v1/review/chat/thought-scripts/{script.id}/change",
            {"request_id": request_id, "body": "Shorter."},
        )
        assert r.status_code == 200 and "GPT makes the change" in r.json()["outcome"]
        script.refresh_from_db()
        assert script.change_request == "Shorter."

    def test_the_teleprompter_page_has_its_controls_and_the_words(self, api, owner_client, workspace, linkedin):
        idea_id = _written_thought(api, owner_client, workspace, linkedin)
        r = owner_client.get(_url("thought_teleprompter", workspace, idea_id))
        page = r.content.decode()
        assert r.status_code == 200 and "viewport" in page
        for control in ("data-tp-go", "data-tp-speed", "data-tp-mirror", "data-tp-larger"):
            assert control in page
        assert (
            "Two customers made 39 percent of revenue." in page and "<script nonce=" in page and "onclick=" not in page
        )

    def test_a_recording_queues_an_edit_the_mac_downloads_and_answers(self, api, owner_client, workspace, linkedin):
        idea_id = _written_thought(api, owner_client, workspace, linkedin)
        script = ThoughtScript.objects.get(idea_id=idea_id)
        upload = _url("thought_recording", workspace, idea_id)
        r = owner_client.post(upload, {"recording": SimpleUploadedFile("take1.mp4", MP4, content_type="video/mp4")})
        assert r.status_code == 302
        script.refresh_from_db()
        assert script.edit_status == "queued" and script.recording.media_type == "video"
        page = owner_client.get(_url("thought", workspace, idea_id)).content.decode()
        assert "Editing" in page and "Your Mac is editing the recording" in page
        # The tweet and the post never wait for the video.
        assert _statuses(idea_id) == {"linkedin": "written", "tweet": "written", "script": "written"}
        # The Mac claims the edit in the shape of the Show board's produce job.
        job = _claim(api, kinds=["video"], scripts=True)
        video = job["video"]
        assert job["kind"] == "video" and video["kind"] == "produce" and video["id"] == str(script.id)
        assert video["script"]["body"] == script.body and video["claim_token"]
        assert video["recording"]["download_path"] == f"/api/v1/review/thought-scripts/{script.id}/recording"
        assert video["recording"]["filename"].endswith(".mp4") and video["recording"]["size_bytes"] == len(MP4)
        assert video["submit"] == {"type": "video", "source_id": f"thought-video:{script.id}"}
        got = api.get(video["recording"]["download_path"])
        assert got.status_code == 200 and b"".join(got.streaming_content) == MP4
        assert _claim(api, kinds=["video"], scripts=True) is None
        # The Mac fails the edit with a reason. The page shows it with Try again.
        r = _post_json(
            api,
            f"/api/v1/review/thought-scripts/{script.id}/video-failed",
            {"claim_token": video["claim_token"], "reason": "The recording has no audio."},
        )
        assert r.status_code == 200 and r.json()["script"]["edit_status"] == "failed"
        page = owner_client.get(_url("thought", workspace, idea_id)).content.decode()
        assert "Not edited" in page and "Not edited: The recording has no audio." in page and "data-edit-retry" in page
        owner_client.post(_url("thought_script_action", workspace, idea_id, action="retry-edit"))
        job = _claim(api, kinds=["video"], scripts=True)
        # The Mac returns the finished video through the hub's video submission.
        body = _submit_payload(linkedin, source_id=video["submit"]["source_id"], type="video", caption="39 percent")
        body["producer"] = "thought-video"
        r = _post_json(api, "/api/v1/review/items", body)
        assert r.status_code == 201, r.content
        script.refresh_from_db()
        assert script.edit_status == "done" and str(script.video_post_id) == r.json()["item"]["id"]
        page = owner_client.get(_url("thought", workspace, idea_id)).content.decode()
        assert "Ready to review" in page and "data-video-link" in page
        assert f'href="/workspace/{workspace.id}/create/review/items/{script.video_post_id}/"' in page
        assert _claim(api, kinds=["video"], scripts=True) is None
        # A stale claim can't fail a finished edit.
        r = _post_json(
            api,
            f"/api/v1/review/thought-scripts/{script.id}/video-failed",
            {"claim_token": job["video"]["claim_token"], "reason": "Late."},
        )
        assert r.status_code == 409

    def test_an_item_with_any_other_source_id_is_not_a_thought_video(self, api, linkedin, workspace):
        _submit(api, linkedin, source_id="weekly-2026-12-01-a")
        _submit(api, linkedin, source_id="thought-video:not-a-uuid")
        _submit(api, linkedin, source_id="thought-video:8f1d1f64-9d4e-4f55-a04e-0a2f0b1f3a11")
        assert not ThoughtScript.objects.exists()

    def test_a_file_that_is_not_a_video_is_refused_and_removed(self, api, owner_client, workspace, linkedin):
        idea_id = _written_thought(api, owner_client, workspace, linkedin)
        before = MediaAsset.objects.count()
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
        r = owner_client.post(
            _url("thought_recording", workspace, idea_id),
            {"recording": SimpleUploadedFile("a.png", png, content_type="image/png")},
            HTTP_X_REQUESTED_WITH="fetch",
        )
        assert r.status_code == 422 and "video" in r.json()["error"].lower()
        assert MediaAsset.objects.count() == before
        assert ThoughtScript.objects.get(idea_id=idea_id).edit_status == "none"
        assert (
            owner_client.post(
                _url("thought_recording", workspace, idea_id), {}, HTTP_X_REQUESTED_WITH="fetch"
            ).status_code
            == 400
        )


# ---------------------------------------------------------------------------
# One record each, and the labels
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestOneRecordEach:
    def test_the_post_and_the_tweet_are_normal_items_labeled_founder_thought(
        self, api, owner_client, workspace, linkedin
    ):
        idea_id = _written_thought(api, owner_client, workspace, linkedin)
        idea = _fresh(idea_id)
        tweet = Tweet.objects.get(idea_output__idea_id=idea_id)
        tweets = owner_client.get(reverse("review:tweets", kwargs={"workspace_id": workspace.id})).content.decode()
        assert f'id="tweet-{tweet.id}"' in tweets and "data-founder-thought" in tweets
        assert _url("thought", workspace, idea_id) in tweets
        item = owner_client.get(_url("item", workspace, post_id=idea.post_id)).content.decode()
        assert "data-founder-thought" in item and "Read the post, the tweet, and the script together" in item
        board = owner_client.get(reverse("review:board", kwargs={"workspace_id": workspace.id})).content.decode()
        assert "Two customers" not in board
        # One record each: the tweet on the thought's page is the same record the Tweets page schedules.
        assert Tweet.objects.filter(workspace=workspace).count() == 1

    def test_a_written_thought_produces_an_essay_through_the_usual_produce(
        self, api, owner_client, workspace, linkedin
    ):
        idea_id = _written_thought(api, owner_client, workspace, linkedin)
        page = owner_client.get(_url("thought", workspace, idea_id)).content.decode()
        assert 'data-also-format="essay"' in page and 'data-also-format="tweet"' not in page
        r = owner_client.post(
            reverse("composer:idea_also", kwargs={"workspace_id": workspace.id, "idea_id": idea_id, "fmt": "essay"}),
            HTTP_HX_REQUEST="true",
        )
        assert r.status_code == 200
        assert _outs(idea_id)["essay"].status == "queued"
        # The thought keeps its own column and stays off the post and tweet boards.
        idea = _fresh(idea_id)
        assert ideas.board_column(idea, "thought") == "Written" and ideas.board_column(idea, "essay") == "Writing"
        assert ideas.board_column(idea, "tweet") is None

    def test_the_review_tab_lists_the_thoughts_with_each_pieces_state(self, api, owner_client, workspace, linkedin):
        idea_id = _written_thought(api, owner_client, workspace, linkedin)
        _thought(api, owner_client, workspace, 2)
        page = owner_client.get(_url("thoughts", workspace)).content.decode()
        assert page.count("data-thought=") == 2 and _url("thought", workspace, idea_id) in page
        assert 'data-piece-status="written"' in page and 'data-piece-status="queued"' in page

    def test_a_thought_page_for_another_type_of_idea_is_not_found(self, api, owner_client, workspace):
        idea_id = _ideas(api, "2026-12-08-am", [_daily(1)], "daily")[0]["id"]
        assert owner_client.get(_url("thought", workspace, idea_id)).status_code == 404


# ---------------------------------------------------------------------------
# Who can do what
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestPermissions:
    def _paths(self, workspace, idea_id):
        return {
            "get": [
                _url("thoughts", workspace),
                _url("thought", workspace, idea_id),
                _url("thought_part", workspace, idea_id, part="script"),
                _url("thought_teleprompter", workspace, idea_id),
            ],
            "post": [
                _url("thought_recording", workspace, idea_id),
                _url("thought_script_action", workspace, idea_id, action="save"),
                _url("thought_script_action", workspace, idea_id, action="change"),
                _url("thought_script_action", workspace, idea_id, action="retry"),
                _url("thought_script_action", workspace, idea_id, action="retry-edit"),
            ],
        }

    def test_an_anonymous_user_gets_nothing_and_changes_nothing(self, api, owner_client, workspace, linkedin):
        idea_id = _written_thought(api, owner_client, workspace, linkedin)
        paths = self._paths(workspace, idea_id)
        anon = Client()
        before = (MediaAsset.objects.count(), ThoughtScript.objects.get(idea_id=idea_id).body)
        for url in paths["get"]:
            r = anon.get(url)
            assert r.status_code == 302 and "login" in r["Location"], url
        for url in paths["post"]:
            r = anon.post(url, {"recording": SimpleUploadedFile("a.mp4", MP4, content_type="video/mp4"), "body": "x"})
            assert r.status_code == 302 and "login" in r["Location"], url
        assert (MediaAsset.objects.count(), ThoughtScript.objects.get(idea_id=idea_id).body) == before
        assert ThoughtScript.objects.get(idea_id=idea_id).recording_id is None

    @pytest.mark.parametrize("role", ["viewer"])
    def test_a_member_without_permission_is_refused(self, api, owner_client, workspace, linkedin, role):
        idea_id = _written_thought(api, owner_client, workspace, linkedin)
        paths = self._paths(workspace, idea_id)
        member = _client_for(workspace, role, f"{role}@example.com")
        before = MediaAsset.objects.count()
        for url in paths["get"]:
            assert member.get(url).status_code == 403, url
        for url in paths["post"]:
            r = member.post(url, {"recording": SimpleUploadedFile("a.mp4", MP4, content_type="video/mp4"), "body": "x"})
            assert r.status_code == 403, url
        assert MediaAsset.objects.count() == before and ThoughtScript.objects.get(idea_id=idea_id).recording_id is None

    def test_a_client_can_not_read_the_pages_or_upload(self, api, owner_client, workspace, linkedin):
        idea_id = _written_thought(api, owner_client, workspace, linkedin)
        client = _client_for(workspace, "client", "client@example.com")
        for url in self._paths(workspace, idea_id)["get"]:
            assert client.get(url).status_code == 403, url
        r = client.post(
            _url("thought_recording", workspace, idea_id),
            {"recording": SimpleUploadedFile("a.mp4", MP4, content_type="video/mp4")},
        )
        assert r.status_code == 403 and ThoughtScript.objects.get(idea_id=idea_id).recording_id is None

    def test_an_editor_can_read_but_cannot_upload_or_change_anything(self, api, owner_client, workspace, linkedin):
        idea_id = _written_thought(api, owner_client, workspace, linkedin)
        editor = _client_for(workspace, "editor", "editor@example.com")
        for url in self._paths(workspace, idea_id)["get"]:
            assert editor.get(url).status_code == 200, url
        page = editor.get(_url("thought", workspace, idea_id)).content.decode()
        assert 'name="recording"' not in page and 'data-autosave="script-' not in page and "data-change>" not in page
        for url in self._paths(workspace, idea_id)["post"]:
            r = editor.post(url, {"recording": SimpleUploadedFile("a.mp4", MP4, content_type="video/mp4"), "body": "x"})
            assert r.status_code == 403, url
        assert ThoughtScript.objects.get(idea_id=idea_id).recording_id is None

    def test_a_get_to_a_post_only_address_and_an_unknown_action_are_refused(
        self, api, owner_client, workspace, linkedin
    ):
        idea_id = _written_thought(api, owner_client, workspace, linkedin)
        for url in self._paths(workspace, idea_id)["post"]:
            assert owner_client.get(url).status_code == 405, url
        assert owner_client.post(_url("thought_script_action", workspace, idea_id, action="burn")).status_code == 404
        assert owner_client.get(_url("thought_part", workspace, idea_id, part="nope")).status_code == 404

    def test_another_workspaces_thought_is_not_found(self, api, owner_client, workspace, linkedin):
        from apps.workspaces.models import Workspace

        idea_id = _written_thought(api, owner_client, workspace, linkedin)
        other = Workspace.objects.create(organization=workspace.organization, name="Other", timezone="America/New_York")
        WorkspaceMembership.objects.create(
            user=User.objects.get(email="owner@example.com"), workspace=other, workspace_role="owner"
        )
        assert owner_client.get(_url("thought", other, idea_id)).status_code == 404
        assert (
            owner_client.post(
                _url("thought_recording", other, idea_id), {"recording": SimpleUploadedFile("a.mp4", MP4)}
            ).status_code
            == 404
        )

    def test_the_recording_download_needs_a_key_with_the_claim_scope(self, api, owner_client, workspace, linkedin):
        idea_id = _written_thought(api, owner_client, workspace, linkedin)
        script = ThoughtScript.objects.get(idea_id=idea_id)
        owner_client.post(
            _url("thought_recording", workspace, idea_id),
            {"recording": SimpleUploadedFile("t.mp4", MP4, content_type="video/mp4")},
        )
        path = f"/api/v1/review/thought-scripts/{script.id}/recording"
        assert Client().get(path, secure=True).status_code in (401, 403)
        assert api.get(path).status_code == 200
        script.recording = None
        script.save()
        assert api.get(path).status_code == 404

    def test_the_new_routes_are_in_the_openapi_description(self, api):
        paths = json.loads(api.get("/api/v1/openapi.json").content)["paths"]
        assert "/api/v1/review/outputs/{output_id}/script" in paths
        assert "/api/v1/review/thought-scripts/{script_id}/recording" in paths
