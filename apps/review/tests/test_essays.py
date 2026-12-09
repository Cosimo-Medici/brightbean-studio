# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""Long-form essays (EXE-282 phase 7).

Essay on an idea ticks and locks the LinkedIn post and the tweet that introduce it. The essay waits in Writing until
the owner approves its argument (test_essay_arguments.py), and only a Mac that claims with ``essays`` writes it. The Mac sends the essay, the
tweet, and the post it submitted; both introduction pieces hold the placeholder and can't post until the owner saves
the essay's Substack address. The essay's default time is the next open Wednesday at 8:00 a.m. New York time. Runs
against the real PostgreSQL test database through the real API, with a real key, and the real pages.
"""

from __future__ import annotations

import datetime as dt
import html as html_lib
import re

import pytest
from django.core.files.base import ContentFile
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import Post
from apps.review import essay_arguments, essays, ideas, markdown, posting_days, services, tweets
from apps.review.models import (
    EditCheck,
    Essay,
    EssayArgument,
    IdeaOutput,
    ReviewIdea,
    Tweet,
    WorkspaceChatMessage,
)
from apps.review.posting_days import POSTING_ZONE
from apps.review.services import ReviewError

from .test_idea_formats import _board, _chat_request, _claim, _column, _formats, _ideas, _move, _weekly
from .test_review import (  # noqa: F401 - pytest fixtures are found by name
    _asset,
    _post_json,
    api,
    bluesky,
    linkedin,
    owner,
    owner_client,
    workspace,
)

NY = POSTING_ZONE
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64
PH = essays.PLACEHOLDER
SOURCES = [
    {"name": "the 10-K", "url": "https://example.com/10k"},
    {"name": "Reuters", "url": "https://example.com/reuters"},
]
ARGUMENT = {
    "claim": "The chip deal is a floor, so Amazon gains either way.",
    "common_take": {"text": "Anthropic is buying scale."},
    "facts": [
        {"fact": "The floor is $110 billion.", "quote": "at least $110 billion", "url": "https://example.com/10k"},
        {"fact": "The term runs 8 years.", "quote": "a term of 8 years", "url": "https://example.com/10k"},
    ],
    "opposing": {"who": "A Bernstein analyst", "quote": "It is a bet on demand.", "url": "https://example.com/reuters"},
}


def ny(*args) -> dt.datetime:
    return dt.datetime(*args, tzinfo=NY)


def _body(words=1200, extra=""):
    """A Markdown essay of about *words* words that names both sources with links and says "I"."""
    para = (
        "I think the [10-K](https://example.com/10k) shows a floor of $110 billion over 8 years, "
        "and [Reuters](https://example.com/reuters) reports the common reading. "
    )
    filler = " ".join(["The lenders price the floor and the term."] * ((words - 40) // 8))
    return f"{para}\n\n## The floor\n\n{filler}\n\n{extra}".strip()


def _essay_idea(api, owner_client, workspace, n=1):
    idea_id = _ideas(api, f"2026-12-0{n}", [_weekly(n)])[0]["id"]
    assert _formats(owner_client, workspace, idea_id, ["essay"]).status_code == 200
    _move(owner_client, workspace, idea_id, "Write these")
    return idea_id


ARGUMENT_TEXT = (
    "## The claim\n\nThe chip deal is a floor, so Amazon gains either way.\n\n"
    "## The points, in order\n\n1. The floor is $110 billion over 8 years.\n\n"
    "## The strongest counterargument\n\nA Bernstein analyst calls it a bet on demand.\n\n"
    "## The ending\n\nThe floor protects Amazon."
)


def _release(idea_id):
    """The owner approved the essay's argument: the essay can be claimed."""
    out = IdeaOutput.objects.get(idea_id=idea_id, format="essay")
    arg = essay_arguments.ensure(out)
    EssayArgument.objects.filter(id=arg.id).update(
        status="approved", text=ARGUMENT_TEXT, drafted_text=ARGUMENT_TEXT, approved_at=timezone.now()
    )


def _intro_post(api, linkedin, idea_id, media_id):
    body = {
        "type": "image_post",
        "producer": "weekly-posts",
        "source_id": f"essay:{idea_id}:1",
        "run_folder": "/Users/owner/ideas/essay-run",
        "title": "Anthropic chip deal essay",
        "ready": True,
        "platform_versions": [
            {
                "account_id": str(linkedin.id),
                "caption": f"The deal is a floor.\n\nWhy it matters to lenders.\n\nThe essay: {PH}",
                "media_ids": [str(media_id)],
                "alt_texts": ["A cartoon"],
            }
        ],
    }
    r = _post_json(api, "/api/v1/review/items", body)
    assert r.status_code in (200, 201), r.content
    return Post.objects.get(id=r.json()["item"]["id"])


def _write_essay(
    api,
    linkedin,
    workspace,
    idea_id,
    *,
    body=None,
    title="Amazon wins the Anthropic chip deal either way",
    missing=None,
):
    """Do what the Mac does: claim the essay, upload the cartoon, submit the post, then send the essay and tweet.

    *missing* maps a piece the Mac couldn't write ("post" or "tweet") to its reason: that piece isn't sent."""
    missing = missing or {}
    _release(idea_id)
    job = _claim(api, kinds=["write"], shared_argument=True, essays=True)
    assert job["output"]["format"] == "essay"
    cartoon = _asset(workspace, name="essay-cartoon.png")
    cartoon.file.save("essay-cartoon.png", ContentFile(PNG), save=True)
    post = None if "post" in missing else _intro_post(api, linkedin, idea_id, cartoon.id)
    payload = {
        "claim_token": job["output"]["claim_token"],
        "written_from": "argument",
        "intro_post_id": str(post.id) if post else None,
        "essay": {
            "title": title,
            "subtitle": "The chip floor protects Amazon and leaves the risk with investors",
            "body": body or _body(),
            "context": {"argument": ARGUMENT, "sources": SOURCES},
            "cartoon_media_id": str(cartoon.id),
            "cartoon_alt": "Two executives on a seesaw of chips",
        },
        "tweet": {"text": f"Amazon wins the Anthropic chip deal either way. {PH}", "context": {"story": "Chips"}},
    }
    if "tweet" in missing:
        del payload["tweet"]
    if missing:
        payload["missing"] = [{"piece": k, "reason": v} for k, v in missing.items()]
    r = _post_json(api, f"/api/v1/review/outputs/{job['output']['id']}/essay", payload)
    assert r.status_code == 200, r.content
    return Essay.objects.get(id=r.json()["essay"]["id"]), post, cartoon


def _essay_url(workspace, essay, action=None):
    if action:
        return reverse(
            "review:essay_action", kwargs={"workspace_id": workspace.id, "essay_id": essay.id, "action": action}
        )
    return reverse("review:essay", kwargs={"workspace_id": workspace.id, "essay_id": essay.id})


def _page(client, url):
    return html_lib.unescape(client.get(url).content.decode())


def _pick(at: dt.datetime) -> dict:
    """The Schedule panel's day and time inputs for *at*, in New York time."""
    local = at.astimezone(NY)
    return {"date": local.date().isoformat(), "time": local.strftime("%H:%M")}


# ---------------------------------------------------------------------------
# 1. The Essay toggle
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestTheToggle:
    def test_essay_ticks_and_locks_the_post_and_the_tweet(self, api, owner_client, workspace):
        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        r = _formats(owner_client, workspace, idea_id, ["essay"])
        assert r.status_code == 200
        html = r.content.decode()
        assert ReviewIdea.objects.get(idea_id=idea_id).formats == ["essay", "linkedin", "tweet"]
        for fmt in ("linkedin", "tweet"):
            box = html.split(f'value="{fmt}" class=')[1].split(">")[0]
            assert "checked" in box and "disabled" in box and "data-locked" in box
            # A disabled box isn't sent, so a hidden input keeps the format in the form.
            assert f'<input type="hidden" name="formats" value="{fmt}">' in html
        essay_box = html.split('value="essay" class=')[1].split(">")[0]
        assert "checked" in essay_box and "disabled" not in essay_box
        assert "The post and tweet introduce the essay." in html
        # Unticking Essay sends the two locked formats, which become a standalone post and tweet.
        _formats(owner_client, workspace, idea_id, ["linkedin", "tweet"])
        assert ReviewIdea.objects.get(idea_id=idea_id).formats == ["linkedin", "tweet"]
        assert "The post and tweet introduce the essay." not in _board(owner_client, workspace)

    def test_a_research_suggestion_of_an_essay_is_not_ticked_for_the_owner(self, api, workspace):
        idea = _ideas(api, "2026-12-07", [_weekly(1, suggested_formats=["essay", "linkedin"])])[0]
        assert idea["suggested_formats"] == ["essay", "linkedin"] and idea["formats"] == ["linkedin"]

    def test_also_write_as_essay_keeps_the_written_pieces(self, api, owner_client, workspace, linkedin):
        from .test_shared_argument import _also_url, _written_post

        idea_id = _ideas(api, "2026-12-07", [_weekly(1)])[0]["id"]
        _move(owner_client, workspace, idea_id, "Write these")
        post = _written_post(api, owner_client, workspace, linkedin, idea_id)
        assert _column(idea_id) == "Written"
        r = owner_client.post(_also_url(workspace, idea_id, "essay"), HTTP_HX_REQUEST="true")
        assert r.status_code == 200
        outs = {o.format: o for o in IdeaOutput.objects.filter(idea_id=idea_id)}
        # Only the essay is queued: its writer writes its own post and tweet. The standalone post stays.
        assert set(outs) == {"linkedin", "essay"} and outs["linkedin"].post_id == post.id
        assert outs["essay"].status == "queued" and outs["essay"].not_before is None
        assert EssayArgument.objects.get(output=outs["essay"]).status == "drafting"
        assert _column(idea_id) == "Writing"


# ---------------------------------------------------------------------------
# 2. Writing after the argument is approved
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestWriting:
    def test_the_essay_waits_in_writing_for_its_argument(self, api, owner_client, workspace):
        idea_id = _essay_idea(api, owner_client, workspace)
        out = IdeaOutput.objects.get(idea_id=idea_id)
        # One job: the essay. Its writer writes the post and the tweet that introduce it. No writing day.
        assert out.format == "essay" and list(IdeaOutput.objects.filter(idea_id=idea_id)) == [out]
        assert out.not_before is None
        assert EssayArgument.objects.get(output=out).status == "drafting"
        assert _column(idea_id) == "Writing"
        board = _board(owner_client, workspace)
        assert 'data-format="essay" data-status="queued"' in board and "drafts the argument" in board

    def test_only_a_mac_that_writes_essays_claims_one_and_only_after_approval(self, api, owner_client, workspace):
        idea_id = _essay_idea(api, owner_client, workspace)
        assert _claim(api, kinds=["write"], shared_argument=True, essays=True) is None
        _release(idea_id)
        # A Mac from before essays never gets one.
        assert _claim(api, kinds=["write"], shared_argument=True) is None
        job = _claim(api, kinds=["write"], shared_argument=True, essays=True)
        assert job["output"]["format"] == "essay" and job["idea"]["id"] == idea_id
        # The job carries the approved argument as the essay's only brief.
        assert job["essay_argument"]["text"] == ARGUMENT_TEXT and job["essay_argument"]["status"] == "approved"
        out = IdeaOutput.objects.get(id=job["output"]["id"])
        # The writing, the cartoon, and the pieces take hours: the claim lasts four.
        assert out.claim_expires_at - out.claimed_at == dt.timedelta(hours=4)

    def test_the_monday_release_is_gone(self, api):
        assert not hasattr(posting_days, "essay_write_release")
        assert not hasattr(ideas, "write_essay_today")

    def test_an_older_hub_refuses_the_essay_kind_with_422_naming_it(self, api):
        # The engine reads this answer to drop the kind (an unknown kind on any hub).
        r = _post_json(api, "/api/v1/review/jobs/claim", {"kinds": ["essay", "paint"]})
        assert r.status_code == 422 and "paint" in r.content.decode()


# ---------------------------------------------------------------------------
# 3 to 5. The written essay, its cartoon, and the introduction pieces
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestTheWrittenEssay:
    def test_the_essay_arrives_with_its_cartoon_post_and_tweet(self, api, owner_client, workspace, linkedin):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, post, cartoon = _write_essay(api, linkedin, workspace, idea_id)
        assert (essay.status, str(essay.idea_id), essay.written_body) == ("review", idea_id, essay.body)
        # One cartoon: the essay's header picture and the introduction post's picture.
        assert essay.cartoon_id == cartoon.id
        assert list(post.media_attachments.values_list("media_asset_id", flat=True)) == [cartoon.id]
        assert essay.intro_post_id == post.id and PH in essay.intro_tweet.text
        out = IdeaOutput.objects.get(idea_id=idea_id, format="essay")
        assert (out.status, out.essay_id, out.written_from) == ("written", essay.id, "argument")
        assert _column(idea_id) == "Written"
        assert f'href="{_essay_url(workspace, essay)}"' in _board(owner_client, workspace)
        assert "Open the essay" in _board(owner_client, workspace)
        assert WorkspaceChatMessage.objects.filter(body__contains="ready to review on the Essays page").exists()
        # The pieces link the essay.
        item = _page(owner_client, reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": post.id}))
        assert "Introduces the essay: <a" in item and essay.title in item
        page = _page(owner_client, reverse("review:tweets", kwargs={"workspace_id": workspace.id}))
        assert "data-introduces" in page and essay.title in page

    def test_the_pieces_must_hold_the_placeholder(self, api, owner_client, workspace, linkedin):
        idea_id = _essay_idea(api, owner_client, workspace)
        _release(idea_id)
        job = _claim(api, kinds=["write"], essays=True)
        r = _post_json(
            api,
            f"/api/v1/review/outputs/{job['output']['id']}/essay",
            {
                "claim_token": job["output"]["claim_token"],
                "essay": {"title": "T", "subtitle": "S", "body": "B"},
                "tweet": {"text": "No link here"},
            },
        )
        assert r.status_code == 422 and PH in r.content.decode()
        assert not Essay.objects.exists()

    def test_a_piece_posts_nothing_until_the_owner_schedules_it(self, api, owner, owner_client, workspace, linkedin):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, post, _ = _write_essay(api, linkedin, workspace, idea_id)
        assert set(post.platform_posts.values_list("status", flat=True)) == {"pending_review"}
        assert Tweet.objects.get(id=essay.intro_tweet_id).status == "review"
        assert not essays.intro_scheduled(essay, "post") and not essays.intro_scheduled(essay, "tweet")
        # The post page: "Not scheduled", and a Schedule panel that names the default in words.
        item = _page(owner_client, reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": post.id}))
        assert 'data-state="held"' in item and "Not scheduled. It introduces an essay" in item
        assert "data-schedule-panel" in item and "Schedule at the default time" in item
        assert "The default: the next open business-day slot after the essay is published." in item
        # The tweet card: the same, with the tweet's default.
        card = _page(owner_client, reverse("review:tweets", kwargs={"workspace_id": workspace.id}))
        assert "data-held-note" in card and "Not scheduled. It introduces an essay" in card
        assert "The default: 30 minutes after the essay is published." in card and "Post immediately" not in card
        # The essay page lists both as not scheduled.
        page = _page(owner_client, _essay_url(workspace, essay))
        assert page.count("data-intro-state>Not scheduled<") == 2

    def test_schedule_before_the_address_holds_no_slot(self, api, owner, owner_client, workspace, linkedin):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, post, _ = _write_essay(api, linkedin, workspace, idea_id)
        # The essay has no time yet: Schedule at the default records the press and nothing else.
        r = owner_client.post(
            reverse("review:schedule", kwargs={"workspace_id": workspace.id, "post_id": post.id}), {"when": "default"}
        )
        assert r.status_code == 302
        tweet = Tweet.objects.get(id=essay.intro_tweet_id)
        r = owner_client.post(
            reverse(
                "review:tweet_action", kwargs={"workspace_id": workspace.id, "tweet_id": tweet.id, "action": "schedule"}
            ),
            {"when": "default", "text": tweet.text},
            HTTP_HX_REQUEST="true",
        )
        assert r.status_code == 200
        essay.refresh_from_db()
        assert essays.intro_scheduled(essay, "post") and essays.intro_scheduled(essay, "tweet")
        assert (essay.intro_post_at, essay.intro_tweet_at) == (None, None)
        assert essay.intro_post_scheduled_by_id == owner.id
        # Neither piece holds a slot: the post waits for review with no time, the tweet stays in review.
        pp = post.platform_posts.get()
        assert (pp.status, pp.scheduled_at) == ("pending_review", None)
        assert (Tweet.objects.get(id=tweet.id).status, Tweet.objects.get(id=tweet.id).scheduled_at) == ("review", None)
        held = "Scheduled: waits for the essay's address"
        assert held in r.content.decode()
        assert "It posts 30 minutes after the essay is published." in html_lib.unescape(r.content.decode())
        item = _page(owner_client, reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": post.id}))
        assert 'data-state="scheduled-held"' in item and "Change time" in item and "data-unschedule" in item
        assert "It posts in the next open business-day slot after the essay is published." in item
        page = _page(owner_client, _essay_url(workspace, essay))
        assert page.count(f"data-intro-state>{held}<") == 2

    def test_a_picked_time_before_the_essay_is_refused(self, api, owner, owner_client, workspace, linkedin):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, post, _ = _write_essay(api, linkedin, workspace, idea_id)
        essay = essays.schedule(essay, owner)
        early = essay.scheduled_at - dt.timedelta(hours=1)
        with pytest.raises(ReviewError, match="Pick a time after the essay's time, Wednesday,"):
            tweets.schedule(essay.intro_tweet, owner, at=early)
        with pytest.raises(ReviewError, match="so it can't post before it"):
            services.schedule_post(post, owner, at=early)
        essay.refresh_from_db()
        assert not essays.intro_scheduled(essay, "post") and not essays.intro_scheduled(essay, "tweet")
        # The page says why in words.
        r = owner_client.post(
            reverse("review:schedule", kwargs={"workspace_id": workspace.id, "post_id": post.id}),
            {"when": "pick", **_pick(early)},
            follow=True,
        )
        refused = html_lib.unescape(r.content.decode())
        assert "The LinkedIn post introduces the essay, so it can't post before it." in refused
        assert "a.m.." not in refused and "p.m.." not in refused

    def test_unschedule_takes_back_the_press(self, api, owner, owner_client, workspace, linkedin):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, post, _ = _write_essay(api, linkedin, workspace, idea_id)
        essay = essays.schedule(essay, owner)
        services.schedule_post(post, owner, at=essay.scheduled_at + dt.timedelta(days=1))
        tweets.schedule(essay.intro_tweet, owner)
        r = owner_client.post(
            reverse("review:unschedule", kwargs={"workspace_id": workspace.id, "post_id": post.id}), follow=True
        )
        assert "Unscheduled. It stays in review and posts nothing until you schedule it." in html_lib.unescape(
            r.content.decode()
        )
        r = owner_client.post(
            reverse(
                "review:tweet_action",
                kwargs={"workspace_id": workspace.id, "tweet_id": essay.intro_tweet_id, "action": "unschedule"},
            ),
            HTTP_HX_REQUEST="true",
        )
        assert r.status_code == 200 and "Not scheduled. It introduces an essay" in html_lib.unescape(r.content.decode())
        essay.refresh_from_db()
        assert not essays.intro_scheduled(essay, "post") and not essays.intro_scheduled(essay, "tweet")
        assert essay.intro_post_at is None
        with pytest.raises(ReviewError, match="This tweet isn't scheduled."):
            tweets.unschedule(essay.intro_tweet)
        # Published with neither scheduled: both stay in review.
        essays.published(essay, owner, substack_url="https://eliot.substack.com/p/x")
        assert post.platform_posts.get().status == "pending_review"
        assert Tweet.objects.get(id=essay.intro_tweet_id).status == "review"

    def test_the_placeholder_counts_as_a_link_in_a_tweet(self):
        assert tweets.weighted_length(f"Read it. {PH}") == len("Read it. ") + 23


# ---------------------------------------------------------------------------
# 6. The Essays pages
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestThePages:
    def test_the_list_groups_essays_and_the_nav_counts_the_waiting(self, api, owner_client, workspace, linkedin):
        writing_id = _essay_idea(api, owner_client, workspace, n=2)
        idea_id = _essay_idea(api, owner_client, workspace, n=1)
        essay, _, _ = _write_essay(api, linkedin, workspace, idea_id)
        html = _page(owner_client, reverse("review:essays", kwargs={"workspace_id": workspace.id}))
        assert 'data-nav="essays"' in html and 'data-essays-waiting title="Essays waiting for you">1<' in html
        writing = html.split('data-essay-group="writing"')[1].split("</section>")[0]
        assert Essay.objects.count() == 1 and "Argument being drafted" in writing
        assert ideas.Idea.objects.get(id=writing_id).title in writing
        review = html.split('data-essay-group="review"')[1].split("</section>")[0]
        assert essay.title in review and "Ready for review" in review

    def test_the_essay_page_shows_the_editor_preview_cartoon_sources_and_pieces(
        self, api, owner_client, workspace, linkedin
    ):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, post, cartoon = _write_essay(api, linkedin, workspace, idea_id)
        html = _page(owner_client, _essay_url(workspace, essay))
        assert 'name="title"' in html and 'name="subtitle"' in html and "data-essay-body" in html
        assert "<h2>The floor</h2>" in html  # the rendered preview
        assert "data-essay-cartoon" in html and "Two executives on a seesaw of chips" in html
        assert "Schedule for Wednesday," in html and "at 8:00 a.m." in html
        assert "A Bernstein analyst" in html and "https://example.com/10k" in html
        assert 'data-intro="post"' in html and 'data-intro="tweet"' in html
        assert "Publishing the essay doesn't post them." in html and "data-intro-time" in html
        # No inline handlers: the hosted hub blocks them.
        assert not re.search(r"\son[a-z]+=", html.split("data-essay-page")[1])

    def test_the_preview_renders_what_the_owner_types_sanitized(self, api, owner_client, workspace, linkedin):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, _, _ = _write_essay(api, linkedin, workspace, idea_id)
        url = reverse("review:essay_preview", kwargs={"workspace_id": workspace.id, "essay_id": essay.id})
        r = owner_client.post(url, {"title": "T", "subtitle": "S", "body": "## Hi\n\n<script>alert(1)</script>"})
        html = r.content.decode()
        assert "<h2>Hi</h2>" in html and "<script>alert(1)" not in html and "&lt;script&gt;" in html


class TestMarkdown:
    def test_the_supported_markdown_renders(self):
        out = markdown.render_html(
            "# Title\n\nI said **bold** and *soft* and `code`.\n\n> A quote\n\n- one\n- two\n\n1. first\n2. second\n\n"
            "See [the filing](https://example.com/a?b=1&c=2)."
        )
        assert "<h2>Title</h2>" in out and "<strong>bold</strong>" in out and "<em>soft</em>" in out
        assert "<code>code</code>" in out and "<blockquote><p>A quote</p></blockquote>" in out
        assert "<ul><li>one</li><li>two</li></ul>" in out and "<ol><li>first</li><li>second</li></ol>" in out
        assert (
            '<a href="https://example.com/a?b=1&amp;c=2" target="_blank" rel="noopener noreferrer">the filing</a>'
            in out
        )

    @pytest.mark.parametrize(
        "attack",
        [
            "<script>alert(1)</script>",
            '<img src=x onerror="alert(1)">',
            "[click](javascript:alert(1))",
            "[click](data:text/html;base64,PHNjcmlwdD4=)",
            '[x](https://example.com/" onmouseover="alert(1))',
            "<a href='javascript:alert(1)'>x</a>",
            "**<b onclick=alert(1)>x</b>**",
        ],
    )
    def test_no_markup_or_script_survives(self, attack):
        out = markdown.render_html(attack)
        assert not re.search(r"<[a-z]+[^>]*\son[a-z]+=", out)
        assert 'href="javascript' not in out and 'href="data' not in out and "<b " not in out
        assert not re.search(r"<(script|img|iframe)", out)

    def test_words_and_links_count_like_the_mac(self):
        body = "I read [the 10-K](https://example.com/10k).\n\n## A heading\n\n- 39% of it"
        assert markdown.plain_words(body) == ["I", "read", "the", "10-K.", "A", "heading", "39%", "of", "it"]
        assert markdown.links(body) == ["https://example.com/10k"]


# ---------------------------------------------------------------------------
# 7. The essay's schedule, and the defaults that follow it
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestTheSchedule:
    def _essay(self, workspace, n, **kw):
        return Essay.objects.create(workspace=workspace, source_id=f"t:{n}", title=f"Essay {n}", body="x", **kw)

    def test_the_default_is_the_next_wednesday_at_8_am_at_least_24_hours_away(self, workspace, owner):
        e = self._essay(workspace, 1)
        # Tuesday 15 December at 9:00 a.m.: Wednesday the 16th is 23 hours away, so the 23rd.
        assert essays.default_slot(e, ny(2026, 12, 15, 9, 0)) == ny(2026, 12, 23, 8, 0)
        # Monday 14 December: the 16th.
        assert essays.default_slot(e, ny(2026, 12, 14, 9, 0)) == ny(2026, 12, 16, 8, 0)
        # Veterans Day, Wednesday 11 November 2026, is skipped.
        assert essays.default_slot(e, ny(2026, 11, 8, 9, 0)) == ny(2026, 11, 18, 8, 0)

    def test_one_essay_a_wednesday(self, workspace, owner):
        now = ny(2026, 12, 14, 9, 0)
        first, second = self._essay(workspace, 1), self._essay(workspace, 2)
        assert essays.schedule(first, owner, now=now).scheduled_at == ny(2026, 12, 16, 8, 0)
        assert essays.schedule(second, owner, now=now).scheduled_at == ny(2026, 12, 23, 8, 0)
        # A scheduled essay keeps its own Wednesday when scheduled again.
        assert essays.default_slot(first, now) == ny(2026, 12, 16, 8, 0)
        # A picked time on a day another essay holds is refused.
        third = self._essay(workspace, 3)
        with pytest.raises(ReviewError, match="Another essay is set for Wednesday, 16 December"):
            essays.schedule(third, owner, at=ny(2026, 12, 16, 15, 0), now=now)
        # Unschedule opens the day.
        essays.unschedule(first)
        assert Essay.objects.get(id=first.id).status == "review"
        assert essays.schedule(third, owner, at=ny(2026, 12, 16, 15, 0), now=now).scheduled_at == ny(
            2026, 12, 16, 15, 0
        )

    def test_the_introduction_defaults_follow_a_moved_essay_and_picked_times_stay(
        self, api, owner, owner_client, workspace, linkedin
    ):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, post, _ = _write_essay(api, linkedin, workspace, idea_id)
        now = timezone.now()
        first = essays.default_slot(essay, now)
        essay = essays.schedule(essay, owner, now=now)
        assert essays.intro_tweet_time(essay, now) == (first + dt.timedelta(minutes=30), False)
        post_at, picked = essays.intro_post_time(essay, now)
        # The next open slot on a business day after the essay: 12:15 p.m. the next posting day.
        assert not picked and post_at.astimezone(NY).time() == dt.time(12, 15)
        assert post_at.astimezone(NY).date() > first.astimezone(NY).date()
        # The essay moves a week: both defaults move with it.
        later = first + dt.timedelta(days=7)
        essay = essays.schedule(essay, owner, at=later, now=now)
        assert essays.intro_tweet_time(essay, now)[0] == later + dt.timedelta(minutes=30)
        assert essays.intro_post_time(essay, now)[0] > later
        # The owner schedules the post at its default and the tweet at a picked time. The default follows the
        # essay when it moves again; the picked time stays, and the page flags it once it falls before the essay.
        services.schedule_post(post, owner)
        picked_at = later + dt.timedelta(hours=3)
        tweets.schedule(Essay.objects.get(id=essay.id).intro_tweet, owner, at=picked_at)
        latest = later + dt.timedelta(days=7)
        essay = essays.schedule(Essay.objects.get(id=essay.id), owner, at=latest, now=now)
        assert essays.intro_tweet_time(essay, now) == (picked_at, True)
        post_at, picked = essays.intro_post_time(essay, now)
        assert not picked and post_at > latest
        assert essays.intro_early(essay, "tweet") == picked_at and essays.intro_early(essay, "post") is None
        page = _page(owner_client, _essay_url(workspace, essay))
        tweet_row = page.split('data-intro="tweet"')[1].split("</li>")[0]
        assert "data-intro-early" in tweet_row and "That's before the essay's time," in tweet_row
        assert "so pick a later time." in tweet_row and "p.m.." not in tweet_row

    def test_the_page_schedules_changes_time_and_unschedules(self, api, owner_client, workspace, linkedin):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, _, _ = _write_essay(api, linkedin, workspace, idea_id)
        owner_client.post(_essay_url(workspace, essay, "schedule"), {"when": "default"})
        essay.refresh_from_db()
        assert essay.status == "scheduled" and essay.scheduled_at.astimezone(NY).weekday() == 2
        html = _page(owner_client, _essay_url(workspace, essay))
        assert "Change time" in html and "data-unschedule" in html
        # The pieces that introduce it are not scheduled until he schedules each on its page.
        assert "Open the LinkedIn post" in html and "Open the tweet" in html
        assert html.count("data-intro-state>Not scheduled<") == 2
        assert "Its default time is 30 minutes after the essay is published." in html
        services.schedule_post(essay.intro_post, essay.decided_by)
        tweets.schedule(essay.intro_tweet, essay.decided_by)
        html = _page(owner_client, _essay_url(workspace, essay))
        assert "At the essay's time, that's Wednesday," in html
        item = _page(
            owner_client, reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": essay.intro_post_id})
        )
        card = _page(owner_client, reverse("review:tweets", kwargs={"workspace_id": workspace.id}))
        for page in (html, item, card):
            assert re.search(r"that's \w+day, \d+ \w+ at \d+:\d\d [ap]\.m\.[\s<]", page)
            assert "a.m.." not in page and "p.m.." not in page
        day = (essay.scheduled_at + dt.timedelta(days=1)).astimezone(NY).date()
        owner_client.post(
            _essay_url(workspace, essay, "schedule"), {"when": "pick", "date": day.isoformat(), "time": "09:30"}
        )
        essay.refresh_from_db()
        assert essay.scheduled_at == ny(day.year, day.month, day.day, 9, 30) and essay.time_picked
        owner_client.post(_essay_url(workspace, essay, "unschedule"))
        essay.refresh_from_db()
        assert (essay.status, essay.scheduled_at) == ("review", None)


# ---------------------------------------------------------------------------
# Direct edits and the chat change
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestAPickedTimeIsOpenFromThePresentMinute:
    SENTENCE = "That time has passed. Pick the present minute or a later one."

    @pytest.mark.parametrize("ahead_seconds", [60, 0])
    def test_the_essay_takes_a_time_one_minute_ahead_or_in_the_present_minute(self, workspace, owner, ahead_seconds):
        now = timezone.now().replace(second=30, microsecond=0)
        at = now.replace(second=0) + dt.timedelta(seconds=ahead_seconds)
        essay = Essay.objects.create(workspace=workspace, source_id="t:min", title="Essay", body="x")
        assert essays.schedule(essay, owner, at=at, now=now).scheduled_at == at

    def test_the_essay_refuses_an_earlier_minute(self, workspace, owner):
        now = timezone.now().replace(second=30, microsecond=0)
        essay = Essay.objects.create(workspace=workspace, source_id="t:past", title="Essay", body="x")
        with pytest.raises(ReviewError, match="That time has passed"):
            essays.schedule(essay, owner, at=now.replace(second=0) - dt.timedelta(minutes=1), now=now)
        assert Essay.objects.get(id=essay.id).status == "review"

    @pytest.mark.parametrize("ahead_seconds", [60, 0])
    def test_the_introduction_pieces_take_the_same_times(
        self, api, owner, owner_client, workspace, linkedin, ahead_seconds
    ):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, post, _ = _write_essay(api, linkedin, workspace, idea_id)
        now = timezone.now().replace(second=30, microsecond=0)
        at = now.replace(second=0) + dt.timedelta(seconds=ahead_seconds)
        assert essays.hold_post(post, owner, at=at, now=now)
        assert essays.hold_tweet(essay.intro_tweet, owner, at=at, now=now)
        essay.refresh_from_db()
        assert (essay.intro_post_at, essay.intro_tweet_at) == (at, at)

    def test_the_introduction_pieces_refuse_an_earlier_minute(self, api, owner, owner_client, workspace, linkedin):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, post, _ = _write_essay(api, linkedin, workspace, idea_id)
        now = timezone.now().replace(second=30, microsecond=0)
        past = now.replace(second=0) - dt.timedelta(minutes=1)
        with pytest.raises(ReviewError, match="That time has passed"):
            essays.hold_post(post, owner, at=past, now=now)
        with pytest.raises(ReviewError, match="That time has passed"):
            tweets.schedule(essay.intro_tweet, owner, at=past, now=now)


class TestEdits:
    def test_a_direct_edit_keeps_the_schedule_and_runs_the_checks(self, api, owner, owner_client, workspace, linkedin):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, _, _ = _write_essay(api, linkedin, workspace, idea_id)
        essay = essays.schedule(essay, owner)
        when = essay.scheduled_at
        # An edit that passes: the same facts, a little longer.
        r = owner_client.post(
            _essay_url(workspace, essay, "save"),
            {"title": essay.title, "subtitle": essay.subtitle, "body": essay.body + "\n\nI would add one more line."},
        )
        assert r.status_code == 302
        essay.refresh_from_db()
        assert (essay.status, essay.scheduled_at) == ("scheduled", when)
        check = EditCheck.objects.get(essay=essay, status="done")
        assert check.target == "essay" and check.warnings == []
        assert "Checks pass" in _page(owner_client, _essay_url(workspace, essay))

    def test_each_check_fails_and_names_the_problem(self, api, owner_client, workspace, linkedin):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, _, _ = _write_essay(api, linkedin, workspace, idea_id)
        short = "I wrote 42 words about [the 10-K](https://example.com/10k).\n\n" + "\n\n".join(
            f"# {letter}" for letter in "ABCDEFGHIJ"
        )
        warnings = essays.check_text(essay, title=" ".join(["word"] * 15), subtitle="Too short", body=short)
        joined = " ".join(warnings)
        assert "Essays run 1,000 to 3,000 words." in joined
        assert "The title is 15 words." in joined and "The subtitle is 2 words." in joined
        assert "10 section headings" in joined and "Use 9 or fewer." in joined
        assert "These numbers aren't in the essay GPT wrote or in its sources: 42." in joined
        assert "The link to Reuters is gone." in joined
        # And each passes on the essay GPT wrote.
        assert essays.check_text(essay, title=essay.title, subtitle=essay.subtitle, body=essay.body) == []
        # A number from the argument passes.
        ok = essays.check_text(
            essay, title=essay.title, subtitle=essay.subtitle, body=essay.body + " It is $110 billion."
        )
        assert ok == []

    def test_a_chat_change_goes_to_gpt_and_returns_a_scheduled_essay_to_review(
        self, api, owner, owner_client, workspace, linkedin
    ):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, _, _ = _write_essay(api, linkedin, workspace, idea_id)
        essays.schedule(essay, owner)
        owner_client.post(_essay_url(workspace, essay, "change"), {"body": "Make the opening shorter"})
        essay.refresh_from_db()
        assert (essay.status, essay.scheduled_at, essay.change_request) == ("review", None, "Make the opening shorter")
        assert "GPT is changing it" in _page(owner_client, _essay_url(workspace, essay))
        job = _claim(api, kinds=["essay"])
        assert job["kind"] == "essay" and job["change"] == "Make the opening shorter"
        assert job["essay"]["context"]["argument"]["claim"] == ARGUMENT["claim"]
        r = _post_json(
            api,
            f"/api/v1/review/essays/{essay.id}/changed",
            {
                "claim_token": job["essay"]["claim_token"],
                "title": essay.title,
                "subtitle": essay.subtitle,
                "body": "I cut the opening.\n\n" + essay.body,
                "reply": "I cut the opening to two sentences.",
            },
        )
        assert r.status_code == 200, r.content
        essay.refresh_from_db()
        assert essay.body.startswith("I cut the opening.") and essay.written_body == essay.body
        assert (essay.change_request, essay.change_reply) == ("", "I cut the opening to two sentences.")
        assert WorkspaceChatMessage.objects.filter(body__contains="I cut the opening to two sentences.").exists()

    def test_a_failed_change_keeps_the_text_and_says_why(self, api, owner_client, workspace, linkedin):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, _, _ = _write_essay(api, linkedin, workspace, idea_id)
        essays.request_change(essay, "Add a number")
        job = _claim(api, kinds=["essay"])
        r = _post_json(
            api,
            f"/api/v1/review/essays/{essay.id}/change-failed",
            {"claim_token": job["essay"]["claim_token"], "reason": "The new number has no source."},
        )
        assert r.status_code == 200
        essay.refresh_from_db()
        assert (essay.change_request, essay.change_note, essay.body) == (
            "",
            "The new number has no source.",
            essay.written_body,
        )
        # The claim is spent.
        again = _post_json(
            api,
            f"/api/v1/review/essays/{essay.id}/changed",
            {"claim_token": job["essay"]["claim_token"], "title": "x", "body": "x", "reply": "x"},
        )
        assert again.status_code == 409


# ---------------------------------------------------------------------------
# 8. Ready to publish, and "Published at"
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestPublishing:
    def test_at_its_time_the_essay_is_ready_to_publish_on_the_scheduled_page(
        self, api, owner, owner_client, workspace, linkedin
    ):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, _, _ = _write_essay(api, linkedin, workspace, idea_id)
        essays.schedule(essay, owner)
        Essay.objects.filter(id=essay.id).update(scheduled_at=timezone.now() - dt.timedelta(minutes=5))
        essay.refresh_from_db()
        assert essays.state(essay) == "ready"
        url = reverse("calendar:calendar", kwargs={"workspace_id": workspace.id})
        raw = owner_client.get(url, {"mode": "calendar"}).content.decode()
        html = html_lib.unescape(raw)
        assert f'data-essay-handoff="{essay.id}"' in html and "Ready to publish:" in html
        for part in (
            "Copy the title",
            "Copy the subtitle",
            "Copy the body",
            "Copy the Markdown",
            "Download the cartoon",
        ):
            assert part in html
        assert "<h2>The floor</h2>" in html and "## The floor" in html
        assert 'name="substack_url"' in html and 'name="medium_url"' in html
        # The Copy script carries the page's nonce, and nothing uses an inline handler.
        handoff = raw.split(f'data-essay-handoff="{essay.id}"')[1].split("</script>")[0]
        assert re.search(r'<script nonce="[^"]*">', handoff)
        assert not re.search(r"\son[a-z]+=", handoff)
        # The essay page shows the same view, with the "Published at" form.
        page = _page(owner_client, _essay_url(workspace, essay))
        assert "Copy the body" in page
        assert "data-published-form" in page and "Save the address" in page
        assert "Each one posts only if you scheduled it on its own page." in page
        # The cartoon downloads.
        dl = owner_client.get(
            reverse("review:essay_cartoon", kwargs={"workspace_id": workspace.id, "essay_id": essay.id})
        )
        assert dl.status_code == 200 and dl.content == PNG
        assert dl["Content-Disposition"] == 'attachment; filename="essay-cartoon.png"'

    def test_published_at_fills_the_address_and_schedules_only_the_scheduled_piece(
        self, api, owner, owner_client, workspace, linkedin
    ):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, post, _ = _write_essay(api, linkedin, workspace, idea_id)
        essay = essays.schedule(essay, owner)
        when = essay.scheduled_at
        # He schedules the tweet at its default, and not the post.
        tweets.schedule(essay.intro_tweet, owner)
        url = "https://eliot.substack.com/p/amazon-wins"
        r = owner_client.post(
            _essay_url(workspace, essay, "published"), {"substack_url": url, "medium_url": ""}, follow=True
        )
        done = html_lib.unescape(r.content.decode())
        essay.refresh_from_db()
        assert (essay.status, essay.substack_url) == ("published", url)
        tweet = Tweet.objects.get(id=essay.intro_tweet_id)
        # The tweet: 30 minutes after the essay's time, with the address in place of the placeholder.
        assert (tweet.status, tweet.scheduled_at) == ("scheduled", when + dt.timedelta(minutes=30))
        assert url in tweet.text and PH not in tweet.text
        # The post: the address goes in, and it stays in review with no time.
        post.refresh_from_db()
        pp = post.platform_posts.get()
        assert (pp.status, pp.scheduled_at) == ("pending_review", None)
        assert url in pp.effective_caption and PH not in pp.effective_caption
        assert "The LinkedIn post that introduces it is in review with the address." in done
        chat_line = WorkspaceChatMessage.objects.get(body__contains=f"is published at {url}").body
        assert "It posts nothing until you schedule it." in chat_line
        # The essay page: the tweet's own time, and the post not scheduled.
        page = _page(owner_client, _essay_url(workspace, essay))
        tweet_row = page.split('data-intro="tweet"')[1].split("</li>")[0]
        post_row = page.split('data-intro="post"')[1].split("</li>")[0]
        assert "data-intro-state>Scheduled for " in tweet_row and "Not scheduled" in post_row
        # The post page offers the normal Schedule, which schedules it with the address.
        item = _page(owner_client, reverse("review:item", kwargs={"workspace_id": workspace.id, "post_id": post.id}))
        assert "data-held" not in item and "data-schedule-panel" in item
        services.schedule_post(post, owner)
        pp.refresh_from_db()
        assert pp.status == "scheduled" and pp.scheduled_at is not None

    def test_published_with_neither_scheduled_posts_nothing(self, api, owner, owner_client, workspace, linkedin):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, post, _ = _write_essay(api, linkedin, workspace, idea_id)
        essays.schedule(essay, owner)
        _, outcomes = essays.published(
            Essay.objects.get(id=essay.id), owner, substack_url="https://eliot.substack.com/p/x"
        )
        tweet = Tweet.objects.get(id=essay.intro_tweet_id)
        assert tweet.status == "review" and "https://eliot.substack.com/p/x" in tweet.text
        assert post.platform_posts.get().status == "pending_review"
        assert len(outcomes) == 2 and all("posts nothing until you schedule it" in line for line in outcomes)

    def test_published_after_its_time_posts_the_tweet_immediately_and_keeps_picked_times(
        self, api, owner, owner_client, workspace, linkedin
    ):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, post, _ = _write_essay(api, linkedin, workspace, idea_id)
        essays.schedule(essay, owner)
        Essay.objects.filter(id=essay.id).update(scheduled_at=timezone.now() - dt.timedelta(hours=2))
        picked = (timezone.now() + dt.timedelta(days=3)).replace(second=0, microsecond=0)
        services.schedule_post(post, owner, at=picked)
        tweets.schedule(Essay.objects.get(id=essay.id).intro_tweet, owner)
        essay = Essay.objects.get(id=essay.id)
        _, outcomes = essays.published(essay, owner, substack_url="https://eliot.substack.com/p/x")
        assert Tweet.objects.get(id=essay.intro_tweet_id).status == "approved"  # posts immediately
        assert post.platform_posts.get().scheduled_at == picked
        assert any("immediately" in line for line in outcomes)

    def test_a_picked_time_that_has_passed_leaves_the_piece_in_review(
        self, api, owner, owner_client, workspace, linkedin
    ):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, _, _ = _write_essay(api, linkedin, workspace, idea_id)
        tweets.schedule(essay.intro_tweet, owner, at=timezone.now() + dt.timedelta(days=1))
        Essay.objects.filter(id=essay.id).update(intro_tweet_at=timezone.now() - dt.timedelta(hours=1))
        _, outcomes = essays.published(
            Essay.objects.get(id=essay.id), owner, substack_url="https://eliot.substack.com/p/x"
        )
        assert Tweet.objects.get(id=essay.intro_tweet_id).status == "review"
        assert any("has passed. Schedule it again on the Tweets page." in line for line in outcomes)

    def test_the_phase_8_route_takes_the_address(self, api, owner, owner_client, workspace, linkedin):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, _, _ = _write_essay(api, linkedin, workspace, idea_id)
        essays.schedule(essay, owner)
        tweets.schedule(Essay.objects.get(id=essay.id).intro_tweet, owner)
        bad = _post_json(api, f"/api/v1/review/essays/{essay.id}/published", {"substack_url": "http://x"})
        assert bad.status_code == 422 and "https://" in bad.content.decode()
        r = _post_json(
            api,
            f"/api/v1/review/essays/{essay.id}/published",
            {"substack_url": "https://eliot.substack.com/p/a", "medium_url": "https://medium.com/@eliot/a"},
        )
        assert r.status_code == 200, r.content
        body = r.json()
        assert body["essay"]["state"] == "published" and body["essay"]["medium_url"] == "https://medium.com/@eliot/a"
        assert Tweet.objects.get(id=essay.intro_tweet_id).status == "scheduled"


# ---------------------------------------------------------------------------
# 9. The hub chat
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestTheChat:
    def test_the_chat_phrasings(self, api, owner_client, workspace, linkedin):
        idea_id = _essay_idea(api, owner_client, workspace)
        essay, _, _ = _write_essay(api, linkedin, workspace, idea_id)
        writing_id = _ideas(api, "2026-12-14", [_weekly(4)])[0]["id"]
        # "write 4 as an essay"
        rid = _chat_request(owner_client, api, workspace, "write 4 as an essay")
        r = _post_json(
            api,
            f"/api/v1/review/chat/ideas/{writing_id}/move",
            {"request_id": rid, "column": "Write these", "formats": ["essay"]},
        )
        assert r.status_code == 200 and [o["format"] for o in r.json()["outputs"]] == ["essay"]
        # "what essays are waiting": the calendar lists the essays and the one being written.
        cal = api.get("/api/v1/review/chat/calendar").json()
        states = {row["title"]: row["state"] for row in cal["essays"]}
        assert states[essay.title] == "review" and states[_weekly(4)["headline"]] == "writing"
        # "schedule the Anthropic essay for next Wednesday"
        rid = _chat_request(owner_client, api, workspace, "schedule the Anthropic essay for next Wednesday")
        r = _post_json(api, f"/api/v1/review/chat/essays/{essay.id}/schedule", {"request_id": rid})
        assert r.status_code == 200 and "is scheduled for Wednesday" in r.json()["outcome"]
        # "unschedule the essay"
        rid = _chat_request(owner_client, api, workspace, "unschedule the essay")
        r = _post_json(api, f"/api/v1/review/chat/essays/{essay.id}/unschedule", {"request_id": rid})
        assert r.status_code == 200 and r.json()["essay"]["status"] == "review"
        # "make the essay's opening shorter" goes to GPT.
        rid = _chat_request(owner_client, api, workspace, "make the essay's opening shorter")
        r = _post_json(
            api,
            f"/api/v1/review/chat/essays/{essay.id}/change",
            {"request_id": rid, "body": "Make the opening shorter"},
        )
        assert r.status_code == 200 and Essay.objects.get(id=essay.id).change_request == "Make the opening shorter"
        assert _claim(api, kinds=["essay"])["essay"]["id"] == str(essay.id)
