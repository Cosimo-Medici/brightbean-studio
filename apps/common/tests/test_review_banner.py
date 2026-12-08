"""The sidebar shows no Trustpilot review card (EXE-282).

Upstream asked every user with a connected channel for a Trustpilot review.
The Cosimo hub has one owner, so the card, its context flag and its dismiss
route are gone. ``User.review_banner_dismissed_at`` stays as a column, and the
settings saves below still must not write a stale value over it.
"""

import tempfile
from io import BytesIO

from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.backends.db import SessionStore
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from apps.accounts.models import User
from apps.accounts.views import _handle_password_update, _handle_photo_update
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

# The card's class also appears in base.html's pre-paint CSS, so match its copy.
BANNER = "Enjoying BrightBean?"
TRUSTPILOT_URL = "https://www.trustpilot.com/review/brightbean.xyz"


class NoReviewBannerTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="owner@example.com",
            password="testpass123",
            tos_accepted_at=timezone.now(),
        )
        self.org = Organization.objects.create(name="Org")
        OrgMembership.objects.create(user=self.user, organization=self.org, org_role=OrgMembership.OrgRole.OWNER)
        self.ws = self._make_workspace("WS")
        self.client.force_login(self.user)

    def _make_workspace(self, name):
        ws = Workspace.objects.create(organization=self.org, name=name, timezone="Europe/Berlin")
        WorkspaceMembership.objects.create(
            user=self.user, workspace=ws, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER
        )
        return ws

    def _connect(self, workspace, status=SocialAccount.ConnectionStatus.CONNECTED):
        return SocialAccount.objects.create(
            workspace=workspace,
            platform="linkedin_personal",
            account_platform_id=f"li-{workspace.id}",
            account_name="Channel",
            connection_status=status,
        )

    def _workspace_page(self, workspace=None):
        workspace = workspace or self.ws
        return self.client.get(reverse("social_accounts:list", kwargs={"workspace_id": workspace.id}))

    def test_not_shown_with_a_connected_channel(self):
        self._connect(self.ws)
        other = self._make_workspace("Other")
        self._connect(other)
        for resp in (self._workspace_page(), self.client.get(reverse("accounts:settings"))):
            self.assertEqual(resp.status_code, 200)
            self.assertNotContains(resp, BANNER)
            self.assertNotContains(resp, TRUSTPILOT_URL)

    def test_the_dismiss_route_is_gone(self):
        self.assertEqual(self.client.post("/accounts/review-banner/dismiss/").status_code, 404)


class SettingsSavesKeepDismissalTests(TestCase):
    """A settings save already in flight must not undo a dismissal.

    Each handler gets a User read *before* the dismissal landed, which is what
    an avatar upload or password change holds when the user closes the card
    mid-request. A full ``save()`` would write that instance's stale
    ``review_banner_dismissed_at`` (None) back over the new timestamp.
    """

    def setUp(self):
        self.user = User.objects.create_user(
            email="owner@example.com",
            password="testpass123",
            tos_accepted_at=timezone.now(),
        )
        self.stale = User.objects.get(pk=self.user.pk)
        User.objects.filter(pk=self.user.pk).update(review_banner_dismissed_at=timezone.now())

    def _request(self, data):
        request = RequestFactory().post(reverse("accounts:settings"), data)
        request.user = self.stale
        request.session = SessionStore()
        request._messages = FallbackStorage(request)
        return request

    def _assert_dismissal_kept(self):
        self.user.refresh_from_db()
        self.assertIsNotNone(self.user.review_banner_dismissed_at)

    def test_password_change_keeps_dismissal(self):
        data = {"current_password": "testpass123", "password": "newpass123", "password_confirm": "newpass123"}
        _handle_password_update(self._request(data), self.stale)
        self._assert_dismissal_kept()
        self.assertTrue(self.user.check_password("newpass123"))

    def test_photo_removal_keeps_dismissal(self):
        _handle_photo_update(self._request({"delete_photo": "1"}), self.stale)
        self._assert_dismissal_kept()

    def test_photo_upload_keeps_dismissal(self):
        buf = BytesIO()
        Image.new("RGB", (200, 200)).save(buf, "PNG")
        avatar = SimpleUploadedFile("avatar.png", buf.getvalue(), content_type="image/png")
        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            _handle_photo_update(self._request({"avatar": avatar}), self.stale)
            self._assert_dismissal_kept()
            self.assertTrue(self.user.avatar)
