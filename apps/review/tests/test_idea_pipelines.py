# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""One Ideas board for each type: essays, LinkedIn posts, and tweets (EXE-328, 16 December 2026)."""

from __future__ import annotations

import io

import pytest
from django.core.management import call_command
from django.urls import reverse

from apps.composer.models import Idea
from apps.review import ideas
from apps.review.models import Essay, EssayPieceJob, IdeaOutput, ReviewIdea, WorkspaceChatRequest

from .test_essays import _essay_idea, _essay_url, _write_essay
from .test_idea_formats import _board, _chat_move, _claim, _column, _daily, _ideas, _move, _weekly
from .test_review import (  # noqa: F401 - pytest fixtures are found by name
    _post_json,
    api,
    bluesky,
    linkedin,
    owner,
    owner_client,
    workspace,
)


def _fresh(idea_id):
    return (
        Idea.objects.select_related("group", "review_idea", "workspace")
        .prefetch_related("outputs", "essays__piece_jobs")
        .get(id=idea_id)
    )


def _move_on(owner_client, workspace, idea_id, column, pipeline):
    from apps.composer.models import IdeaGroup

    group = IdeaGroup.objects.get(workspace=workspace, name=column)
    url = reverse("composer:idea_move", kwargs={"workspace_id": workspace.id, "idea_id": idea_id})
    return owner_client.post(
        url, {"group": str(group.id), "position": 0, "pipeline": pipeline}, HTTP_ACCEPT="application/json"
    )


def _produce(owner_client, workspace, idea_id, fmt):
    url = reverse("composer:idea_also", kwargs={"workspace_id": workspace.id, "idea_id": idea_id, "fmt": fmt})
    return owner_client.post(url, HTTP_HX_REQUEST="true")


@pytest.mark.django_db
class TestEachTypeHasItsOwnBoard:
    def test_a_new_idea_shows_only_on_its_own_board(self, api, owner_client, workspace):
        _ideas(api, "2026-12-07", [_weekly(1)])
        _ideas(api, "2026-12-08-am", [_daily(1)], "daily")
        assert "Anthropic story 1" in _board(owner_client, workspace, "linkedin")
        assert "Nvidia story 1" not in _board(owner_client, workspace, "linkedin")
        assert "Nvidia story 1" in _board(owner_client, workspace, "tweet")
        assert "Anthropic story 1" not in _board(owner_client, workspace, "tweet")
        assert "Anthropic story 1" not in _board(owner_client, workspace, "essay")

    def test_a_drag_to_write_these_on_one_board_leaves_the_other_boards_alone(self, api, owner_client, workspace):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        _chat_move(owner_client, api, workspace, idea_id, "write 1 as a post and a tweet", ["linkedin", "tweet"])
        _claim(api, kinds=["chat"])
        idea = _fresh(idea_id)
        assert ideas.board_column(idea, "linkedin") == "Writing" and ideas.board_column(idea, "tweet") == "Write these"
        assert ideas.board_column(idea, "essay") is None

    def test_a_discard_on_the_tweet_board_leaves_the_post_alone(self, api, owner_client, workspace):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        _chat_move(owner_client, api, workspace, idea_id, "write 1 as a post and a tweet", ["linkedin", "tweet"])
        assert _move_on(owner_client, workspace, idea_id, "Discarded", "tweet").status_code == 200
        outs = {o.format: o.status for o in IdeaOutput.objects.filter(idea_id=idea_id)}
        assert outs == {"linkedin": "queued"}
        assert "Anthropic story 1" not in _board(owner_client, workspace, "tweet")
        assert "Anthropic story 1" in _board(owner_client, workspace, "linkedin")
        assert _column(idea_id) == "Write these"
        # The Mac still receives the post and never a tweet.
        assert _claim(api, kinds=["write"]) is None
        assert _claim(api, kinds=["chat"])["request"]["idea"]["id"] == idea_id

    def test_a_discard_on_the_home_board_leaves_the_other_types_writing(self, api, owner_client, workspace):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        _chat_move(owner_client, api, workspace, idea_id, "write 1 as a post and a tweet", ["linkedin", "tweet"])
        _move(owner_client, workspace, idea_id, "Discarded")
        assert not IdeaOutput.objects.filter(idea_id=idea_id, format="linkedin").exists()
        # The tweet is its own work: it stays queued and the Mac still writes it.
        assert IdeaOutput.objects.get(idea_id=idea_id, format="tweet").status == "queued"
        assert _claim(api, kinds=["write"])["output"]["format"] == "tweet"
        assert "Anthropic story 1" in _board(owner_client, workspace, "tweet")
        assert "Anthropic story 1" not in _board(owner_client, workspace, "linkedin") or "Discarded" in _board(
            owner_client, workspace, "linkedin"
        )


@pytest.mark.django_db
class TestProduce:
    def test_a_written_tweet_produces_a_post_and_an_essay_without_replacing_itself(self, api, owner_client, workspace):
        from .test_shared_argument import _write_tweet

        idea_id = _ideas(api, "2026-12-08-am", [_daily(1)], "daily")[0]["id"]
        _move(owner_client, workspace, idea_id, "Write these")
        _write_tweet(api, _claim(api, kinds=["write"]), written_from="research")
        html = _board(owner_client, workspace, "tweet")
        assert "Produce LinkedIn post" in html and "Produce essay" in html and "Produce tweet" not in html
        assert _produce(owner_client, workspace, idea_id, "linkedin").status_code == 200
        assert _produce(owner_client, workspace, idea_id, "essay").status_code == 200
        outs = {o.format: o.status for o in IdeaOutput.objects.filter(idea_id=idea_id)}
        assert outs == {"tweet": "written", "linkedin": "queued", "essay": "queued"}
        # The post shows on the LinkedIn board in Write these, and the essay waits in Writing.
        idea = _fresh(idea_id)
        assert ideas.board_column(idea, "linkedin") == "Write these" and ideas.board_column(idea, "essay") == "Writing"
        assert "From the tweet" in _board(owner_client, workspace, "linkedin")
        # A second press queues nothing more.
        assert _produce(owner_client, workspace, idea_id, "linkedin").status_code == 409
        assert IdeaOutput.objects.filter(idea_id=idea_id).count() == 3

    def test_an_essay_produces_a_post_and_a_tweet_as_piece_jobs(self, api, owner_client, workspace, linkedin):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, _, _ = _write_essay(api, linkedin, workspace, idea_id, bare=True)
        # The essay arrived with neither piece, and neither counts as missing.
        assert essay.intro_post_id is None and essay.intro_tweet_id is None
        page = owner_client.get(_essay_url(workspace, essay)).content.decode()
        assert "Produce LinkedIn post" in page and "Produce tweet" in page
        for piece in ("post", "tweet"):
            r = owner_client.post(_essay_url(workspace, essay, "piece"), {"piece": piece})
            assert r.status_code == 302
        jobs = EssayPieceJob.objects.filter(essay=essay)
        assert sorted(j.piece for j in jobs) == ["post", "tweet"] and {j.status for j in jobs} == {"queued"}
        idea = _fresh(idea_id)
        assert (
            ideas.board_column(idea, "linkedin") == "Write these" and ideas.board_column(idea, "tweet") == "Write these"
        )
        assert "From the essay" in _board(owner_client, workspace, "tweet")
        # Pressing Produce again returns the same job.
        owner_client.post(_essay_url(workspace, essay, "piece"), {"piece": "tweet"})
        assert EssayPieceJob.objects.filter(essay=essay, piece="tweet").count() == 1

    def test_a_tweet_becomes_an_essay_and_the_essay_gets_a_second_tweet_beside_the_first(
        self, api, owner_client, workspace, linkedin
    ):
        from apps.review.models import Tweet

        from .test_essays import PH
        from .test_shared_argument import _write_tweet

        idea_id = _ideas(api, "2026-12-08-am", [_daily(1)], "daily")[0]["id"]
        _move(owner_client, workspace, idea_id, "Write these")
        _write_tweet(api, _claim(api, kinds=["write"]), written_from="research")
        first = Tweet.objects.get()
        first_text = first.text
        assert _produce(owner_client, workspace, idea_id, "essay").status_code == 200
        essay, _, _ = _write_essay(api, linkedin, workspace, idea_id, bare=True)
        # Produce a tweet from the essay although the idea has its own tweet.
        page = owner_client.get(_essay_url(workspace, essay)).content.decode()
        assert "Produce tweet" in page
        r = owner_client.post(_essay_url(workspace, essay, "piece"), {"piece": "tweet"})
        assert r.status_code == 302
        job = EssayPieceJob.objects.get(essay=essay, piece="tweet")
        assert job.status == "queued"
        # The tweet board shows both lines on one card, and the column follows the least finished work.
        idea = _fresh(idea_id)
        assert ideas.board_column(idea, "tweet") == "Write these"
        html = _board(owner_client, workspace, "tweet")
        assert html.count("Open the tweet") == 1 and "Tweet that introduces the essay:" in html
        # Discard there cancels only work that hasn't started: the first tweet stays.
        _move_on(owner_client, workspace, idea_id, "Discarded", "tweet")
        assert Tweet.objects.filter(id=first.id).exists()
        assert not EssayPieceJob.objects.filter(essay=essay, piece="tweet", status="queued").exists()
        # Produce it again and take it through to written.
        owner_client.post(_essay_url(workspace, essay, "piece"), {"piece": "tweet"})
        claimed = _claim(api, kinds=["piece"])
        url = f"/api/v1/review/essays/{essay.id}/pieces/{claimed['job']['id']}/written"
        written = _post_json(
            api,
            url,
            {"claim_token": claimed["job"]["claim_token"], "tweet": {"text": f"The floor protects Amazon. {PH}"}},
        )
        assert written.status_code == 200, written.content
        essay.refresh_from_db()
        second = Tweet.objects.get(id=essay.intro_tweet_id)
        assert second.id != first.id and Tweet.objects.count() == 2
        first.refresh_from_db()
        assert first.text == first_text
        idea = _fresh(idea_id)
        assert ideas.unit_statuses(idea, "tweet") == ["written", "written"]
        assert ideas.board_column(idea, "tweet") in ("Written", "Discarded")
        html = _board(owner_client, workspace, "tweet")
        assert html.count("Open the tweet") == 2
        assert f"#tweet-{first.id}" in html and f"#tweet-{second.id}" in html

    def test_a_post_the_idea_already_has_is_not_replaced_by_the_essay_post(
        self, api, owner_client, workspace, linkedin
    ):
        idea_id = _essay_idea(api, owner_client, workspace)
        IdeaOutput.objects.create(workspace=workspace, idea_id=idea_id, format="linkedin", status="written")
        essay, _, _ = _write_essay(api, linkedin, workspace, idea_id, bare=True)
        assert owner_client.post(_essay_url(workspace, essay, "piece"), {"piece": "post"}).status_code == 302
        assert EssayPieceJob.objects.filter(essay=essay, piece="post").count() == 1
        assert IdeaOutput.objects.get(idea_id=idea_id, format="linkedin").status == "written"
        assert ideas.unit_statuses(_fresh(idea_id), "linkedin") == ["written", "queued"]
        assert ideas.board_column(_fresh(idea_id), "linkedin") == "Write these"


@pytest.mark.django_db
class TestAnEssayWithNoPieces:
    def test_the_api_accepts_an_essay_with_one_piece_or_none(self, api, owner_client, workspace, linkedin):
        first = _essay_idea(api, owner_client, workspace)
        essay, post, _ = _write_essay(api, linkedin, workspace, first, missing={"tweet": "x"})
        assert post is not None and essay.intro_tweet_id is None
        second = _essay_idea(api, owner_client, workspace, n=2)
        none, no_post, _ = _write_essay(api, linkedin, workspace, second, title="Second", bare=True)
        assert no_post is None and (none.intro_post_id, none.intro_tweet_id) == (None, None)
        assert IdeaOutput.objects.get(idea_id=second, format="essay").status == "written"

    def test_the_essay_job_asks_for_no_pieces(self, api, owner_client, workspace):
        idea_id = _essay_idea(api, owner_client, workspace)
        from .test_essays import _release

        _release(idea_id)
        job = _claim(api, kinds=["write"], shared_argument=True, essays=True)
        assert job["output"]["format"] == "essay" and job["pieces"] == []


@pytest.mark.django_db
class TestTheBatchNamesTheType:
    def test_a_named_pipeline_wins_over_the_suggestion_and_the_origin(self, api, workspace):
        rows = _ideas(
            api,
            "2026-12-07",
            [
                _weekly(1, pipeline="tweet", suggested_formats=["linkedin"]),
                _weekly(2, pipeline="essay"),
                _weekly(3),
                _weekly(4, suggested_formats=["essay"]),
                _weekly(5, suggested_formats=["tweet", "linkedin"]),
            ],
        )
        assert [r["pipeline"] for r in rows] == ["tweet", "essay", "linkedin", "essay", "linkedin"]
        daily = _ideas(api, "2026-12-08-am", [_daily(1, suggested_formats=["linkedin", "tweet"])], "daily")
        assert daily[0]["pipeline"] == "tweet"
        body = _post_json(api, "/api/v1/review/ideas", {"batch": "x", "ideas": [_weekly(9, pipeline="video")]})
        assert body.status_code == 422

    def test_the_message_names_each_type_and_keeps_the_numbers(self, api, workspace):
        from apps.review.models import WorkspaceChatMessage

        _ideas(api, "2026-12-07", [_weekly(1, pipeline="essay"), _weekly(2, pipeline="tweet"), _weekly(3)])
        lines = WorkspaceChatMessage.objects.get(workspace=workspace).body.split("\n\n")
        assert lines[1].startswith("1. Anthropic story 1, December 2026 (Essay)")
        assert lines[2].startswith("2. Anthropic story 2, December 2026 (Tweet)")
        assert lines[3].startswith("3. Anthropic story 3, December 2026 (LinkedIn post)")


@pytest.mark.django_db
class TestTheBackfill:
    def _rows(self, api, workspace):
        rows = _ideas(
            api,
            "2026-12-07",
            [_weekly(1), _weekly(2), _weekly(3), _weekly(4), _weekly(5, suggested_formats=["tweet"])],
        )
        daily = _ideas(api, "2026-12-08-am", [_daily(1), _daily(2)], "daily")
        ids = [r["id"] for r in rows + daily]
        # Rows as the hub held them before the pipelines.
        ReviewIdea.objects.filter(idea_id__in=ids).update(pipeline=None)
        ReviewIdea.objects.filter(idea_id=ids[1]).update(formats=["essay", "linkedin", "tweet"])
        ReviewIdea.objects.filter(idea_id=ids[2]).update(formats=["tweet"])
        ReviewIdea.objects.filter(idea_id=ids[3]).update(formats=["linkedin", "tweet"])
        ReviewIdea.objects.filter(idea_id=ids[6]).update(formats=["linkedin", "tweet"])
        group = ideas.ensure_columns(workspace)["Ideas"]
        typed = Idea.objects.create(workspace=workspace, group=group, title="Typed by Eliot")
        return ids, typed

    def test_a_dry_run_reports_and_changes_nothing(self, api, workspace):
        ids, _ = self._rows(api, workspace)
        out = io.StringIO()
        call_command("backfill_idea_pipelines", stdout=out)
        text = out.getvalue()
        assert "Would set the pipeline on 7 ideas." in text and "Typed by Eliot, LinkedIn: 1" in text
        assert "Essay: 1" in text and "Tweet: 4" in text and "LinkedIn post: 3" in text
        assert "Ideas: 1" in text and "Nothing was changed" in text
        assert not ReviewIdea.objects.filter(idea_id__in=ids, pipeline__isnull=False).exists()

    def test_apply_sets_each_pipeline_by_the_rule_and_never_touches_an_output(self, api, owner_client, workspace):
        ids, typed = self._rows(api, workspace)
        _move(owner_client, workspace, ids[0], "Write these")
        before = list(IdeaOutput.objects.values_list("id", "format", "status"))
        call_command("backfill_idea_pipelines", "--apply", stdout=io.StringIO())
        got = {i: ReviewIdea.objects.get(idea_id=i).pipeline for i in ids}
        assert [got[i] for i in ids] == ["linkedin", "essay", "tweet", "linkedin", "tweet", "tweet", "tweet"]
        assert not hasattr(typed, "review_idea") and ideas.pipeline_of(_fresh(typed.id)) == "linkedin"
        assert list(IdeaOutput.objects.values_list("id", "format", "status")) == before
        # A second run changes nothing, and a pipeline set by hand is kept.
        ReviewIdea.objects.filter(idea_id=ids[0]).update(pipeline="essay")
        out = io.StringIO()
        call_command("backfill_idea_pipelines", "--apply", stdout=out)
        assert "Set the pipeline on 0 ideas." in out.getvalue()
        assert ReviewIdea.objects.get(idea_id=ids[0]).pipeline == "essay"


@pytest.mark.django_db
class TestTheOldAddress:
    def test_the_old_ideas_address_redirects_to_the_linkedin_board_and_keeps_the_tag(self, owner_client, workspace):
        old = reverse("composer:create_landing", kwargs={"workspace_id": workspace.id})
        board = reverse("composer:ideas_linkedin", kwargs={"workspace_id": workspace.id})
        r = owner_client.get(old, {"tag": "Followed"})
        assert (r.status_code, r["Location"]) == (302, f"{board}?tag=Followed")

    def test_the_tag_filter_keeps_its_board(self, api, owner_client, workspace):
        _ideas(api, "2026-12-07", [_weekly(1)])
        url = reverse("composer:ideas_linkedin", kwargs={"workspace_id": workspace.id})
        page = owner_client.get(url, {"tag": "Anthropic"}).content.decode()
        assert "Anthropic story 1" in page
        assert f'href="{url}"' in page

    def test_the_old_tweets_ideas_address_redirects_to_the_tweets_page(self, api, owner_client, workspace):
        """Tweets have no Ideas board (18 December 2026). A tweet idea stays in the database and on no board."""
        idea_id = _ideas(api, "2026-12-08-am", [_daily(1)], "daily")[0]["id"]
        old = reverse("composer:ideas_tweets_gone", kwargs={"workspace_id": workspace.id})
        r = owner_client.get(old, {"tag": "Nvidia"})
        assert (r.status_code, r["Location"]) == (302, reverse("review:tweets", kwargs={"workspace_id": workspace.id}))
        assert ReviewIdea.objects.get(idea_id=idea_id).pipeline == "tweet"
        for name in ("ideas_thoughts", "ideas_essays", "ideas_linkedin"):
            page = owner_client.get(reverse(f"composer:{name}", kwargs={"workspace_id": workspace.id}))
            assert page.status_code == 200 and 'id="kanban-board"' in page.content.decode()
        for pipeline in ("thought", "essay", "linkedin"):
            assert "Nvidia story 1" not in _board(owner_client, workspace, pipeline)
        # The research still receives it, so it doesn't return the story.
        listed = api.get("/api/v1/review/ideas").json()["ideas"]
        assert [(i["id"], i["pipeline"], i["column"]) for i in listed] == [(idea_id, "tweet", "Ideas")]


@pytest.mark.django_db
def test_an_essay_row_exists_only_for_its_own_idea(api, owner_client, workspace, linkedin):
    idea_id = _essay_idea(api, owner_client, workspace)
    _write_essay(api, linkedin, workspace, idea_id)
    assert Essay.objects.filter(idea_id=idea_id).count() == 1
    assert not WorkspaceChatRequest.objects.filter(idea_id=idea_id, status="queued").exists()


@pytest.mark.django_db
class TestTheMediaUploadKeepsItsGuards:
    """``idea_upload_media`` needs a signed-in member with create_posts, and takes POST only (EXE-328)."""

    def _file(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from .test_essays import PNG

        return SimpleUploadedFile("a.png", PNG, content_type="image/png")

    def test_an_anonymous_post_a_viewer_and_a_get_are_refused_and_store_nothing(self, owner_client, workspace):
        from django.test import Client
        from django.utils import timezone

        from apps.accounts.models import User
        from apps.media_library.models import MediaAsset
        from apps.members.models import OrgMembership, WorkspaceMembership

        url = reverse("composer:idea_upload_media", kwargs={"workspace_id": workspace.id})
        before = MediaAsset.objects.count()
        anon = Client().post(url, {"file": self._file()})
        assert anon.status_code in (301, 302, 401, 403) and "login" in anon.get("Location", "login")
        viewer = User.objects.create_user(
            email="viewer@example.com", password="x-pass-123", name="V", tos_accepted_at=timezone.now()
        )
        OrgMembership.objects.filter(user=viewer).delete()
        OrgMembership.objects.create(user=viewer, organization=workspace.organization, org_role="member")
        WorkspaceMembership.objects.filter(user=viewer).delete()
        WorkspaceMembership.objects.create(user=viewer, workspace=workspace, workspace_role="viewer")
        client = Client()
        client.force_login(viewer)
        assert client.post(url, {"file": self._file()}).status_code == 403
        assert owner_client.get(url).status_code == 405
        assert MediaAsset.objects.count() == before
