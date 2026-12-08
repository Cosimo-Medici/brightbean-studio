"""Tests for clone_post (Clone / Repost) — service + endpoint."""

from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import PlatformPost, Post
from apps.composer.services import clone_post
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


class ClonePostServiceTest(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Clone Org")
        self.workspace = Workspace.objects.create(organization=self.org, name="Clone WS")
        self.author = User.objects.create_user(
            email="author@example.com", password="pw", tos_accepted_at=timezone.now()
        )
        self.account = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="tiktok",
            account_platform_id="tt-clone",
            account_name="TT",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        self.post = Post.objects.create(
            workspace=self.workspace,
            author=self.author,
            title="Launch",
            caption="hello world",
            tags=["a", "b"],
        )
        self.pp = PlatformPost.objects.create(
            post=self.post,
            social_account=self.account,
            status=PlatformPost.Status.PUBLISHED,
            published_at=timezone.now(),
            scheduled_at=timezone.now(),
            platform_specific_caption="tiktok caption",
            platform_extra={"privacy_level": "SELF_ONLY", "disable_duet": True},
        )

    def test_clone_creates_independent_draft_copy(self):
        clone = clone_post(self.post, author=self.author)

        self.assertNotEqual(clone.id, self.post.id)
        self.assertEqual(clone.caption, "hello world")
        self.assertEqual(clone.title, "Copy of Launch")
        self.assertEqual(clone.tags, ["a", "b"])
        self.assertIsNone(clone.scheduled_at)

        child = clone.platform_posts.get()
        self.assertEqual(child.status, PlatformPost.Status.DRAFT)
        self.assertIsNone(child.scheduled_at)
        self.assertIsNone(child.published_at)
        self.assertEqual(child.social_account, self.account)
        self.assertEqual(child.platform_specific_caption, "tiktok caption")
        self.assertEqual(child.platform_extra, {"privacy_level": "SELF_ONLY", "disable_duet": True})

        # Mutating the clone's extras must not bleed into the source (deepcopy).
        child.platform_extra["privacy_level"] = "PUBLIC"
        child.save(update_fields=["platform_extra"])
        self.pp.refresh_from_db()
        self.assertEqual(self.pp.platform_extra["privacy_level"], "SELF_ONLY")
