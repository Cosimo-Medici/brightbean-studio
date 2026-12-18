# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""The Questions page of Founder Thoughts (EXE-331): the rotation, autosave, and an answer's way to Review.

Runs against the real PostgreSQL test database, through the pages the owner sees and the real API with a real key.
Every question and answer here is invented.
"""

from __future__ import annotations

import datetime as dt

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import Idea
from apps.review import founder_cards, ideas, jobs
from apps.review.founder_prompts import PROMPTS
from apps.review.models import FounderAnswer, FounderQuestion, IdeaOutput, ReviewIdea, Tweet, WorkspaceChatRequest

from .test_founder_thoughts import _client_for, _write_tweet_for
from .test_review import (  # noqa: F401 - pytest fixtures are found by name
    _post_json,
    api,
    bluesky,
    linkedin,
    owner,
    owner_client,
    workspace,
)

KEYS = {key for key, _, _ in PROMPTS}
WORDS = 'The printer caught fire.\n\nI said "ship it anyway", and we did.  It  worked.'


def _page(workspace):
    return reverse("review:questions", kwargs={"workspace_id": workspace.id})


def _act(client, workspace, question, action, **data):
    url = reverse(
        "review:question_action", kwargs={"workspace_id": workspace.id, "question_id": question.id, "action": action}
    )
    extra = {"HTTP_X_AUTOSAVE": "1"} if action == "save" else {}
    return client.post(url, data, **extra)


def _showing(workspace):
    return FounderQuestion.objects.get(workspace=workspace, showing=True)


def _cards(api, *cards):
    r = _post_json(api, "/api/v1/review/founder-cards", {"cards": list(cards)})
    assert r.status_code == 200, r.content
    return r.json()["created"]


def _call(n=1):
    return {
        "key": f"doc-{n}:1",
        "question": f"A buyer asked you to paint server {n} green. What did you think?",
        "call_date": "2026-12-14",
        "source": f"https://docs.example/{n}",
    }


def _answered(client, workspace, words=WORDS):
    question = founder_cards.current(workspace)
    assert _act(client, workspace, question, "save", words=words).status_code == 200
    assert _act(client, workspace, question, "write").status_code == 302
    return question, FounderAnswer.objects.get(question=question)


def _claim(api):
    r = _post_json(api, "/api/v1/review/jobs/claim", {"kinds": ["answer"]})
    assert r.status_code == 200, r.content
    return r.json()["job"]


def _place(api, job, fmt="tweet", **extra):
    body = {
        "claim_token": job["answer"]["claim_token"],
        "format": fmt,
        "title": "The printer that caught fire",
        "quote": "The printer caught fire.",
        "observation": "He shipped on the day the printer caught fire.",
        "angle": "Ship anyway.",
        "why_it_matters": "Small problems look large on launch day.",
        "reason": "One observation.",
        **extra,
    }
    return _post_json(api, f"/api/v1/review/founder-answers/{job['answer']['id']}/placed", body)


@pytest.mark.django_db
class TestRotation:
    def test_there_are_40_prompts_with_their_own_keys_and_words(self):
        assert len(PROMPTS) == len(KEYS) == len({text for _, _, text in PROMPTS}) == 40

    def test_all_40_show_once_in_each_cycle_in_a_random_order_and_skips_return_in_the_next(
        self, owner_client, workspace
    ):
        cycles = []
        for _ in range(3):
            order = []
            for _ in range(40):
                question = founder_cards.current(workspace)
                order.append(question.key)
                _act(owner_client, workspace, question, "skip")
            assert set(order) == KEYS
            cycles.append(order)
        assert cycles[0] != cycles[1] != cycles[2]
        assert cycles[0] != [key for key, _, _ in PROMPTS]
        # A new cycle never starts with the question he just left.
        assert cycles[0][-1] != cycles[1][0]
        assert cycles[1][-1] != cycles[2][0]

    def test_an_answered_prompt_returns_empty_in_the_next_cycle(self, owner_client, workspace):
        question, _ = _answered(owner_client, workspace)
        seen = []
        for _ in range(39):
            seen.append(founder_cards.current(workspace).key)
            founder_cards.skip(workspace, _showing(workspace).id)
        assert question.key not in seen
        question.refresh_from_db()
        assert (question.closed_as, question.draft) == ("", "")
        for _ in range(40):
            seen.append(founder_cards.current(workspace).key)
            founder_cards.skip(workspace, _showing(workspace).id)
        assert seen.count(question.key) == 1

    def test_both_kinds_appear_often_and_a_call_question_never_returns(self, api, owner_client, workspace):
        assert _cards(api, *[_call(n) for n in range(1, 31)]) == 30
        kinds, calls = [], []
        for _ in range(60):
            question = founder_cards.current(workspace)
            kinds.append(question.kind)
            if question.kind == "call":
                calls.append(question.key)
            _act(owner_client, workspace, question, "skip")
        assert len(calls) == len(set(calls))
        # An even chance each time: fewer than ten of either kind in the first 60 is all but impossible.
        assert len(calls) >= 10 and kinds.count("prompt") >= 10
        # Every call question ends as skipped, and the prompts go on without them.
        for _ in range(200):
            founder_cards.skip(workspace, founder_cards.current(workspace).id)
        assert FounderQuestion.objects.filter(kind="call", closed_as="skipped").count() == 30
        assert founder_cards.current(workspace).kind == "prompt"

    def test_a_call_question_expires_after_21_days(self, api, workspace):
        _cards(api, _call())
        row = FounderQuestion.objects.get(kind="call")
        assert dt.timedelta(days=20, hours=23) < row.expires_at - timezone.now() <= dt.timedelta(days=21)
        row.expires_at = timezone.now() - dt.timedelta(minutes=1)
        row.showing = True
        row.save()
        assert founder_cards.current(workspace).kind == "prompt"
        row.refresh_from_db()
        assert (row.closed_as, row.showing) == ("expired", False)

    def test_a_reload_keeps_the_question(self, owner_client, workspace):
        first = owner_client.get(_page(workspace)).context["question"]
        for _ in range(5):
            assert owner_client.get(_page(workspace)).context["question"].id == first.id

    def test_a_second_press_of_skip_skips_nothing_more(self, owner_client, workspace):
        question = founder_cards.current(workspace)
        _act(owner_client, workspace, question, "skip")
        following = _showing(workspace)
        _act(owner_client, workspace, question, "skip")
        assert _showing(workspace).id == following.id


@pytest.mark.django_db
class TestThePage:
    def test_it_shows_one_question_its_label_a_plain_text_box_and_two_buttons(self, api, owner_client, workspace):
        founder_cards.current(workspace)
        html = owner_client.get(_page(workspace)).content.decode()
        assert html.count("data-question=") == 1
        assert "Founder prompt" in html
        assert html.count("data-autosave-field") == 1
        assert "data-skip" in html and "data-write" in html
        assert 'data-tab="questions" class="type-tab active"' in html
        _cards(api, _call())
        FounderQuestion.objects.filter(showing=True).update(showing=False)
        FounderQuestion.objects.filter(kind="call").update(showing=True)
        html = owner_client.get(_page(workspace)).content.decode()
        assert "From your calls, 14 December" in html

    def test_the_text_saves_by_itself_exactly_and_a_reload_shows_it(self, owner_client, workspace):
        question = founder_cards.current(workspace)
        r = _act(owner_client, workspace, question, "save", words=WORDS)
        assert (r.status_code, r["X-Autosave"]) == (200, "saved")
        assert _showing(workspace).draft == WORDS
        assert owner_client.get(_page(workspace)).context["question"].draft == WORDS
        # An emptied box saves too.
        _act(owner_client, workspace, question, "save", words="")
        assert _showing(workspace).draft == ""

    def test_a_save_for_a_question_that_left_the_page_is_refused(self, owner_client, workspace):
        question = founder_cards.current(workspace)
        _act(owner_client, workspace, question, "skip")
        r = _act(owner_client, workspace, question, "save", words="Late words")
        assert r.status_code == 410
        assert not FounderQuestion.objects.exclude(draft="").exists()

    def test_write_it_without_words_keeps_the_question(self, owner_client, workspace):
        question = founder_cards.current(workspace)
        _act(owner_client, workspace, question, "save", words="  \n ")
        _act(owner_client, workspace, question, "write")
        assert not FounderAnswer.objects.exists()
        assert _showing(workspace).id == question.id

    def test_permissions(self, client, workspace):
        question = founder_cards.current(workspace)
        assert client.get(_page(workspace)).status_code == 302
        assert _act(client, workspace, question, "skip").status_code == 302
        editor = _client_for(workspace, "editor", "cards-editor@example.com")
        assert editor.get(_page(workspace)).status_code == 200
        for action in ("save", "skip", "write"):
            assert _act(editor, workspace, question, action, words="x").status_code == 403
        assert _showing(workspace).draft == ""


@pytest.mark.django_db
class TestAnAnswer:
    def test_it_keeps_his_exact_words_with_where_the_question_came_from(self, api, owner, owner_client, workspace):
        _cards(api, _call())
        FounderQuestion.objects.filter(kind="call").update(showing=True)
        question, answer = _answered(owner_client, workspace)
        assert answer.words == WORDS
        assert (answer.question_text, answer.source) == (question.text, "https://docs.example/1")
        assert (answer.question_kind, answer.call_date, answer.created_by) == ("call", dt.date(2026, 12, 14), owner)
        question.refresh_from_db()
        assert question.closed_as == "answered"
        # The next question is on the page, and the answer is listed with its state.
        html = owner_client.get(_page(workspace)).content.decode()
        assert _showing(workspace).id != question.id
        assert "Choosing the format" in html and 'hx-trigger="every 5s"' in html

    def test_only_a_mac_that_names_the_kind_gets_the_job(self, api, owner_client, workspace):
        _answered(owner_client, workspace)
        assert _post_json(api, "/api/v1/review/jobs/claim", {}).json()["job"] is None
        others = [k for k in jobs.KINDS if k != "answer"]
        assert _post_json(api, "/api/v1/review/jobs/claim", {"kinds": others}).json()["job"] is None
        job = _claim(api)
        assert (job["kind"], job["answer"]["words"]) == ("answer", WORDS)
        assert _claim(api) is None

    @pytest.mark.parametrize(
        ("fmt", "written"),
        [("tweet", ["tweet"]), ("linkedin", ["linkedin"]), ("thought", ["linkedin", "script", "tweet"])],
    )
    def test_the_format_queues_the_usual_writing_with_no_approval(
        self, api, owner_client, workspace, linkedin, fmt, written
    ):
        question, answer = _answered(owner_client, workspace)
        r = _place(api, _claim(api), fmt)
        assert r.status_code == 200, r.content
        answer.refresh_from_db()
        idea = answer.idea
        row = idea.review_idea
        assert (answer.status, row.pipeline, row.source_id) == ("placed", fmt, f"answer:{answer.id}")
        assert sorted(idea.outputs.values_list("format", flat=True)) == written
        assert set(idea.outputs.values_list("status", flat=True)) == {IdeaOutput.Status.QUEUED}
        research = row.research
        assert research["owner_notes"] == WORDS
        assert (research["surprise_url"], research.get("content_lane")) == (
            "eliot:notes",
            None if fmt == "thought" else "founder",
        )
        # The question travels as context, and only there.
        context = research.pop("question_context")
        assert (context["question"], context["source"]) == (question.text, "Founder prompt")
        assert "not evidence" in context["use"]
        assert question.text not in str(research)
        assert question.text not in idea.description
        html = owner_client.get(_page(workspace)).content.decode()
        assert "The printer that caught fire" in html
        assert ideas.PIPELINE_LABELS[fmt] in html
        assert founder_cards.recent(workspace)[0]["state"] == "Queued"
        # A repeat of the report changes nothing.
        again = _post_json(
            api,
            f"/api/v1/review/founder-answers/{answer.id}/placed",
            {
                "claim_token": str(answer.claim_token),
                "format": fmt,
                "title": "Again",
                "quote": "The printer caught fire.",
                "observation": "Again",
            },
        )
        assert again.status_code == 200
        assert ReviewIdea.objects.filter(source_id=f"answer:{answer.id}").count() == 1

    def test_a_tweet_finished_after_its_answers_idea_was_discarded_is_not_added(self, api, owner_client, workspace):
        """An answer written as a tweet is the one idea whose own type is a tweet. It shows on no Ideas board, so
        the chat is where it is discarded."""
        from .test_idea_formats import _chat_move

        _, answer = _answered(owner_client, workspace)
        assert _place(api, _claim(api)).status_code == 200
        answer.refresh_from_db()
        assert ReviewIdea.objects.get(idea=answer.idea).pipeline == "tweet"
        job = _post_json(api, "/api/v1/review/jobs/claim", {"kinds": ["write"]}).json()["job"]
        _chat_move(owner_client, api, workspace, answer.idea_id, "discard the printer answer", column="Discarded")
        r = _post_json(
            api,
            f"/api/v1/review/outputs/{job['output']['id']}/tweet",
            {
                "claim_token": job["output"]["claim_token"],
                "tweet": {"text": "The printer caught fire.", "max_chars": 280},
            },
        )
        assert r.status_code == 409 and "discarded" in r.content.decode()
        assert not Tweet.objects.filter(workspace=workspace).exists()

    def test_a_tweet_answers_card_names_its_idea_without_a_link(self, api, owner_client, workspace):
        """An idea whose own type is a tweet shows on no Ideas board, so its tweet names the idea in plain text."""
        import re

        _answered(owner_client, workspace)
        assert _place(api, _claim(api)).status_code == 200
        _write_tweet_for(api, _post_json(api, "/api/v1/review/jobs/claim", {"kinds": ["write"]}).json()["job"])
        page = owner_client.get(reverse("review:tweets", kwargs={"workspace_id": workspace.id})).content.decode()
        assert re.search(
            r"<span [^>]*data-tweet-idea>From the idea [^<]*The printer that caught fire[^<]*</span>", page
        )
        assert not re.search(r"<a [^>]*data-tweet-idea", page) and "/ideas/tweets/" not in page

    def test_a_tweet_answer_reaches_review_and_waits_for_schedule(self, api, owner_client, workspace):
        _, answer = _answered(owner_client, workspace)
        assert _place(api, _claim(api)).status_code == 200
        job = _post_json(api, "/api/v1/review/jobs/claim", {"kinds": ["write"]}).json()["job"]
        assert job["idea"]["research"]["owner_notes"] == WORDS
        _write_tweet_for(api, job)
        written = IdeaOutput.objects.get(id=job["output"]["id"])
        assert (written.status, written.tweet_id is not None) == ("written", True)
        assert written.tweet.status == "review"
        answer.refresh_from_db()
        view = founder_cards.recent(workspace)[0]
        assert (view["state"], view["working"]) == ("Written", False)
        assert view["link"]

    def test_a_linkedin_answer_queues_one_silent_write_request(self, api, owner_client, workspace, linkedin):
        _answered(owner_client, workspace)
        _place(api, _claim(api), "linkedin")
        assert WorkspaceChatRequest.objects.filter(workspace=workspace, status="queued").count() == 1

    def test_the_writers_get_the_notes_without_the_name_and_his_words_stay(self, api, owner_client, workspace):
        _, answer = _answered(owner_client, workspace, "Acme Example called. The printer caught fire.")
        r = _place(api, _claim(api), notes="[a client] called. The printer caught fire.")
        assert r.status_code == 200, r.content
        answer.refresh_from_db()
        assert answer.words == "Acme Example called. The printer caught fire."
        assert "Acme" not in str(answer.idea.review_idea.research)
        assert "Acme" not in answer.idea.description + answer.idea.title

    def test_bad_reports_are_refused(self, api, owner_client, workspace):
        _answered(owner_client, workspace)
        job = _claim(api)
        assert _place(api, job, "essay").status_code == 422
        assert _place(api, job, quote="Words he never typed").status_code == 422
        assert _place(api, job, title=" ").status_code == 422
        other = {"answer": {**job["answer"], "claim_token": "00000000-0000-4000-8000-000000000000"}}
        assert _place(api, other).status_code == 409
        assert not Idea.objects.filter(workspace=workspace).exists()

    def test_a_failure_shows_its_reason_and_try_again_queues_it(self, api, owner_client, workspace):
        _, answer = _answered(owner_client, workspace)
        job = _claim(api)
        url = f"/api/v1/review/founder-answers/{answer.id}/fail"
        r = _post_json(api, url, {"claim_token": job["answer"]["claim_token"], "reason": "The model didn't answer."})
        assert r.status_code == 200, r.content
        html = owner_client.get(_page(workspace)).content.decode()
        assert "The model didn" in html and "data-answer-retry" in html
        retry = reverse("review:answer_retry", kwargs={"workspace_id": workspace.id, "answer_id": answer.id})
        assert owner_client.post(retry).status_code == 302
        assert _claim(api)["answer"]["words"] == WORDS

    def test_a_failed_writer_can_be_tried_again_from_the_page(self, api, owner_client, workspace):
        _, answer = _answered(owner_client, workspace)
        _place(api, _claim(api))
        IdeaOutput.objects.update(status="failed", failure_reason="It stopped.")
        assert founder_cards.recent(workspace)[0]["state"] == "Not written"
        retry = reverse("review:answer_retry", kwargs={"workspace_id": workspace.id, "answer_id": answer.id})
        owner_client.post(retry)
        assert IdeaOutput.objects.get().status == "queued"

    def test_a_claim_that_ran_out_is_given_again(self, api, owner_client, workspace):
        _answered(owner_client, workspace)
        first = _claim(api)
        FounderAnswer.objects.update(claim_expires_at=timezone.now() - dt.timedelta(minutes=1))
        assert _claim(api)["answer"]["id"] == first["answer"]["id"]
        assert _place(api, first).status_code == 409


@pytest.mark.django_db
class TestTheDailyClearing:
    @pytest.mark.parametrize("column", ["Ideas", "Write these", "Discarded"])
    def test_an_answer_is_never_cleared_and_never_expires(self, api, owner_client, workspace, column):
        _, answer = _answered(owner_client, workspace)
        _place(api, _claim(api))
        answer.refresh_from_db()
        idea = answer.idea
        ideas.cancel_queued(idea)
        Idea.objects.filter(id=idea.id).update(
            group=ideas.ensure_columns(workspace)[column], created_at=timezone.now() - dt.timedelta(days=90)
        )
        later = timezone.now() + dt.timedelta(days=90)
        assert ideas.clear_workspace(workspace, later).cleared == []
        assert ReviewIdea.objects.get(idea=idea).cleared_at is None
        assert FounderAnswer.objects.get().words == WORDS


@pytest.mark.django_db
class TestCallCards:
    def test_a_repeat_adds_nothing_even_after_he_closed_it(self, api, owner_client, workspace):
        assert _cards(api, _call(1), _call(2)) == 2
        assert _cards(api, _call(1), _call(2)) == 0
        # The same question under another key.
        assert _cards(api, {**_call(3), "question": _call(1)["question"].upper()}) == 0
        FounderQuestion.objects.filter(kind="call").update(closed_as="skipped")
        assert _cards(api, _call(1)) == 0
        listed = api.get("/api/v1/review/founder-cards").json()["cards"]
        assert {c["key"] for c in listed} == {"doc-1:1", "doc-2:1"}
        assert {c["closed_as"] for c in listed} == {"skipped"}

    def test_a_card_without_its_question_or_with_a_bad_date_is_refused(self, api):
        for bad in ({"key": "a"}, {"question": "b"}, {"key": "a", "question": "b", "call_date": "soon"}):
            assert _post_json(api, "/api/v1/review/founder-cards", {"cards": [_call(), bad]}).status_code == 422
        assert not FounderQuestion.objects.filter(kind="call").exists()
