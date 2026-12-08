# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""Tweets: the Mac submits written tweets, the owner reviews them on the Tweets page, and the Mac posts the approved ones.

Runs against the real PostgreSQL test database, through the real API with a real key.
"""

from __future__ import annotations

import base64
import datetime as dt

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.review import tweets
from apps.review.models import Tweet, WorkspaceChatMessage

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

CONTEXT = {
    "headliner": "Meta",
    "story": "Meta nears a deal to rent Google chips from Crux AI.",
    "happened": "2 December 2026",
    "fact": "Alphabet counted $16.8 billion from Crux in its backlog.",
    "fact_quote": "included $16.8 billion associated with a multi-year commercial agreement with Crux AI",
    "fact_url": "https://example.com/10q",
    "common_take": "Meta is hedging against Nvidia.",
    "take": "Google's backlog gets sturdier once Meta pays the rent.",
    "checks": [
        {"claim": "The backlog figure", "quote": "included $16.8 billion", "url": "https://example.com/10q"},
        {"claim": "A bad link", "quote": "x", "url": "javascript:alert(1)"},
    ],
    "sources": ["https://example.com/10q"],
}


def _row(n=1, text="Meta rents Google chips. Alphabet already counted $16.8 billion of it.", **extra):
    return {
        "source_id": f"tweets:2026-12-03-am:{n}",
        "batch": "2026-12-03-am",
        "number": n,
        "text": text,
        "context": CONTEXT,
        **extra,
    }


def _send(api, rows=None, **extra):
    r = _post_json(api, "/api/v1/review/tweets", {"tweets": rows or [_row(1), _row(2)], **extra})
    assert r.status_code == 200, r.content
    return r.json()


def _act(client, workspace, tweet_id, action, **data):
    url = reverse("review:tweet_action", kwargs={"workspace_id": workspace.id, "tweet_id": tweet_id, "action": action})
    return client.post(url, data, HTTP_HX_REQUEST="true")


def _claim(api):
    r = _post_json(api, "/api/v1/review/tweets/claim", {})
    assert r.status_code == 200, r.content
    return r.json()["job"]


@pytest.mark.django_db
class TestSubmit:
    def test_tweets_arrive_for_review_and_a_repeat_makes_no_copy(self, api, workspace):
        first = _send(api, announce="2 tweets are ready on the Tweets page.")
        assert first["created"] == 2
        assert WorkspaceChatMessage.objects.filter(workspace=workspace, body__contains="Tweets page").count() == 1
        again = _send(api, [_row(1, text="A second wording of the same tweet.")], announce="Again.")
        assert again["created"] == 0
        assert Tweet.objects.filter(workspace=workspace).count() == 2
        assert Tweet.objects.get(source_id="tweets:2026-12-03-am:1").text == "A second wording of the same tweet."
        assert WorkspaceChatMessage.objects.filter(workspace=workspace).count() == 1

    def test_a_repeat_submit_never_overwrites_the_owners_edit(self, api, owner_client, workspace):
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        assert _act(owner_client, workspace, tweet_id, "save", text="My own wording.").status_code == 200
        _send(api, [_row(1, text="The agent's later wording.")])
        assert Tweet.objects.get(id=tweet_id).text == "My own wording."

    def test_an_over_limit_tweet_arrives_as_a_draft_but_an_empty_one_is_refused(self, api):
        text = "x" * 281
        tweet_id = _send(api, [_row(1, text=text)])["tweets"][0]["id"]
        tweet = Tweet.objects.get(id=tweet_id)
        assert (tweet.text, tweet.status) == (text, "review")
        assert _claim(api) is None
        r = _post_json(api, "/api/v1/review/tweets", {"tweets": [_row(2, text="  ")]})
        assert r.status_code == 422, r.content
        assert Tweet.objects.count() == 1
        assert tweets.weighted_length("abc https://example.com/a/very/long/path?with=query") == 27

    def test_submit_needs_the_submit_scope(self, workspace, owner, linkedin):
        issued = _issue(workspace, owner, [linkedin], ["claim_revisions"])
        key = _SecureClient(HTTP_AUTHORIZATION=f"Bearer {issued.plaintext_token}")
        assert _post_json(key, "/api/v1/review/tweets", {"tweets": [_row(1)]}).status_code == 403


@pytest.mark.django_db
class TestPage:
    def test_the_page_shows_each_tweet_with_its_background(self, api, owner_client, workspace):
        _send(api)
        html = owner_client.get(reverse("review:tweets", kwargs={"workspace_id": workspace.id})).content.decode()
        assert html.count('class="tweet-card"') == 2
        for words in [
            "What happened",
            "Meta nears a deal",
            "The fact most people missed",
            "$16.8 billion",
            "What everyone says",
            "Meta is hedging against Nvidia.",
            "Facts checked on their pages",
            "Approve and post",
            "Discard",
            "Rewrite",
        ]:
            assert words in html, words
        assert 'href="https://example.com/10q"' in html
        assert "javascript:alert" not in html

    def test_an_edit_is_saved_and_marked(self, api, owner_client, workspace):
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        r = _act(owner_client, workspace, tweet_id, "save", text="Shorter, in my words.\r\n\r\nSecond line.  ")
        assert r.status_code == 200
        assert Tweet.objects.get(id=tweet_id).text == "Shorter, in my words.\n\nSecond line."
        assert "Edited by you" in r.content.decode()
        longer = _act(owner_client, workspace, tweet_id, "save", text="x" * 300)
        assert longer.status_code == 200
        assert Tweet.objects.get(id=tweet_id).text == "x" * 300
        assert "300 of 280 characters" in longer.content.decode()
        assert _claim(api) is None
        assert _act(owner_client, workspace, tweet_id, "save", text="  ").status_code == 422
        assert Tweet.objects.get(id=tweet_id).text == "x" * 300

    def test_discard_and_bring_back(self, api, owner_client, workspace):
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        assert "Bring back" in _act(owner_client, workspace, tweet_id, "discard").content.decode()
        assert Tweet.objects.get(id=tweet_id).status == "discarded"
        assert _claim(api) is None
        assert _act(owner_client, workspace, tweet_id, "restore").status_code == 200
        assert Tweet.objects.get(id=tweet_id).status == "review"

    def test_new_tweets_arrive_on_an_open_page(self, api, owner_client, workspace):
        url = reverse("review:tweets_new", kwargs={"workspace_id": workspace.id})
        assert owner_client.get(url).status_code == 204
        _send(api, [_row(1)])
        newest = Tweet.objects.get().created_at
        first = owner_client.get(url)
        assert first.status_code == 200 and 'class="tweet-card"' in first.content.decode()
        assert owner_client.get(url, {"since": newest.isoformat()}).status_code == 204


@pytest.mark.django_db
class TestApproveAndPost:
    @pytest.mark.parametrize("connected", [False, True])
    @pytest.mark.parametrize("supplied_text", [False, True])
    @pytest.mark.parametrize("text", ["x" * 281, "\u754c" * 141])
    def test_over_limit_text_never_creates_a_post_or_mac_job(
        self, api, owner_client, workspace, x_account, connected, supplied_text, text
    ):
        from apps.composer.models import PlatformPost, Post

        if not connected:
            x_account.connection_status = "disconnected"
            x_account.save(update_fields=["connection_status"])
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        assert _act(owner_client, workspace, tweet_id, "save", text=text).status_code == 200
        r = _act(owner_client, workspace, tweet_id, "approve", **({"text": text} if supplied_text else {}))
        assert r.status_code == 422 and "characters" in r.content.decode()
        tweet = Tweet.objects.get(id=tweet_id)
        assert (tweet.text, tweet.status, tweet.decided_by_id, tweet.platform_post_id) == (text, "review", None, None)
        assert not Post.objects.exists() and not PlatformPost.objects.exists()
        assert _claim(api) is None

    def test_empty_approval_keeps_the_existing_draft(self, api, owner_client, workspace):
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        r = _act(owner_client, workspace, tweet_id, "approve", text=" \n ")
        assert r.status_code == 422 and "empty" in r.content.decode()
        tweet = Tweet.objects.get(id=tweet_id)
        assert (tweet.text, tweet.status) == (_row()["text"], "review")
        assert _claim(api) is None

    def test_nothing_is_claimed_before_approval(self, api):
        _send(api)
        assert _claim(api) is None

    def test_approve_saves_the_text_on_the_page_and_the_mac_posts_it(self, api, owner_client, owner, workspace):
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        r = _act(owner_client, workspace, tweet_id, "approve", text="The wording I approved.")
        assert r.status_code == 200 and "Your Mac posts it on X through Chrome within a minute" in r.content.decode()
        job = _claim(api)
        assert job["kind"] == "post" and job["tweet"]["text"] == "The wording I approved."
        assert Tweet.objects.get(id=tweet_id).status == "posting"
        assert _claim(api) is None
        wrong = _post_json(
            api, f"/api/v1/review/tweets/{tweet_id}/posted", {"claim_token": "00000000-0000-0000-0000-000000000000"}
        )
        assert wrong.status_code == 409
        done = _post_json(
            api,
            f"/api/v1/review/tweets/{tweet_id}/posted",
            {"claim_token": job["claim_token"], "url": "https://x.com/eliotpuplett"},
        )
        assert done.status_code == 200, done.content
        tweet = Tweet.objects.get(id=tweet_id)
        assert (tweet.status, tweet.decided_by, tweet.posted_url) == ("posted", owner, "https://x.com/eliotpuplett")
        card = owner_client.get(
            reverse("review:tweet_card", kwargs={"workspace_id": workspace.id, "tweet_id": tweet_id})
        ).content.decode()
        assert "Posted on X" in card and "hx-trigger" not in card
        assert _act(owner_client, workspace, tweet_id, "approve").status_code == 409

    def test_a_failed_post_shows_the_reason_and_can_be_approved_again(self, api, owner_client, workspace):
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        _act(owner_client, workspace, tweet_id, "approve")
        job = _claim(api)
        r = _post_json(
            api,
            f"/api/v1/review/tweets/{tweet_id}/post-failed",
            {"claim_token": job["claim_token"], "reason": "Chrome isn't open on the Mac."},
        )
        assert r.status_code == 200, r.content
        html = owner_client.get(reverse("review:tweets", kwargs={"workspace_id": workspace.id})).content.decode()
        assert "Chrome isn&#x27;t open on the Mac." in html and "Approve and try again" in html
        _act(owner_client, workspace, tweet_id, "approve")
        assert _claim(api)["kind"] == "post"

    def test_a_posting_claim_that_runs_out_is_never_posted_twice(self, api, owner_client, workspace):
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        _act(owner_client, workspace, tweet_id, "approve")
        _claim(api)
        Tweet.objects.filter(id=tweet_id).update(claim_expires_at=timezone.now() - dt.timedelta(minutes=1))
        assert _claim(api) is None
        tweet = Tweet.objects.get(id=tweet_id)
        assert tweet.status == "failed" and "didn't report back" in tweet.failure_reason

    def test_an_approved_tweet_can_be_stopped_before_the_mac_takes_it(self, api, owner_client, workspace):
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        _act(owner_client, workspace, tweet_id, "approve")
        assert _act(owner_client, workspace, tweet_id, "discard").status_code == 200
        assert _claim(api) is None


@pytest.mark.django_db
class TestRewrite:
    def test_over_limit_edits_and_rewrite_results_stay_drafts(self, api, owner_client, workspace):
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        edited = "My expanded explanation. " * 20
        r = _act(owner_client, workspace, tweet_id, "change", body="Make this fit.", text=edited)
        assert r.status_code == 200 and "Being rewritten" in r.content.decode()
        job = _claim(api)
        assert (job["kind"], job["tweet"]["text"], job["tweet"]["change_request"]) == (
            "rewrite", edited.strip(), "Make this fit."
        )
        rewritten = "A still lengthy revision. " * 20
        done = _post_json(
            api, f"/api/v1/review/tweets/{tweet_id}/rewritten",
            {"claim_token": job["claim_token"], "text": rewritten},
        )
        assert done.status_code == 200, done.content
        tweet = Tweet.objects.get(id=tweet_id)
        assert (tweet.text, tweet.written_text, tweet.status, tweet.change_request, tweet.claim_token) == (
            rewritten.strip(), rewritten.strip(), "review", "", None
        )
        assert _claim(api) is None
        assert _act(owner_client, workspace, tweet_id, "approve").status_code == 422

    def test_blank_rewrite_input_preserves_the_saved_text_and_empty_output_is_refused(
        self, api, owner_client, workspace
    ):
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        assert _act(owner_client, workspace, tweet_id, "change", body="Shorter.", text="  ").status_code == 200
        job = _claim(api)
        assert job["tweet"]["text"] == _row()["text"]
        done = _post_json(
            api, f"/api/v1/review/tweets/{tweet_id}/rewritten",
            {"claim_token": job["claim_token"], "text": "  "},
        )
        assert done.status_code == 422, done.content
        tweet = Tweet.objects.get(id=tweet_id)
        assert (tweet.text, tweet.status, tweet.change_request, str(tweet.claim_token)) == (
            _row()["text"], "review", "Shorter.", job["claim_token"]
        )

    def test_a_requested_change_goes_to_the_mac_and_comes_back(self, api, owner_client, workspace):
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        r = _act(
            owner_client,
            workspace,
            tweet_id,
            "change",
            body="Shorter, and harder on Zuckerberg.",
            text="My half-edited text.",
        )
        assert r.status_code == 200
        card = r.content.decode()
        assert "The agent is rewriting it" in card and "hx-trigger" in card and "Approve and post" not in card
        assert _act(owner_client, workspace, tweet_id, "approve").status_code == 409
        job = _claim(api)
        assert (job["kind"], job["tweet"]["change_request"], job["tweet"]["text"]) == (
            "rewrite",
            "Shorter, and harder on Zuckerberg.",
            "My half-edited text.",
        )
        assert _claim(api) is None
        done = _post_json(
            api,
            f"/api/v1/review/tweets/{tweet_id}/rewritten",
            {
                "claim_token": job["claim_token"],
                "text": "Zuckerberg now pays Google's rent.",
                "context": {**CONTEXT, "direction": "Shorter, and harder on Zuckerberg."},
            },
        )
        assert done.status_code == 200, done.content
        tweet = Tweet.objects.get(id=tweet_id)
        assert (tweet.text, tweet.change_request, tweet.status) == ("Zuckerberg now pays Google's rent.", "", "review")
        card = owner_client.get(
            reverse("review:tweet_card", kwargs={"workspace_id": workspace.id, "tweet_id": tweet_id})
        ).content.decode()
        assert "Your steer" in card and "Approve and post" in card

    def test_a_change_that_cannot_be_made_keeps_the_tweet_and_says_why(self, api, owner_client, workspace):
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        assert _act(owner_client, workspace, tweet_id, "change", body=" ").status_code == 422
        _act(owner_client, workspace, tweet_id, "change", body="Add the 2019 figure.")
        job = _claim(api)
        r = _post_json(
            api,
            f"/api/v1/review/tweets/{tweet_id}/rewrite-failed",
            {"claim_token": job["claim_token"], "reason": "The filing has no 2019 figure."},
        )
        assert r.status_code == 200, r.content
        card = owner_client.get(
            reverse("review:tweet_card", kwargs={"workspace_id": workspace.id, "tweet_id": tweet_id})
        ).content.decode()
        assert "The change wasn&#x27;t made: The filing has no 2019 figure." in card and "Approve and post" in card


PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"chart-bytes"
PNG_B64 = base64.b64encode(PNG_BYTES).decode()


@pytest.mark.django_db
class TestPictureAndVoice:
    def test_the_card_shows_the_picture_and_the_voice_verdict(self, api, owner_client, workspace):
        context = {
            **CONTEXT,
            "voice": {"pass": True, "verdict": "It states a view in his plain commercial terms."},
            "visual": {"kind": "chart", "why": "Two numbers compare faster as bars.", "title": "Backlog"},
        }
        tweet_id = _send(api, [_row(1, context=context, image_base64=PNG_B64)])["tweets"][0]["id"]
        page = owner_client.get(reverse("review:tweets", kwargs={"workspace_id": workspace.id})).content.decode()
        assert "It states a view in his plain commercial terms." in page
        assert "Two numbers compare faster as bars." in page and "This picture posts with the tweet." in page
        image = owner_client.get(
            reverse("review:tweet_image", kwargs={"workspace_id": workspace.id, "tweet_id": tweet_id})
        )
        assert image.status_code == 200 and image["Content-Type"] == "image/png" and image.content == PNG_BYTES

    def test_a_tweet_with_no_picture_has_no_image_and_cannot_toggle_one(self, api, owner_client, workspace):
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        url = reverse("review:tweet_image", kwargs={"workspace_id": workspace.id, "tweet_id": tweet_id})
        assert owner_client.get(url).status_code == 404
        assert _act(owner_client, workspace, tweet_id, "picture-off").status_code == 409

    def test_a_picture_that_is_not_a_png_is_refused(self, api):
        bad = base64.b64encode(b"<svg onload=alert(1)>").decode()
        r = _post_json(api, "/api/v1/review/tweets", {"tweets": [_row(1, image_base64=bad)]})
        assert r.status_code == 422 and Tweet.objects.count() == 0

    def test_the_mac_gets_the_picture_only_while_the_owner_keeps_it(self, api, owner_client, workspace):
        first, second = (
            t["id"] for t in _send(api, [_row(1, image_base64=PNG_B64), _row(2, image_base64=PNG_B64)])["tweets"]
        )
        off = _act(owner_client, workspace, first, "picture-off")
        assert off.status_code == 200 and "The tweet posts with no picture." in off.content.decode()
        assert _act(owner_client, workspace, first, "approve").status_code == 200
        job = _claim(api)
        assert (
            job["tweet"]["id"] == first and job["tweet"]["image_base64"] == "" and job["tweet"]["has_picture"] is False
        )
        assert _act(owner_client, workspace, second, "approve").status_code == 200
        job = _claim(api)
        assert job["tweet"]["id"] == second and base64.b64decode(job["tweet"]["image_base64"]) == PNG_BYTES

    def test_a_rewrite_replaces_the_picture(self, api, owner_client, workspace):
        tweet_id = _send(api, [_row(1, image_base64=PNG_B64)])["tweets"][0]["id"]
        assert _act(owner_client, workspace, tweet_id, "change", body="No chart, shorter.").status_code == 200
        job = _claim(api)
        assert job["kind"] == "rewrite"
        done = _post_json(
            api, f"/api/v1/review/tweets/{tweet_id}/rewritten", {"claim_token": job["claim_token"], "text": "Shorter."}
        )
        assert done.status_code == 200, done.content
        tweet = Tweet.objects.get(id=tweet_id)
        assert tweet.text == "Shorter." and not tweet.image


@pytest.mark.django_db
def test_the_page_script_passes_the_production_script_policy(api, owner_client, workspace):
    """The hosted hub blocks an inline script with no nonce and every inline handler."""
    import re

    _send(api, [_row(1)])
    page = owner_client.get(reverse("review:tweets", kwargs={"workspace_id": workspace.id})).content.decode()
    body = page[page.index("tweet-card") :]
    assert not re.search(r"<script(?![^>]*\bnonce=)(?![^>]*\bsrc=)", page)
    assert not re.search(r"\son[a-z]+=\"", body)


def test_the_left_navigation_links_the_tweets_page_with_the_waiting_count(api, owner_client, workspace):
    """Every hub page links the Tweets page from the left navigation, with the number of tweets to review."""
    import re

    _send(api, [_row(1), _row(2)])
    link = reverse("review:tweets", kwargs={"workspace_id": workspace.id})
    page = owner_client.get(reverse("calendar:calendar", kwargs={"workspace_id": workspace.id})).content.decode()
    item = re.search(
        rf'<a href="{re.escape(link)}" data-nav="tweets" class="mb-1 sidebar-nav-item\s*">(.*?)</a>', page, re.S
    )
    assert item, "the left navigation has no Tweets link"
    assert "Tweets" in item.group(1)
    assert '<span class="sidebar-badge">2</span>' in item.group(1)

    tweets_page = owner_client.get(link).content.decode()
    assert re.search(rf'<a href="{re.escape(link)}" data-nav="tweets" class="mb-1 sidebar-nav-item active">', tweets_page)


def _real_png() -> bytes:
    import io

    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (64, 32), (116, 65, 143)).save(out, format="PNG")
    return out.getvalue()


@pytest.fixture
def x_account(workspace):
    from apps.social_accounts.models import SocialAccount

    return SocialAccount.objects.create(
        workspace=workspace,
        platform="x",
        account_platform_id="x-1",
        account_name="Eliot Puplett",
        account_handle="eliotpuplett",
        connection_status="connected",
    )


@pytest.mark.django_db
class TestPostThroughTheXApi:
    """With a connected X account, approval hands the tweet to the hub's publish engine, not the Mac."""

    def _card(self, owner_client, workspace, tweet_id) -> str:
        url = reverse("review:tweet_card", kwargs={"workspace_id": workspace.id, "tweet_id": tweet_id})
        return owner_client.get(url).content.decode()

    def test_approve_schedules_a_hub_post_on_the_x_account_and_the_mac_gets_no_job(
        self, api, owner_client, owner, workspace, x_account
    ):
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        before = timezone.now()
        r = _act(owner_client, workspace, tweet_id, "approve", text="The wording I approved.")
        assert r.status_code == 200, r.content
        assert "Posting on X through the X API." in r.content.decode()
        tweet = Tweet.objects.select_related("platform_post__post").get(id=tweet_id)
        pp = tweet.platform_post
        assert (tweet.status, tweet.decided_by) == ("posting", owner)
        assert (pp.status, pp.social_account_id, pp.post.caption) == (
            "scheduled",
            x_account.id,
            "The wording I approved.",
        )
        assert before <= pp.scheduled_at <= timezone.now()
        assert _claim(api) is None

    def test_the_picture_goes_with_the_hub_post(self, api, owner_client, workspace, x_account):
        from apps.composer.models import PostMedia

        png = base64.b64encode(_real_png()).decode()
        tweet_id = _send(api, [_row(1, image_base64=png)])["tweets"][0]["id"]
        _act(owner_client, workspace, tweet_id, "approve")
        pp = Tweet.objects.get(id=tweet_id).platform_post
        media = list(PostMedia.objects.filter(post=pp.post).select_related("media_asset"))
        assert len(media) == 1 and media[0].media_asset.mime_type == "image/png"

    def test_a_picture_left_out_stays_out(self, api, owner_client, workspace, x_account):
        from apps.composer.models import PostMedia

        png = base64.b64encode(_real_png()).decode()
        tweet_id = _send(api, [_row(1, image_base64=png)])["tweets"][0]["id"]
        _act(owner_client, workspace, tweet_id, "picture-off")
        _act(owner_client, workspace, tweet_id, "approve")
        pp = Tweet.objects.get(id=tweet_id).platform_post
        assert not PostMedia.objects.filter(post=pp.post).exists()

    def test_a_published_hub_post_marks_the_tweet_posted_with_its_link(self, api, owner_client, workspace, x_account):
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        _act(owner_client, workspace, tweet_id, "approve")
        pp = Tweet.objects.get(id=tweet_id).platform_post
        published = timezone.now()
        type(pp).objects.filter(id=pp.id).update(status="published", platform_post_id="1864", published_at=published)
        self._card(owner_client, workspace, tweet_id)
        tweet = Tweet.objects.get(id=tweet_id)
        assert (tweet.status, tweet.posted_url, tweet.posted_at) == (
            "posted",
            "https://x.com/eliotpuplett/status/1864",
            published,
        )

    def test_a_failed_hub_post_shows_the_reason_and_approving_again_makes_a_fresh_post(
        self, api, owner_client, workspace, x_account
    ):
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        _act(owner_client, workspace, tweet_id, "approve")
        first = Tweet.objects.get(id=tweet_id).platform_post
        type(first).objects.filter(id=first.id).update(status="failed", publish_error="X has no credits left.")
        html = owner_client.get(reverse("review:tweets", kwargs={"workspace_id": workspace.id})).content.decode()
        assert "X has no credits left." in html
        assert Tweet.objects.get(id=tweet_id).status == "failed"
        _act(owner_client, workspace, tweet_id, "approve")
        second = Tweet.objects.get(id=tweet_id).platform_post
        assert second.id != first.id and second.status == "scheduled"

    def test_a_hub_post_still_retrying_keeps_the_tweet_posting_past_the_mac_claim_time(
        self, api, owner_client, workspace, x_account
    ):
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        _act(owner_client, workspace, tweet_id, "approve")
        Tweet.objects.filter(id=tweet_id).update(claim_expires_at=timezone.now() - dt.timedelta(hours=1))
        self._card(owner_client, workspace, tweet_id)
        assert Tweet.objects.get(id=tweet_id).status == "posting"

    def test_a_disconnected_x_account_leaves_the_tweet_for_the_mac(self, api, owner_client, workspace, x_account):
        x_account.connection_status = "disconnected"
        x_account.save(update_fields=["connection_status"])
        tweet_id = _send(api, [_row(1)])["tweets"][0]["id"]
        _act(owner_client, workspace, tweet_id, "approve")
        tweet = Tweet.objects.get(id=tweet_id)
        assert (tweet.status, tweet.platform_post_id) == ("approved", None)
        assert _claim(api)["kind"] == "post"
