# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""Autosave of the four text editors (EXE-296).

A save sent with ``X-Autosave: 1`` stores the text and answers with the pieces around the editor, never with the
editor. A stretch of editing by one person updates one version in place. Runs against the real PostgreSQL test
database, through the real pages.
"""

from __future__ import annotations

import html as html_lib
import re
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import PostVersion
from apps.composer.services import save_post_version
from apps.review import edits, essay_arguments, services
from apps.review.models import EditCheck, EssayArgument, EssayArgumentVersion, Tweet

from .test_edits import EDITED, _page, _tweet
from .test_essay_arguments import DRAFT, _arg_url, _drafted
from .test_essays import _essay_url, _write_essay
from .test_review import (  # noqa: F401 - pytest fixtures are found by name
    _submit,
    _url,
    api,
    bluesky,
    linkedin,
    owner,
    owner_client,
    workspace,
)

SAVED = {"HTTP_X_AUTOSAVE": "1"}
SECOND = EDITED + " One more sentence."


def _autosave(client, workspace, post, text, **extra):
    return client.post(_url("edit", workspace, post), {"text": text, **extra}, **SAVED)


def _owner_versions(post):
    return [v for v in post.versions.order_by("version_number") if (v.snapshot or {}).get("source") == "owner_edit"]


@pytest.mark.django_db
class TestLinkedInAutosave:
    def test_a_save_stores_the_text_and_answers_without_the_editor(
        self, api, owner_client, workspace, linkedin, bluesky
    ):
        post = _submit(api, linkedin, bluesky)
        r = _autosave(owner_client, workspace, post, EDITED)
        assert r.status_code == 200 and r["X-Autosave"] == "saved"
        post.refresh_from_db()
        assert post.caption == EDITED
        body = r.content.decode()
        assert "<textarea" not in body and 'id="review-preview"' not in body and "review-edit-text" not in body
        # The pieces around the editor: the poll, the note, and the check label.
        assert 'id="review-live"' in body and 'id="review-edit-note"' in body and 'data-edit-check="pending"' in body

    def test_the_poll_answers_204_with_the_token_and_version_the_save_carried(
        self, api, owner_client, workspace, linkedin
    ):
        post = _submit(api, linkedin)
        before = html_lib.unescape(owner_client.get(_url("item", workspace, post)).content.decode())
        assert "v=1" in before
        r = _autosave(owner_client, workspace, post, EDITED)
        href = html_lib.unescape(re.search(r'hx-get="([^"]+)"', r.content.decode()).group(1))
        query = href.split("?", 1)[1]
        since, v = re.search(r"since=([^&]+)&v=(\d+)", query).groups()
        assert v == str(services.latest_version_number(post))
        poll = owner_client.get(_url("live", workspace, post) + f"?since={since}&v={v}")
        assert poll.status_code == 204

    def test_a_poll_while_editing_keeps_the_preview_and_the_old_token(
        self, api, owner, owner_client, workspace, linkedin
    ):
        post = _submit(api, linkedin)
        stale_token, stale_v = services.state_token(post), services.latest_version_number(post)
        save_post_version(post, None, extra={"source": "producer", "note": "The agent changed it."})
        url = _url("live", workspace, post)
        r = owner_client.get(f"{url}?since={stale_token}&v={stale_v}&editing=1")
        body = html_lib.unescape(r.content.decode())
        assert r.status_code == 200 and "<textarea" not in body.split('id="review-live"')[0]
        assert 'id="review-preview"' not in body and f"since={stale_token}&v={stale_v}" in body
        # With nothing in the editor, the same poll brings the agent's version.
        r = owner_client.get(f"{url}?since={stale_token}&v={stale_v}")
        assert 'id="review-preview"' in r.content.decode()

    def test_two_saves_inside_the_window_leave_one_owner_edit_version_with_the_second_text(
        self, api, owner, owner_client, workspace, linkedin
    ):
        post = _submit(api, linkedin)
        before = post.versions.count()
        _autosave(owner_client, workspace, post, EDITED)
        _autosave(owner_client, workspace, post, SECOND)
        assert post.versions.count() == before + 1
        (version,) = _owner_versions(post)
        assert version.snapshot["caption"] == SECOND and version.created_by == owner
        # The one check waiting is for the second text and points at that version.
        queued = EditCheck.objects.filter(status="queued")
        assert [(c.text, c.version_id) for c in queued] == [(SECOND, version.id)]
        assert EditCheck.objects.filter(status="skipped").count() == 1
        # The label still shows: the in-place update didn't make the version "later" than the check.
        assert edits.post_state(post).state == "pending"

    def test_a_save_after_an_agent_version_adds_a_version_and_leaves_the_agents_alone(
        self, api, owner, owner_client, workspace, linkedin
    ):
        post = _submit(api, linkedin)
        _autosave(owner_client, workspace, post, EDITED)
        post.refresh_from_db()
        agent = save_post_version(post, None, extra={"source": "producer", "note": "The agent changed it."})
        count = post.versions.count()
        r = _autosave(owner_client, workspace, post, SECOND, base=EDITED)
        assert r.status_code == 200
        assert post.versions.count() == count + 1
        agent.refresh_from_db()
        assert agent.snapshot["source"] == "producer"
        assert post.versions.order_by("-version_number").first().snapshot["source"] == "owner_edit"

    def test_a_save_after_the_window_adds_a_version(self, api, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        _autosave(owner_client, workspace, post, EDITED)
        PostVersion.objects.filter(post=post, version_number=post.versions.count()).update(
            created_at=timezone.now() - timedelta(minutes=11)
        )
        count = post.versions.count()
        _autosave(owner_client, workspace, post, SECOND)
        assert post.versions.count() == count + 1
        assert len(_owner_versions(post)) == 2

    def test_another_persons_edit_is_not_overwritten(self, api, owner, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        _autosave(owner_client, workspace, post, EDITED)
        PostVersion.objects.filter(post=post, version_number=post.versions.count()).update(created_by=None)
        count = post.versions.count()
        _autosave(owner_client, workspace, post, SECOND)
        assert post.versions.count() == count + 1

    def test_an_empty_text_stores_nothing(self, api, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        caption, count = post.caption, post.versions.count()
        r = _autosave(owner_client, workspace, post, "   \n ")
        assert r.status_code == 422 or r.status_code == 400
        post.refresh_from_db()
        assert post.caption == caption and post.versions.count() == count and not EditCheck.objects.exists()

    def test_a_save_over_text_the_page_never_saw_is_refused(self, api, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        stored = post.caption
        _autosave(owner_client, workspace, post, EDITED)
        r = _autosave(owner_client, workspace, post, SECOND, base=stored)
        assert r.status_code == 409 and "changed while you were editing" in r.content.decode()
        post.refresh_from_db()
        assert post.caption == EDITED

    def test_a_refusal_comes_back_as_the_servers_sentence(self, api, owner, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        services.queue_revision(
            post,
            owner,
            "Shorter.",
            {"kind": "platform", "platform_post_id": post.platform_posts.get().id},
        )
        r = _autosave(owner_client, workspace, post, EDITED)
        assert r.status_code == 409 and r["Content-Type"].startswith("text/plain")
        assert "The agent is changing this post." in r.content.decode()

    def test_the_page_has_no_save_button_and_no_unsaved_warning(self, api, owner_client, workspace, linkedin):
        post = _submit(api, linkedin)
        page = _page(owner_client, workspace, post)
        assert "Save edit" not in page and "isn't saved" not in page and "data-edit-save" not in page
        assert 'data-autosave="post-' in page and "data-autosave-status" in page and "js/autosave.js" in page


@pytest.mark.django_db
class TestTweetAutosave:
    def _url(self, workspace, tweet):
        return reverse(
            "review:tweet_action", kwargs={"workspace_id": workspace.id, "tweet_id": tweet.id, "action": "save"}
        )

    def test_a_save_stores_the_text_and_answers_without_the_editor(self, owner_client, workspace):
        tweet = _tweet(workspace)
        r = owner_client.post(self._url(workspace, tweet), {"text": "My own wording."}, **SAVED)
        assert r.status_code == 200 and r["X-Autosave"] == "saved"
        assert Tweet.objects.get(id=tweet.id).text == "My own wording."
        body = r.content.decode()
        assert "<textarea" not in body and "tweet-card" not in body
        assert f'id="tweet-check-{tweet.id}"' in body and f'id="tweet-edited-{tweet.id}"' in body
        assert "display:none" not in body

    def test_two_saves_leave_one_waiting_check_for_the_newest_text(self, owner_client, workspace):
        tweet = _tweet(workspace)
        owner_client.post(self._url(workspace, tweet), {"text": "First wording."}, **SAVED)
        owner_client.post(self._url(workspace, tweet), {"text": "Second wording."}, **SAVED)
        assert [c.text for c in EditCheck.objects.filter(status="queued")] == ["Second wording."]

    def test_an_empty_text_stores_nothing(self, owner_client, workspace):
        tweet = _tweet(workspace)
        r = owner_client.post(self._url(workspace, tweet), {"text": "  "}, **SAVED)
        assert r.status_code >= 400 and "empty" in r.content.decode()
        assert Tweet.objects.get(id=tweet.id).text == tweet.text and not EditCheck.objects.exists()

    def test_a_refusal_comes_back_as_text(self, owner_client, workspace):
        tweet = _tweet(workspace)
        Tweet.objects.filter(id=tweet.id).update(change_request="Shorter")
        r = owner_client.post(self._url(workspace, tweet), {"text": "Mine."}, **SAVED)
        assert r.status_code == 409 and r.content.decode().startswith("The agent is rewriting this tweet.")


@pytest.mark.django_db
class TestEssayAutosave:
    def test_a_save_stores_the_edit_and_answers_without_the_editor(self, api, owner_client, workspace, linkedin):
        from apps.review import essays

        from .test_essays import _essay_idea

        idea_id = _essay_idea(api, owner_client, workspace)
        essay, _, _ = _write_essay(api, linkedin, workspace, idea_id)
        r = owner_client.post(
            _essay_url(workspace, essay, "save"),
            {"title": "My title", "subtitle": "", "body": "My body."},
            **SAVED,
        )
        assert r.status_code == 200 and r["X-Autosave"] == "saved"
        essay.refresh_from_db()
        assert (essay.title, essay.body) == ("My title", "My body.")
        body = r.content.decode()
        assert "<textarea" not in body and "<input" not in body and 'id="essay-check"' in body
        assert 'id="essay-edited"' in body and "display:none" not in body
        assert essays.check_state(essay) is not None
        empty = owner_client.post(
            _essay_url(workspace, essay, "save"), {"title": "My title", "subtitle": "", "body": " "}, **SAVED
        )
        assert empty.status_code >= 400 and "empty" in empty.content.decode()
        essay.refresh_from_db()
        assert essay.body == "My body."

    def test_the_page_has_no_save_button(self, api, owner_client, workspace, linkedin):
        from .test_essays import _essay_idea

        idea_id = _essay_idea(api, owner_client, workspace)
        essay, _, _ = _write_essay(api, linkedin, workspace, idea_id)
        page = owner_client.get(_essay_url(workspace, essay)).content.decode()
        assert ">Save edit<" not in page and "data-save\n" not in page and "data-cancel" not in page
        assert page.count("data-autosave-field") == 3 and "js/autosave.js" in page


@pytest.mark.django_db
class TestArgumentAutosave:
    def test_a_save_answers_without_the_editor_and_two_saves_make_one_version(
        self, api, owner, owner_client, workspace
    ):
        _, arg = _drafted(api, workspace, owner_client)
        url = _arg_url(workspace, arg, "save")
        first, second = DRAFT + "\n\nOne more line.", DRAFT + "\n\nOne more line, and another."
        r = owner_client.post(url, {"text": first}, **SAVED)
        assert r.status_code == 200 and r["X-Autosave"] == "saved"
        body = r.content.decode()
        assert "<textarea" not in body and 'id="argument-check"' in body and 'id="argument-versions"' in body
        owner_client.post(url, {"text": second}, **SAVED)
        arg.refresh_from_db()
        edits_ = list(arg.versions.filter(source="edit"))
        assert arg.text == second.strip() and len(edits_) == 1 and edits_[0].text == second.strip()
        assert arg.versions.count() == 2 and edits_[0].created_by == owner

    def test_a_save_after_a_gpt_version_or_the_window_adds_a_version(self, api, owner, owner_client, workspace):
        _, arg = _drafted(api, workspace, owner_client)
        url = _arg_url(workspace, arg, "save")
        owner_client.post(url, {"text": DRAFT + "\n\nA."}, **SAVED)
        # A version GPT wrote is never overwritten.
        essay_arguments._version(arg, "revision", DRAFT + "\n\nB.", note="GPT revised it.")
        EssayArgument.objects.filter(id=arg.id).update(text=DRAFT + "\n\nB.")
        owner_client.post(url, {"text": DRAFT + "\n\nC."}, **SAVED)
        assert [v.source for v in arg.versions.order_by("number")] == ["draft", "edit", "revision", "edit"]
        assert arg.versions.get(source="revision").text == DRAFT + "\n\nB."
        # After the window, an edit adds a version.
        last = arg.versions.order_by("-number").first()
        EssayArgumentVersion.objects.filter(id=last.id).update(created_at=timezone.now() - timedelta(minutes=11))
        owner_client.post(url, {"text": DRAFT + "\n\nD."}, **SAVED)
        assert arg.versions.count() == 5

    def test_an_empty_text_stores_nothing_and_the_page_has_no_save_button(self, api, owner_client, workspace):
        _, arg = _drafted(api, workspace, owner_client)
        r = owner_client.post(_arg_url(workspace, arg, "save"), {"text": " "}, **SAVED)
        assert r.status_code >= 400 and "empty" in r.content.decode()
        arg.refresh_from_db()
        assert arg.text == DRAFT.strip() and arg.versions.count() == 1
        page = owner_client.get(_arg_url(workspace, arg)).content.decode()
        assert ">Save edit<" not in page and "data-cancel" not in page and "data-autosave-field" in page
