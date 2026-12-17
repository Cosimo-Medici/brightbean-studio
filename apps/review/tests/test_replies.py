# ruff: noqa: F811 - the fixtures imported from test_review are used as argument names
"""Replies (EXE-332): the Mac submits funny replies, the owner copies and posts them by hand.

Runs against the real PostgreSQL test database, through the real API with a real key. The X transport is the only
stand-in: its answers have the shape docs.x.com gives for ``GET /2/tweets/search/recent``, because a real call spends
credits and needs the live token.
"""

from __future__ import annotations

import datetime as dt
import inspect
import json

import httpx
import pytest
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import PlatformPost, Post
from apps.review import replies, reply_reads, tweets
from apps.review.models import Reply, Tweet, XReadUsage, XUserId
from providers.x import XProvider

from .test_review import (  # noqa: F401 - pytest fixtures are found by name
    _post_json,
    api,
    bluesky,
    linkedin,
    owner,
    owner_client,
    workspace,
)
from .test_tweets import x_account  # noqa: F401

CONTEXT = {
    "about": "A fund administrator announces a record year for assets under administration.",
    "why_funny": "The same release says headcount fell 8 percent.",
    "facts": [
        {"claim": "Headcount fell 8 percent.", "url": "https://example.com/release"},
        {"claim": "A bad link.", "url": "javascript:alert(1)"},
    ],
}


def _row(
    n=1,
    handle="BigAdmin",
    post_id="1869000000000000001",
    text="Assets up. People down. A very efficient year.",
    **extra,
):
    return {
        "source_id": f"replies:2026-12-17-0915:{n}",
        "batch": "2026-12-17-0915",
        "number": n,
        "post_id": post_id,
        "author_handle": handle,
        "author_name": "Big Admin",
        "post_text": "We are thrilled to announce record assets under administration.",
        "quoted_text": "Quoted: our people are our greatest asset.",
        "post_created_at": (timezone.now() - dt.timedelta(hours=2)).isoformat(),
        "metrics": {"like_count": 120, "reply_count": 9, "impression_count": 45000},
        "text": text,
        "alternatives": ["Second take.", "Third take.", "Fourth take, dropped."],
        "context": CONTEXT,
        **extra,
    }


def _send(api, rows=None, **extra):
    r = _post_json(api, "/api/v1/review/replies", {"replies": rows or [_row(1)], **extra})
    assert r.status_code == 200, r.content
    return r.json()


def _act(client, workspace, reply_id, action, **data):
    url = reverse("review:reply_action", kwargs={"workspace_id": workspace.id, "reply_id": reply_id, "action": action})
    return client.post(url, data, HTTP_HX_REQUEST="true")


def _page(owner_client, workspace) -> str:
    return owner_client.get(reverse("review:replies", kwargs={"workspace_id": workspace.id})).content.decode()


@pytest.mark.django_db
class TestSubmit:
    def test_a_reply_arrives_with_the_exact_post_link(self, api, workspace):
        data = _send(api)
        assert data["created"] == 1
        reply = Reply.objects.get(workspace=workspace)
        assert reply.post_url == "https://x.com/BigAdmin/status/1869000000000000001"
        assert data["replies"][0]["post_url"] == reply.post_url
        assert reply.alternatives == ["Second take.", "Third take."]  # at most two other takes
        assert reply.context["facts"][0]["claim"] == "Headcount fell 8 percent."

    def test_a_repeat_submit_makes_no_copy_and_keeps_the_owners_edit(self, api, owner_client, workspace):
        reply_id = _send(api)["replies"][0]["id"]
        assert _send(api, [_row(1, text="A new wording.")])["created"] == 0
        assert Reply.objects.get(id=reply_id).text == "A new wording."
        assert _act(owner_client, workspace, reply_id, "save", text="My own wording.").status_code == 200
        _send(api, [_row(1, text="Overwrite attempt.")])
        assert Reply.objects.get(id=reply_id).text == "My own wording."

    def test_one_reply_per_post_and_one_per_account_per_day(self, api, workspace):
        _send(api)
        same_post = _send(api, [_row(2, handle="Other", post_id="1869000000000000001")])
        assert same_post["created"] == 0
        assert same_post["refused"][0]["reason"] == "This post already has a reply."
        same_account = _send(api, [_row(3, handle="bigadmin", post_id="1869000000000000009")])
        assert same_account["created"] == 0
        assert same_account["refused"][0]["reason"] == "This account already has a reply today."
        assert Reply.objects.count() == 1

    def test_bad_rows_are_refused(self, api):
        for bad in (_row(1, handle="not a handle"), _row(1, post_id="abc"), _row(1, text=""), _row(1, text="x" * 281)):
            r = _post_json(api, "/api/v1/review/replies", {"replies": [bad]})
            assert r.status_code == 422, r.content


@pytest.mark.django_db
class TestPage:
    def test_the_card_shows_the_post_the_context_and_the_buttons(self, api, owner_client, workspace):
        reply_id = _send(api)["replies"][0]["id"]
        html = _page(owner_client, workspace)
        assert "Replies</a>" in html
        assert "We are thrilled to announce record assets" in html
        assert "Quoted: our people are our greatest asset." in html
        assert "120 likes" in html and "9 replies" in html and "45000 views" in html
        assert "data-age" in html and " ago</span>" in html and "hour" in html
        assert "What the post is about." in html and "Why the reply is funny." in html
        assert 'href="https://example.com/release"' in html
        assert "javascript:alert" not in html
        assert 'href="https://x.com/BigAdmin/status/1869000000000000001"' in html
        for label in ("Copy", "Open post on X", "Posted", "Skip", "Rewrite", "Use this take"):
            assert label in html
        assert 'data-autosave="reply-' in html and "Save</button>" not in html
        assert f'id="reply-{reply_id}"' in html

    def test_post_text_is_escaped(self, api, owner_client, workspace):
        _send(api, [_row(1, post_text="<script>alert(1)</script> <b>bold</b>")])
        html = _page(owner_client, workspace)
        assert "<script>alert(1)</script>" not in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html

    def test_the_inline_script_has_the_page_nonce(self, api, owner_client, workspace):
        _send(api)
        html = _page(owner_client, workspace)
        assert "<script nonce=" in html
        assert "<script>" not in html

    def test_a_reply_leaves_the_open_list_after_24_hours_and_nothing_is_deleted(self, api, owner_client, workspace):
        reply_id = _send(api)["replies"][0]["id"]
        Reply.objects.filter(id=reply_id).update(created_at=timezone.now() - dt.timedelta(hours=25))
        html = _page(owner_client, workspace)
        assert 'id="replies-empty"' in html
        assert "Earlier, not acted on (1)" in html
        assert Reply.objects.filter(id=reply_id).exists()
        assert replies.open_replies(workspace) == []

    def test_save_edits_the_reply_and_never_marks_it_posted(self, api, owner_client, workspace):
        reply_id = _send(api)["replies"][0]["id"]
        r = owner_client.post(
            reverse(
                "review:reply_action", kwargs={"workspace_id": workspace.id, "reply_id": reply_id, "action": "save"}
            ),
            {"text": "Edited."},
            HTTP_X_AUTOSAVE="1",
        )
        assert r.status_code == 200 and r["X-Autosave"] == "saved"
        reply = Reply.objects.get(id=reply_id)
        assert (reply.text, reply.status, reply.posted_at) == ("Edited.", "review", None)
        assert "data-edited>Edited by you" in r.content.decode()

    def test_a_get_of_the_page_and_the_open_link_change_nothing(self, api, owner_client, workspace):
        reply_id = _send(api)["replies"][0]["id"]
        _page(owner_client, workspace)
        _page(owner_client, workspace)
        assert Reply.objects.get(id=reply_id).status == "review"

    def test_swap_puts_another_take_in_the_box(self, api, owner_client, workspace):
        reply_id = _send(api)["replies"][0]["id"]
        assert _act(owner_client, workspace, reply_id, "swap", index="0").status_code == 200
        reply = Reply.objects.get(id=reply_id)
        assert reply.text == "Second take."
        assert reply.alternatives == ["Assets up. People down. A very efficient year.", "Third take."]
        assert _act(owner_client, workspace, reply_id, "swap", index="5").status_code == 404

    def test_posted_records_the_text_as_it_read_and_skip_and_bring_back_work(self, api, owner_client, owner, workspace):
        first = _send(api)["replies"][0]["id"]
        second = _send(api, [_row(2, handle="Other", post_id="1869000000000000002")])["replies"][0]["id"]
        assert _act(owner_client, workspace, first, "posted", text="What I pasted.").status_code == 200
        reply = Reply.objects.get(id=first)
        assert (reply.status, reply.text, reply.decided_by) == ("posted", "What I pasted.", owner)
        assert _act(owner_client, workspace, first, "skip").status_code == 409
        assert _act(owner_client, workspace, second, "skip").status_code == 200
        assert Reply.objects.get(id=second).status == "skipped"
        assert _act(owner_client, workspace, second, "restore").status_code == 200
        assert Reply.objects.get(id=second).status == "review"
        html = _page(owner_client, workspace)
        assert "Posted (1)" in html

    def test_a_requested_change_goes_to_the_mac_and_comes_back(self, api, owner_client, workspace):
        reply_id = _send(api)["replies"][0]["id"]
        assert _act(owner_client, workspace, reply_id, "change", body="Drier.", text="My edit.").status_code == 200
        job = _post_json(api, "/api/v1/review/replies/claim", {}).json()["job"]
        assert job["reply"]["text"] == "My edit." and job["reply"]["change_request"] == "Drier."
        assert _post_json(api, "/api/v1/review/replies/claim", {}).json()["job"] is None
        r = _post_json(
            api,
            f"/api/v1/review/replies/{reply_id}/rewritten",
            {
                "claim_token": job["claim_token"],
                "text": "Much drier.",
                "alternatives": ["A.", "B."],
                "context": CONTEXT,
            },
        )
        assert r.status_code == 200, r.content
        reply = Reply.objects.get(id=reply_id)
        assert (reply.text, reply.change_request, reply.alternatives) == ("Much drier.", "", ["A.", "B."])

    def test_a_failed_rewrite_leaves_a_note(self, api, owner_client, workspace):
        reply_id = _send(api)["replies"][0]["id"]
        _act(owner_client, workspace, reply_id, "change", body="Use a number.")
        job = _post_json(api, "/api/v1/review/replies/claim", {}).json()["job"]
        r = _post_json(
            api,
            f"/api/v1/review/replies/{reply_id}/rewrite-failed",
            {"claim_token": job["claim_token"], "reason": "No source."},
        )
        assert r.status_code == 200
        assert "The change wasn't made: No source." in Reply.objects.get(id=reply_id).change_note


@pytest.mark.django_db
class TestNoPostingPath:
    """A reply never reaches the publish engine, the Mac's tweet posting job, or X's write endpoints."""

    def test_a_reply_creates_no_hub_post_and_no_tweet(self, api, owner_client, workspace, x_account):
        reply_id = _send(api)["replies"][0]["id"]
        _act(owner_client, workspace, reply_id, "posted")
        assert Post.objects.count() == 0 and PlatformPost.objects.count() == 0 and Tweet.objects.count() == 0

    def test_the_tweet_claim_never_returns_a_reply(self, api, owner_client, workspace):
        reply_id = _send(api)["replies"][0]["id"]
        _act(owner_client, workspace, reply_id, "change", body="Shorter.")
        assert tweets.claim_next(workspace) is None
        job = _post_json(api, "/api/v1/review/jobs/claim", {"kinds": ["tweet"]}).json()["job"]
        assert job is None
        # Only a Mac that names the kind gets the rewrite, and the job has no posting kind.
        job = _post_json(api, "/api/v1/review/jobs/claim", {"kinds": ["reply"]}).json()["job"]
        assert job["kind"] == "reply" and "tweet" not in job
        assert _post_json(api, "/api/v1/review/jobs/claim", {}).json()["job"] is None

    def test_the_publish_engine_has_nothing_to_publish_for_a_reply(self, api, workspace, x_account):
        from apps.publisher.engine import PublishEngine

        _send(api)
        assert list(PublishEngine()._get_due_platform_posts()) == []

    def test_the_reply_code_has_no_write_call_to_x(self):
        sources = "".join(inspect.getsource(m) for m in (replies, reply_reads))
        for forbidden in (
            "publish_post",
            "delete_post",
            '/tweets"',
            "/likes",
            "/following",
            '"POST"',
            "PublishContent",
            "platform_post",
        ):
            assert forbidden not in sources, forbidden
        reads = "".join(
            inspect.getsource(getattr(XProvider, n))
            for n in ("_read_with_fields", "search_recent_posts", "lookup_posts", "lookup_users")
        )
        assert reads.count('"GET"') == 2 and '"POST"' not in reads and '"DELETE"' not in reads

    def test_reply_has_no_relation_to_the_publish_models(self):
        related = {f.related_model.__name__ for f in Reply._meta.get_fields() if f.is_relation and f.related_model}
        assert related <= {"Workspace", "User"}


# ---------------------------------------------------------------------------
# Reading posts from X
# ---------------------------------------------------------------------------


def _post(post_id, text="Original post.", reply_settings="everyone", refs=None, note=None, **extra):
    body = {
        "id": post_id,
        "text": text,
        "author_id": "42",
        "created_at": "2026-12-17T13:00:00.000Z",
        "public_metrics": {
            "like_count": 10,
            "reply_count": 2,
            "retweet_count": 1,
            "quote_count": 0,
            "impression_count": 900,
        },
        "reply_settings": reply_settings,
        **extra,
    }
    if refs:
        body["referenced_tweets"] = refs
    if note:
        body["note_tweet"] = {"text": note}
    return body


# Account ids for the handles the tests read. Each handle gets the id 5000 plus its place in the list.
TIERS = {
    "tier1": ["iinews", "Hedgeweek", "PEWireNews", "Preqin", "caiaassociation", "AIMA_org", "HFRinc", "opalesque"],
    "tier2": ["business", "markets", "CNBC", "FT", "WSJmarkets", "Reuters", "DealBook", "matt_levine", "byrnehobart"],
    "tier3": ["juniper_square", "Addepar", "anduintransact"],
}
HANDLES = [h for hs in TIERS.values() for h in hs]
GROUPS = [{"name": name, "handles": hs} for name, hs in TIERS.items()]


def _uid(handle):
    return str(5000 + HANDLES.index(handle))


@pytest.fixture
def x_transport(monkeypatch):
    """Answers X with the shapes docs.x.com gives for users/by, search/recent, and tweets. Records every request.

    ``answers["search"]`` maps a query to a body (or a status code), ``answers["posts"]`` maps an id to a post, and
    ``answers["users"]`` maps a handle to its id (a handle left out is answered as not found).
    """
    seen: list[httpx.Request] = []
    answers: dict = {"search": {}, "posts": {}, "users": {h: _uid(h) for h in HANDLES}}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path, params = request.url.path, request.url.params
        if path == "/2/users/by":
            names = params["usernames"].split(",")
            found = [{"id": answers["users"][n], "username": n, "name": n} for n in names if n in answers["users"]]
            return httpx.Response(200, json={"data": found} if found else {"errors": [{"title": "Not Found"}]})
        if path == "/2/tweets/search/recent":
            answer = answers["search"].get(params["query"])
            if isinstance(answer, int):
                return httpx.Response(answer, json={"title": "Problem"})
            return httpx.Response(200, json=answer if answer is not None else {"meta": {"result_count": 0}})
        if path == "/2/tweets":
            ids = params["ids"].split(",")
            return httpx.Response(200, json={"data": [answers["posts"][i] for i in ids if i in answers["posts"]]})
        return httpx.Response(404, json={"title": "Not Found"})

    real = httpx.Client
    monkeypatch.setattr("providers.base.httpx.Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return seen, answers


def _read(api, groups=None, **extra):
    return _post_json(api, "/api/v1/review/replies/read-posts", {"groups": groups or GROUPS, **extra})


def _queries(groups=None):
    return [q for _, q in [pq for g in (groups or GROUPS) for pq in reply_reads.pack_queries(g["handles"])]]


def _search_requests(seen):
    return [r for r in seen if r.url.path == "/2/tweets/search/recent"]


@pytest.mark.django_db
class TestReadPosts:
    def test_one_group_is_one_search_of_every_handle_and_a_post_is_mapped_by_author_id(
        self, api, workspace, x_account, x_transport
    ):
        seen, answers = x_transport
        query = "(from:business OR from:markets) -is:reply -is:retweet"
        answers["search"][query] = {
            "data": [
                _post("1001", text="Cut off...", note="The whole long post.", author_id=_uid("markets")),
                _post("1002", reply_settings="following", author_id=_uid("business")),
                _post("1003", text="A quote.", refs=[{"type": "quoted", "id": "900"}], author_id=_uid("business")),
                _post("1004", text="A reply.", refs=[{"type": "replied_to", "id": "800"}], author_id=_uid("markets")),
            ],
            "meta": {"newest_id": "1004", "result_count": 4},
        }
        answers["posts"]["900"] = _post("900", text="The quoted post.")
        r = _read(api, [{"name": "t", "handles": ["business", "markets"]}], budget=40)
        assert r.status_code == 200, r.content
        data = r.json()
        by_id = {p["post_id"]: p for p in data["posts"]}
        assert sorted(by_id) == ["1001", "1003"]  # the reply and the follower-only post are dropped
        assert by_id["1001"]["text"] == "The whole long post." and by_id["1001"]["handle"] == "markets"
        assert by_id["1001"]["url"] == "https://x.com/markets/status/1001"
        assert by_id["1003"]["handle"] == "business" and by_id["1003"]["quoted_text"] == "The quoted post."
        assert by_id["1001"]["metrics"]["impression_count"] == 900
        search = _search_requests(seen)
        assert len(search) == 1 and search[0].url.params["query"] == query
        params = search[0].url.params
        assert params["sort_order"] == "relevancy" and "start_time" in params and "since_id" not in params
        assert "expansions" not in params  # no quoted-post reads and no user reads come with a search
        assert data["queries"][0]["handles"] == ["business", "markets"]
        # 2 user reads x 2, 4 posts, 1 quoted post.
        assert data["user_lookup_reads"] == 4 and data["reads_spent"] == 5 and data["reads_today"] == 9
        assert data["max_daily_cost_usd"] == 0.6

    def test_every_handle_in_every_group_is_in_a_query_within_the_length_limit(self):
        queries = _queries()
        for handle in HANDLES:
            assert sum(f"from:{handle} " in q + " " or f"from:{handle})" in q for q in queries) == 1, handle
        assert all(len(q) <= reply_reads.QUERY_LIMIT <= 512 for q in queries)
        assert all(q.endswith(") -is:reply -is:retweet") for q in queries)
        # A tier doesn't share a query with another tier, so one tier can't fill another's results.
        assert len(queries) == 3

    def test_a_long_group_takes_more_queries_and_none_passes_the_limit(self):
        handles = [f"a_long_handle_{n:02d}" for n in range(49)]  # 17 characters each
        packs = reply_reads.pack_queries(handles)
        assert sorted(h for pack, _ in packs for h in pack) == sorted(handles)
        assert len(packs) > 1 and all(len(q) <= reply_reads.QUERY_LIMIT for _, q in packs)

    def test_a_slot_of_the_whole_list_searches_every_account_and_stays_in_its_budget(
        self, api, workspace, x_account, x_transport
    ):
        seen, answers = x_transport
        data = _read(api, budget=40).json()
        searched = " ".join(r.url.params["query"] for r in _search_requests(seen))
        assert all(f"from:{h}" in searched for h in HANDLES) and data["not_read"] == []
        assert [r.url.params["max_results"] for r in _search_requests(seen)] == ["10", "10", "10"]
        assert data["reads_spent"] <= 40 + data["user_lookup_reads"]  # the one-time lookup is outside the 40
        assert data["user_lookup_reads"] == 2 * len(HANDLES)

    def test_the_user_lookup_runs_once_and_is_counted(self, api, workspace, x_account, x_transport):
        seen, _ = x_transport
        first = _read(api, budget=40).json()
        assert first["user_lookup_reads"] == 2 * len(HANDLES)
        assert [r.url.path for r in seen].count("/2/users/by") == 1
        assert reply_reads.used_today(workspace) == 2 * len(HANDLES)  # no post was returned
        before = len(seen)
        again = _read(api, budget=40).json()
        assert again["user_lookup_reads"] == 0
        assert all(r.url.path != "/2/users/by" for r in seen[before:])
        assert XUserId.objects.filter(workspace=workspace).count() == len(HANDLES)

    def test_a_handle_x_does_not_know_is_not_searched(self, api, workspace, x_account, x_transport):
        seen, answers = x_transport
        del answers["users"]["Preqin"]
        data = _read(api, budget=40).json()
        assert data["not_read"] == ["Preqin"]
        assert "from:Preqin" not in " ".join(r.url.params["query"] for r in _search_requests(seen))

    def test_a_post_read_in_an_earlier_slot_is_dropped_and_the_window_starts_where_it_is_told(
        self, api, workspace, x_account, x_transport
    ):
        seen, answers = x_transport
        answers["search"][_queries()[1]] = {
            "data": [_post("2001", author_id=_uid("CNBC")), _post("2002", author_id=_uid("FT"))]
        }
        data = _read(
            api,
            budget=40,
            seen_ids=["2001"],
            start_time=(timezone.now() - dt.timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        ).json()
        assert [p["post_id"] for p in data["posts"]] == ["2002"]
        assert _search_requests(seen)[0].url.params["start_time"] == data["start_time"]

    def test_the_daily_ceiling_holds(self, api, workspace, x_account, x_transport):
        seen, _ = x_transport
        XReadUsage.objects.create(workspace=workspace, day=replies.new_york_day(timezone.now()), units=115)
        data = _read(api, budget=40).json()
        # 5 reads are left. The lookup needs 2 x 20 and a search needs 10, so no call is made.
        assert seen == [] and set(data["not_read"]) == set(HANDLES)
        assert XReadUsage.objects.get(workspace=workspace).units == 115

    def test_no_sequence_of_slots_spends_more_than_the_ceiling(
        self, api, workspace, x_account, x_transport, monkeypatch
    ):
        def full(self, token, query, **kw):
            return {"data": [_post(str(n), author_id=_uid("CNBC")) for n in range(kw["max_results"])]}

        monkeypatch.setattr(XProvider, "search_recent_posts", full)
        spent = []
        for _ in range(5):
            data = _read(api, budget=40).json()
            spent.append(data["reads_today"])
            assert data["reads_today"] <= reply_reads.DAILY_READ_CEILING
        assert spent[-1] <= 120 and XReadUsage.objects.get(workspace=workspace).units <= 120

    def test_a_request_budget_limits_one_request(self, api, workspace, x_account, x_transport, monkeypatch):
        calls = []

        def fake_search(self, token, query, **kw):
            calls.append(kw["max_results"])
            return {"data": [_post(str(len(calls) * 100 + n), author_id=_uid("CNBC")) for n in range(10)]}

        monkeypatch.setattr(XProvider, "search_recent_posts", fake_search)
        data = _read(api, budget=25).json()
        # 25 - 10 held for quoted posts = 15: one query of 10 fits and the other two don't.
        assert calls == [10] and len(data["not_read"]) == len(TIERS["tier2"]) + len(TIERS["tier3"])

    def test_the_worst_case_is_reserved_before_the_call(self, api, workspace, x_account, x_transport, monkeypatch):
        during = []

        def fake_search(self, token, query, **kw):
            during.append(reply_reads.used_today(workspace))
            return {"data": [_post("1", author_id=_uid("CNBC"))]}

        monkeypatch.setattr(XProvider, "search_recent_posts", fake_search)
        _read(api, [{"name": "t", "handles": ["CNBC"]}], budget=40)
        assert during == [2 + 30]  # the user read of one handle, and the one query's whole share of the 40
        assert reply_reads.used_today(workspace) == 2 + 1

    def test_an_answer_that_never_arrived_keeps_its_reservation_and_an_x_error_releases_it(
        self, api, workspace, x_account, x_transport, monkeypatch
    ):
        from providers.exceptions import APIError

        group = [{"name": "t", "handles": ["CNBC"]}]

        def timeout(self, token, query, **kw):
            raise httpx.ConnectTimeout("timed out")

        monkeypatch.setattr(XProvider, "search_recent_posts", timeout)
        data = _read(api, group, budget=40).json()
        assert data["failed"][0]["handles"] == ["CNBC"]
        assert reply_reads.used_today(workspace) == 2 + 30

        def refused(self, token, query, **kw):
            raise APIError("Too many", status_code=429)

        monkeypatch.setattr(XProvider, "search_recent_posts", refused)
        _read(api, group, budget=40)
        assert reply_reads.used_today(workspace) == 2 + 30  # the refused call added nothing

    def test_no_connected_x_account_is_a_plain_refusal(self, api, workspace):
        r = _read(api)
        assert r.status_code == 409
        assert "No X account is connected" in r.json()["detail"]

    def test_bad_handles_are_refused_before_any_read(self, api, workspace, x_account, x_transport):
        seen, _ = x_transport
        assert _read(api, [{"name": "t", "handles": ["a b; from:other"]}]).status_code == 422
        assert seen == []

    def test_the_docs_field_names_are_tried_when_the_usual_ones_are_refused(self, x_account, monkeypatch):
        real = httpx.Client
        calls = []

        def handler(request):
            calls.append(request.url.params.get("tweet.fields"))
            if "note_tweet" in calls[-1]:
                return httpx.Response(400, json={"title": "Invalid Request"})
            return httpx.Response(200, json={"data": [_post("1", note=None)]})

        monkeypatch.setattr(
            "providers.base.httpx.Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
        )
        provider = XProvider({})
        provider.search_recent_posts("tok", "(from:a) -is:reply -is:retweet")
        assert "note_tweet" in calls[0] and "note_post" in calls[1]
        provider.search_recent_posts("tok", "(from:a) -is:reply -is:retweet")
        assert "note_post" in calls[2] and len(calls) == 3  # the working set is kept

    def test_a_long_post_text_is_read_from_either_note_field(self):
        assert reply_reads._text({"text": "short...", "note_post": {"text": "the whole post"}}) == "the whole post"
        assert reply_reads._text({"text": "short...", "note_tweet": {"text": "the whole post"}}) == "the whole post"

    def test_the_token_comes_from_the_existing_refresh_helper(
        self, api, workspace, x_account, x_transport, monkeypatch
    ):
        """An expiring token refreshes through SocialAccount.refresh_oauth_token, which stores the rotated refresh token."""
        from providers.types import OAuthTokens

        x_account.oauth_access_token = "old-access"
        x_account.oauth_refresh_token = "old-refresh"
        x_account.token_expires_at = timezone.now() + dt.timedelta(minutes=5)
        x_account.save()
        monkeypatch.setattr(
            XProvider,
            "refresh_token",
            lambda self, rt: OAuthTokens(access_token="new-access", refresh_token="new-refresh", expires_in=7200),
        )
        seen, _ = x_transport
        assert _read(api, [{"name": "t", "handles": ["CNBC"]}], budget=40).status_code == 200
        assert seen[0].headers["Authorization"] == "Bearer new-access"
        x_account.refresh_from_db()
        assert x_account.oauth_refresh_token == "new-refresh"

    def test_the_provider_reads_with_get_only_and_refuses_a_query_over_the_limit(self, x_account, x_transport):
        seen, _ = x_transport
        provider = XProvider({})
        provider.search_recent_posts("tok", "(from:a) -is:reply -is:retweet", start_time="2026-12-17T00:00:00Z")
        provider.lookup_posts("tok", ["1"])
        provider.lookup_users("tok", ["a"])
        assert {r.method for r in seen} == {"GET"}
        with pytest.raises(ValueError):
            provider.search_recent_posts("tok", "q", since_id="1", start_time="2026-12-17T00:00:00Z")
        with pytest.raises(ValueError):
            provider.search_recent_posts("tok", "x" * 513)
        with pytest.raises(ValueError):
            provider.lookup_users("tok", ["a"] * 101)

    def test_a_key_without_submit_content_cannot_read(self, workspace, owner, linkedin, x_account):
        from .test_review import _issue, _SecureClient

        issued = _issue(workspace, owner, [linkedin], ["claim_revisions"])
        client = _SecureClient(HTTP_AUTHORIZATION=f"Bearer {issued.plaintext_token}")
        assert _read(client).status_code == 403


@pytest.mark.django_db(transaction=True)
def test_concurrent_reservations_never_pass_the_ceiling(workspace):
    from concurrent.futures import ThreadPoolExecutor

    from django.db import connection

    def go(_):
        try:
            return reply_reads.reserve(workspace, 20)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(go, range(12)))
    assert sum(results) == 6  # 6 * 20 = 120, the ceiling
    assert XReadUsage.objects.get(workspace=workspace).units == 120


def test_the_maximum_daily_cost_is_the_ceiling_at_the_post_read_price():
    assert reply_reads.DAILY_READ_CEILING == 120
    assert reply_reads.max_daily_cost_usd() == pytest.approx(0.60)
    assert json.dumps(reply_reads.max_daily_cost_usd())
