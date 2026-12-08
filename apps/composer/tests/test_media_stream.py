"""Tests for the composer's same-origin media stream endpoint (frame picker)."""

import shutil
import tempfile

from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.media_library.models import MediaAsset
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.workspaces.models import Workspace

TEMP_MEDIA_ROOT = tempfile.mkdtemp(prefix="bb-test-media-")


def tearDownModule():
    shutil.rmtree(TEMP_MEDIA_ROOT, ignore_errors=True)


@override_settings(MEDIA_ROOT=TEMP_MEDIA_ROOT)
class MediaStreamTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="owner@example.com",
            password="testpass123",
            tos_accepted_at=timezone.now(),
        )
        self.org = Organization.objects.create(name="Test Org")
        self.workspace = Workspace.objects.create(organization=self.org, name="Test Workspace")
        OrgMembership.objects.create(user=self.user, organization=self.org, org_role=OrgMembership.OrgRole.OWNER)
        WorkspaceMembership.objects.create(
            user=self.user,
            workspace=self.workspace,
            workspace_role=WorkspaceMembership.WorkspaceRole.OWNER,
        )
        self.asset = MediaAsset.objects.create(
            workspace=self.workspace,
            uploaded_by=self.user,
            file=ContentFile(b"video-bytes", name="clip.mp4"),
            filename="clip.mp4",
            media_type=MediaAsset.MediaType.VIDEO,
            mime_type="video/mp4",
            file_size=11,
            source="upload",
        )
        self.client.force_login(self.user)

    def _url(self, asset_id):
        return reverse(
            "composer:media_stream",
            kwargs={"workspace_id": self.workspace.id, "asset_id": asset_id},
        )

    def test_streams_bytes_with_mime_type(self):
        response = self.client.get(self._url(self.asset.id))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "video/mp4")
        self.assertEqual(response["Accept-Ranges"], "bytes")
        self.assertEqual(b"".join(response.streaming_content), b"video-bytes")

    def test_range_request_returns_partial_content(self):
        # "video-bytes" -> bytes 2..5 are "deo-"
        response = self.client.get(self._url(self.asset.id), HTTP_RANGE="bytes=2-5")
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response["Content-Range"], "bytes 2-5/11")
        self.assertEqual(response["Content-Length"], "4")
        self.assertEqual(b"".join(response.streaming_content), b"deo-")

    def test_open_ended_range_returns_tail(self):
        response = self.client.get(self._url(self.asset.id), HTTP_RANGE="bytes=6-")
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response["Content-Range"], "bytes 6-10/11")
        self.assertEqual(b"".join(response.streaming_content), b"bytes")

    def test_suffix_range_returns_last_bytes(self):
        response = self.client.get(self._url(self.asset.id), HTTP_RANGE="bytes=-5")
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response["Content-Range"], "bytes 6-10/11")
        self.assertEqual(b"".join(response.streaming_content), b"bytes")

    def test_unsatisfiable_range_returns_416(self):
        response = self.client.get(self._url(self.asset.id), HTTP_RANGE="bytes=99-")
        self.assertEqual(response.status_code, 416)
        self.assertEqual(response["Content-Range"], "bytes */11")

    def test_other_workspace_asset_is_404(self):
        other_ws = Workspace.objects.create(organization=Organization.objects.create(name="Other"), name="Other WS")
        other_asset = MediaAsset.objects.create(
            workspace=other_ws,
            uploaded_by=self.user,
            file=ContentFile(b"x", name="other.mp4"),
            filename="other.mp4",
            media_type=MediaAsset.MediaType.VIDEO,
            mime_type="video/mp4",
            file_size=1,
            source="upload",
        )
        response = self.client.get(self._url(other_asset.id))
        self.assertEqual(response.status_code, 404)

    def test_requires_login(self):
        self.client.logout()
        response = self.client.get(self._url(self.asset.id))
        self.assertEqual(response.status_code, 302)
