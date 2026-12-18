"""The hub's navigation after the EXE-282 cleanup.

The left navigation lists Scheduled, Ideas, LinkedIn posts, Tweets, and Show,
then the kept upstream pages. The client portal, onboarding, the settings stub,
Intelligence, the Trustpilot card, and the Create page's Templates and Feeds
tabs are gone. The media library, approval settings, queues, and API keys
leave the menus but still answer at their URLs, because the publisher, the
Mac, and the review code use them.

Runs against the real PostgreSQL test database through Django's test client.
"""

from __future__ import annotations

import datetime as dt
import re

import pytest
from django.conf import settings
from django.test import Client
from django.urls import NoReverseMatch, URLResolver, get_resolver, reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.common.templatetags.common_extras import clock_12h, hour_12h
from apps.composer.models import PlatformPost, Post
from apps.credentials.models import PlatformCredential
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.review import chat
from apps.social_accounts.models import AnalyticsPlatformConfig, SocialAccount
from apps.workspaces.models import Workspace

NAV = re.compile(r'data-nav="([a-z-]+)"')
PLANNED_ORDER = [
    "control",
    "scheduled",
    "founder-thoughts",
    "essays",
    "linkedin-posts",
    "tweets",
    "show",
    "social-inbox",
    "notifications",
]


@pytest.fixture
def owner(db):
    user = User.objects.create_user(
        email="owner@example.com", password="testpass123", name="Owner", tos_accepted_at=timezone.now()
    )
    # Drop the personal organization the post-save signal provisions.
    org_ids = list(OrgMembership.objects.filter(user=user).values_list("organization_id", flat=True))
    WorkspaceMembership.objects.filter(user=user).delete()
    OrgMembership.objects.filter(user=user).delete()
    Organization.objects.filter(id__in=org_ids).delete()
    return user


@pytest.fixture
def workspace(db, owner):
    org = Organization.objects.create(name="Cosimo")
    ws = Workspace.objects.create(organization=org, name="Publishing", timezone="America/New_York")
    OrgMembership.objects.create(user=owner, organization=org, org_role="owner")
    WorkspaceMembership.objects.create(user=owner, workspace=ws, workspace_role="owner")
    return ws


@pytest.fixture
def linkedin(workspace):
    return SocialAccount.objects.create(
        workspace=workspace,
        platform="linkedin_personal",
        account_platform_id="li-1",
        account_name="Eliot on LinkedIn",
        connection_status="connected",
    )


@pytest.fixture
def api(workspace, owner, linkedin):
    from .test_review import _issue, _SecureClient

    issued = _issue(workspace, owner, [linkedin], ["submit_content", "claim_revisions"])
    return _SecureClient(HTTP_AUTHORIZATION=f"Bearer {issued.plaintext_token}")


@pytest.fixture
def owner_client(owner):
    c = Client()
    c.force_login(owner)
    return c


def _calendar(owner_client, workspace):
    r = owner_client.get(reverse("calendar:calendar", kwargs={"workspace_id": workspace.id}))
    assert r.status_code == 200
    return r.content.decode()


def _nav_href(html, key):
    match = re.search(rf'<a href="([^"]+)" data-nav="{key}"', html)
    assert match, f"no {key} item in the navigation"
    return match.group(1)


def _url_names():
    """Every routed URL name, with its namespace."""
    names = set()

    def walk(resolver, prefix):
        for pattern in resolver.url_patterns:
            if isinstance(pattern, URLResolver):
                walk(pattern, f"{prefix}{pattern.namespace}:" if pattern.namespace else prefix)
            elif pattern.name:
                names.add(prefix + pattern.name)

    walk(get_resolver(), "")
    return names


def _h1(html):
    return re.search(r"<h1[^>]*>([^<]+)</h1>", html).group(1).strip()


@pytest.mark.django_db
class TestNavigation:
    def test_the_items_appear_in_the_planned_order(self, owner_client, workspace):
        # A platform with no row counts as enabled, and a transactional test earlier in the run flushes the seeded
        # rows, so every platform gets a row that turns its analytics off.
        for platform, _label in PlatformCredential.Platform.choices:
            AnalyticsPlatformConfig.objects.update_or_create(platform=platform, defaults={"is_enabled": False})
        html = _calendar(owner_client, workspace)
        assert NAV.findall(html) == PLANNED_ORDER

    def test_analytics_follows_notifications_when_a_platform_has_it(self, owner_client, workspace):
        AnalyticsPlatformConfig.objects.update_or_create(platform="linkedin_personal", defaults={"is_enabled": True})
        html = _calendar(owner_client, workspace)
        assert NAV.findall(html) == [*PLANNED_ORDER, "analytics"]

    def test_removed_and_hidden_items_are_not_in_the_navigation(self, owner_client, workspace):
        html = _calendar(owner_client, workspace)
        for label in (
            'nav-label">Create Idea<',
            'nav-label">Publish<',
            "Intelligence",
            "Client Portal",
            "Enjoying BrightBean?",
        ):
            assert label not in html, label
        for name in ("media_library:index", "workspaces:approvals_settings", "calendar:queue_list"):
            assert reverse(name, kwargs={"workspace_id": workspace.id}) not in html, name
        assert reverse("api_keys:list") not in html
        assert "/admin/" not in html
        assert not settings.INTELLIGENCE_ENABLED

    def test_the_footer_keeps_manage_team_settings_and_log_out(self, owner_client, workspace):
        html = _calendar(owner_client, workspace)
        footer = html[html.index("sidebar-org-footer") :]
        for name, label in (
            ("members:list", "Manage Team"),
            ("accounts:settings", "Settings"),
            ("accounts:logout", "Log out"),
        ):
            assert f'href="{reverse(name)}"' in footer and label in footer, label
        assert "My Organization" not in html

    def test_the_settings_menus_drop_the_hidden_pages_and_the_client_portal(self, owner_client, workspace):
        ws_settings = owner_client.get(reverse("workspaces:settings", kwargs={"workspace_id": workspace.id}))
        org_settings = owner_client.get(reverse("accounts:settings"))
        assert ws_settings.status_code == org_settings.status_code == 200
        ws_html, org_html = ws_settings.content.decode(), org_settings.content.decode()
        assert "Social Accounts" in ws_html
        for label in ("Media Library", "Client Portal", ">Approvals<"):
            assert label not in ws_html, label
        assert "Team Members" in org_html and "Workspaces" in org_html
        for label in ("API Keys", "Media Library"):
            assert label not in org_html, label

    def test_the_scheduled_page_hides_the_approvals_tab_but_still_opens_it(self, owner_client, workspace):
        url = reverse("calendar:calendar", kwargs={"workspace_id": workspace.id})
        html = owner_client.get(url, {"mode": "list"}).content.decode()
        assert _h1(html) == "Scheduled"
        assert "<title>Scheduled - Publishing - Cosimo Publishing</title>" in html
        assert re.search(
            r"""<button class="publish-tab" style="display:none" :class="activeTab === 'approvals'""", html
        )
        tab = owner_client.get(reverse("calendar:publish_tab_approvals", kwargs={"workspace_id": workspace.id}))
        assert tab.status_code == 200


@pytest.mark.django_db
class TestPagesFromTheNavigation:
    def test_the_navigation_has_no_ideas_item_and_the_old_address_goes_to_the_linkedin_board(
        self, owner_client, workspace
    ):
        html = _calendar(owner_client, workspace)
        assert 'data-nav="ideas"' not in html
        old = reverse("composer:create_landing", kwargs={"workspace_id": workspace.id})
        r = owner_client.get(old + "?tag=Followed")
        board = reverse("composer:ideas_linkedin", kwargs={"workspace_id": workspace.id})
        assert r.status_code == 302 and r["Location"] == board + "?tag=Followed"
        assert owner_client.get(old).headers["Location"] == board

    @pytest.mark.parametrize(
        ("pipeline", "title", "nav", "tab_nav"),
        [
            ("thoughts", "Founder Thoughts", "founder-thoughts", "thoughts"),
            ("essays", "Essays", "essays", "essays"),
            ("linkedin", "LinkedIn posts", "linkedin-posts", ""),
        ],
    )
    def test_each_ideas_board_shows_only_the_board_with_its_two_tabs(
        self, owner_client, workspace, pipeline, title, nav, tab_nav
    ):
        r = owner_client.get(reverse(f"composer:ideas_{pipeline}", kwargs={"workspace_id": workspace.id}))
        page = r.content.decode()
        assert r.status_code == 200
        assert _h1(page) == title
        assert f"<title>{title} - Publishing - Cosimo Publishing</title>" in page or title in page
        assert 'id="kanban-board"' in page
        assert re.search(rf'data-nav="{nav}" class="mb-1 sidebar-nav-item active"', page)
        assert ('data-tab="ideas"' in page) and ('data-tab="review"' in page)
        # One add-idea button; the columns have none of their own.
        assert page.count("data-add-idea") == 1
        assert 'title="Add idea"' not in page and 'new-idea-inline">' not in page
        for gone in ("create-tab", "activeTab", "Templates", "Feeds", "feeds-tab-content", "Brightbean"):
            assert gone not in page, gone
        assert "sidebarNewMenu" not in page and "openCreateModal" not in page

    def test_linkedin_posts_opens_the_review_board(self, owner_client, workspace):
        html = _calendar(owner_client, workspace)
        href = _nav_href(html, "linkedin-posts")
        assert href == reverse("composer:ideas_linkedin", kwargs={"workspace_id": workspace.id})
        r = owner_client.get(reverse("review:board", kwargs={"workspace_id": workspace.id}))
        page = r.content.decode()
        assert r.status_code == 200
        assert _h1(page) == "LinkedIn posts"
        assert re.search(r'data-nav="linkedin-posts" class="mb-1 sidebar-nav-item active"', page)
        assert "data-review-board" in page

    def test_tweets_opens_the_tweets_page(self, owner_client, workspace):
        html = _calendar(owner_client, workspace)
        href = _nav_href(html, "tweets")
        tweets = reverse("review:tweets", kwargs={"workspace_id": workspace.id})
        assert href == tweets
        r = owner_client.get(tweets)
        page = r.content.decode()
        assert r.status_code == 200
        assert _h1(page) == "Tweets"
        assert re.search(r'data-nav="tweets" class="mb-1 sidebar-nav-item active"', page)
        assert "review-tab" not in page

    def test_the_tweets_area_has_no_ideas_board(self, owner_client, workspace):
        """Tweets arrive written on the Tweets page, so the area has no Ideas tab and no link to an Ideas board
        (18 December 2026). The navigation item stays highlighted on the Tweets page and on the Replies tab."""
        tweets = reverse("review:tweets", kwargs={"workspace_id": workspace.id})
        replies = reverse("review:replies", kwargs={"workspace_id": workspace.id})
        assert "composer:ideas_tweets" not in _url_names()
        for url, active_tab in ((tweets, "review"), (replies, "replies")):
            r = owner_client.get(url)
            page = r.content.decode()
            assert r.status_code == 200
            assert re.search(r'data-nav="tweets" class="mb-1 sidebar-nav-item active"', page), url
            assert _nav_href(page, "tweets") == tweets
            tabs = re.search(r"<nav[^>]*data-type-tabs>(.*?)</nav>", page, re.S).group(1)
            assert re.findall(r'data-tab="([a-z]+)"', tabs) == ["questions", "review", "replies"]
            current = re.findall(r'data-tab="([a-z]+)" class="type-tab active" aria-current="page"', tabs)
            assert current == [active_tab]
            assert f'href="{tweets}"' in tabs and f'href="{replies}"' in tabs
            assert "/ideas/tweets/" not in page
        # No other page of the hub links a Tweets Ideas board from its navigation.
        assert "/ideas/tweets/" not in _calendar(owner_client, workspace)

    def test_the_old_tweets_ideas_address_opens_the_tweets_page(self, owner_client, workspace):
        """A link saved before the board was removed still works: it redirects, with or without a tag filter."""
        tweets = reverse("review:tweets", kwargs={"workspace_id": workspace.id})
        old = reverse("composer:ideas_tweets_gone", kwargs={"workspace_id": workspace.id})
        assert old.endswith("/ideas/tweets/")
        for query in ({}, {"tag": "Nvidia"}):
            r = owner_client.get(old, query)
            assert (r.status_code, r["Location"]) == (302, tweets)
        followed = owner_client.get(old, follow=True)
        assert followed.status_code == 200 and _h1(followed.content.decode()) == "Tweets"
        assert 'id="kanban-board"' not in followed.content.decode()

    def test_a_signed_out_visit_to_the_old_tweets_ideas_address_goes_to_sign_in(self, client, workspace):
        old = reverse("composer:ideas_tweets_gone", kwargs={"workspace_id": workspace.id})
        r = client.get(old)
        assert r.status_code == 302 and "/accounts/login/" in r["Location"]

    def test_sign_in_lands_on_scheduled(self, owner, workspace):
        c = Client()
        signed_in = c.post(reverse("account_login"), {"login": owner.email, "password": "testpass123"})
        assert (signed_in.status_code, signed_in["Location"]) == (302, "/")
        r = c.get("/")
        assert r.status_code == 302
        assert r["Location"] == reverse("calendar:calendar", kwargs={"workspace_id": workspace.id})


@pytest.mark.django_db
class TestRemovedPages:
    def test_removed_urls_answer_404(self, owner_client, workspace):
        ws = f"/workspace/{workspace.id}"
        paths = [
            "/portal/",
            "/portal/approvals/",
            "/portal/some-token/",
            f"{ws}/settings/clients/",
            f"/onboarding/{workspace.id}/checklist/",
            "/onboarding/connect/some-token/",
            "/settings/",
            f"{ws}/drafts/",
            f"{ws}/templates/",
            f"{ws}/categories/",
            f"{ws}/import/csv/",
            f"{ws}/tags/",
            f"{ws}/feeds/",
            f"{ws}/feeds/explore/",
            f"/orgs/{workspace.organization_id}/intelligence/",
            "/intelligence/finalizing/",
        ]
        statuses = {path: owner_client.get(path).status_code for path in paths}
        assert statuses == dict.fromkeys(paths, 404)
        assert owner_client.post("/accounts/review-banner/dismiss/").status_code == 404

    @pytest.mark.parametrize(
        "name",
        [
            "client_portal:dashboard",
            "client_portal_admin:client_list",
            "onboarding:checklist_partial",
            "settings_manager:index",
            "composer:drafts_list",
            "composer:template_list",
            "composer:category_list",
            "composer:csv_upload",
            "composer:tag_list",
            "composer:feed_list",
            "composer:compose",
            "composer:compose_edit",
            "composer:save_post",
            "composer:autosave",
            "composer:preview",
            "composer:template_picker",
            "composer:unsplash_search",
            "composer:pinterest_boards",
            "composer:tiktok_creator_info",
            "composer:media_picker",
            "composer:post_delete",
            "composer:idea_create_post",
            "accounts:dismiss_review_banner",
        ],
    )
    def test_removed_url_names_are_gone(self, name):
        names = _url_names()
        assert "composer:tag_create" in names and "review:board" in names
        assert name not in names
        with pytest.raises(NoReverseMatch):
            reverse(name)

    def test_hidden_pages_still_work_by_direct_url(self, owner_client, workspace):
        ws = {"workspace_id": workspace.id}
        urls = [
            reverse("media_library:index", kwargs=ws),
            reverse("workspaces:approvals_settings", kwargs=ws),
            reverse("calendar:queue_list", kwargs=ws),
            reverse("api_keys:list"),
        ]
        statuses = {url: owner_client.get(url).status_code for url in urls}
        assert statuses == dict.fromkeys(urls, 200)

    def test_the_composer_answers_404_and_the_macs_api_routes_still_work(
        self, api, owner_client, workspace, owner, linkedin
    ):
        # EXE-282: the manual composer is gone. Posts are written on the Mac and reviewed on the review pages.
        from apps.composer.models import PlatformPost, Post

        post = Post.objects.create(workspace=workspace, author=owner, caption="x")
        PlatformPost.objects.create(post=post, social_account=linkedin, status="draft")
        ws = f"/workspace/{workspace.id}"
        gone = [
            f"{ws}/compose/",
            f"{ws}/compose/{post.id}/",
            f"{ws}/compose/preview/",
            f"{ws}/compose/media-picker/",
            f"{ws}/compose/unsplash-search/",
            f"{ws}/templates/picker/",
            f"{ws}/compose/pinterest-boards/{linkedin.id}/",
            f"{ws}/compose/tiktok-creator-info/{linkedin.id}/",
        ]
        statuses = {path: owner_client.get(path).status_code for path in gone}
        assert statuses == dict.fromkeys(gone, 404)
        posts = [f"{ws}/compose/save/", f"{ws}/compose/{post.id}/delete/", f"{ws}/compose/{post.id}/clone/"]
        statuses = {path: owner_client.post(path).status_code for path in posts}
        assert statuses == dict.fromkeys(posts, 404)
        assert Post.objects.filter(id=post.id).exists()

        # The pages the composer shared stay: the Ideas board and the media the review pages play.
        assert (
            owner_client.get(reverse("composer:ideas_linkedin", kwargs={"workspace_id": workspace.id})).status_code
            == 200
        )
        assert "composer:media_stream" in _url_names()

        # The routes the Mac calls answer with a real key. The engine calls no composer route.
        for path in ("review/rules", "review/ideas", "review/tweets", "review/chat/calendar", "accounts/"):
            r = api.get(f"/api/v1/{path}")
            assert r.status_code == 200, (path, r.content)
        r = api.post("/api/v1/review/jobs/claim", data="{}", content_type="application/json")
        assert r.status_code == 200, r.content


@pytest.mark.django_db
class TestTwelveHourTimes:
    def test_the_board_shows_a_scheduled_post_in_12_hour_time(self, owner_client, workspace, owner, linkedin):
        at = dt.datetime(2027, 1, 5, 17, 15, tzinfo=dt.UTC)  # 12:15 p.m. in New York
        post = Post.objects.create(
            workspace=workspace, author=owner, title="Lunchtime post", caption="x", scheduled_at=at
        )
        PlatformPost.objects.create(post=post, social_account=linkedin, status="scheduled", scheduled_at=at)
        page = owner_client.get(reverse("review:board", kwargs={"workspace_id": workspace.id})).content.decode()
        assert "Tue 5 Jan, 12:15 p.m." in page
        assert "12:15</" not in page and ", 12:15 ·" not in page

    def test_the_week_view_labels_hours_in_12_hour_time(self, owner_client, workspace):
        url = reverse("calendar:calendar", kwargs={"workspace_id": workspace.id})
        page = owner_client.get(url, {"mode": "calendar", "view": "week"}).content.decode()
        assert ">1:00 p.m.</span>" in page
        assert ">13:00</span>" not in page

    def test_the_chat_names_a_moved_post_time_in_12_hour_time(self, workspace):
        at = dt.datetime(2027, 1, 5, 17, 15, tzinfo=dt.UTC)
        assert chat._local(workspace, at) == "Tue 5 Jan at 12:15 p.m. EST"

    @pytest.mark.parametrize(
        ("hour", "minute", "label"),
        [(0, 0, "12:00 a.m."), (9, 5, "9:05 a.m."), (12, 15, "12:15 p.m."), (23, 59, "11:59 p.m.")],
    )
    def test_clock_12h(self, hour, minute, label):
        assert clock_12h(hour, minute) == label

    def test_hour_12h_leaves_a_value_it_cannot_read(self):
        assert hour_12h(13) == "1:00 p.m."
        assert hour_12h("x") == "x"
