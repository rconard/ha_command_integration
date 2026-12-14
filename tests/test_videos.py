"""Offline mobile-order tracking with a synthetic camera feed."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

SOURCE = Path(__file__).resolve().parents[1] / "custom_components/stealthcam_command/videos.py"
NOW = datetime(2026, 12, 13, tzinfo=timezone.utc)
GUID = "11111111-2222-3333-4444-555555555555"
CLIP = b"\x00\x00\x00\x18ftypisom" + bytes(12)
BASE = "https://app.stealthcamcommand.com/api/"


class MobileOrders(unittest.TestCase):
    def setUp(self):
        http = MagicMock()
        http.RequestException = OSError
        with patch.dict(sys.modules, {"requests": http}):
            self.module = runpy.run_path(str(SOURCE))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.client = MagicMock()
        self.capture = dict(deviceId=42, imageGuid=GUID, type="AnimatedThumbnails",
                            createdDateTime=(NOW - timedelta(days=14)).isoformat(),
                            hqPhotoStatus="Pending")
        self.client.capture_page = [self.capture]
        self.detail = dict(self.capture)
        self.cameras = {"device": {"id": 42, "recent_photos": [{"guid": GUID}]}}
        self.body = CLIP
        self.status = 200
        self.client.session.get.side_effect = self.get

    def get(self, url, **kwargs):
        self.assertFalse(kwargs["allow_redirects"])
        response = MagicMock()
        response.status_code = 200
        response.__enter__.return_value = response
        if url == BASE + f"v3/file-manager/images/{GUID}/42":
            response.json.return_value = self.detail
        elif url == BASE + f"v2/file-proxy/image/{GUID}/42/hd":
            self.assertEqual(self.detail.get("hqVideoStatus", self.detail.get("hqPhotoStatus")), "Completed")
            response.status_code = self.status
            response.headers = {}
            response.iter_content.return_value = [self.body]
        else:
            self.fail("Unexpected endpoint")
        return response

    def poll(self, days=0):
        self.module["sync_videos"](self.client, self.cameras, self.root, self.root / "state.json",
                                   NOW + timedelta(days=days))
        self.client.session.patch.assert_not_called()
        self.client.session.post.assert_not_called()
        return list((self.root / "videos").iterdir())

    def test_pending_survives_age_and_restart(self):
        self.assertEqual(self.poll(), [])
        self.assertEqual(self.cameras["device"]["watched_videos"], 1)
        self.client.capture_page = []
        self.detail["hqVideoStatus"] = "Completed"
        files = self.poll(5)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].read_bytes(), CLIP)
        self.assertEqual(self.cameras["device"]["saved_videos"],
                         [{"guid": GUID, "local_file": str(files[0])}])
        self.assertEqual(self.cameras["device"]["watched_videos"], 0)
        self.client.session.get.reset_mock()
        self.client.capture_page = [self.capture]
        self.poll()
        self.client.session.get.assert_not_called()
        self.assertEqual(self.cameras["device"]["saved_videos"], [])

    def test_no_order_or_outside_window(self):
        for state in (None, "Unknown", "NotRequested", "Cancelled", "Failed"):
            self.capture["hqPhotoStatus"] = state
            self.assertEqual(self.poll(), [])
        self.capture["hqPhotoStatus"] = "Completed"
        self.assertEqual(self.poll(3), [])
        self.client.session.get.assert_not_called()

    def test_mobile_order_after_initial_poll(self):
        self.capture["hqPhotoStatus"] = "NotRequested"
        self.assertEqual(self.poll(), [])
        self.client.session.get.assert_not_called()
        self.capture["hqPhotoStatus"] = "Pending"
        self.assertEqual(self.poll(), [])
        self.capture["hqPhotoStatus"] = "Cancelled"
        self.detail["hqVideoStatus"] = "Completed"
        self.client.session.get.reset_mock()
        self.assertEqual(self.poll(), [])
        self.client.session.get.assert_not_called()

    def test_rolling_history_and_grace(self):
        self.client.capture_page = [{"createdDateTime": NOW.isoformat()}] * 600
        self.client.history_page.side_effect = [self.client.capture_page, [self.capture]]
        self.assertEqual(self.poll(), [])
        self.detail["hqVideoStatus"] = "Completed"
        self.assertEqual(len(self.poll(0.5)), 1)
        self.client.history_page.assert_called_with(1200, 600)

    def test_cancelled_detail_does_not_announce_a_download(self):
        self.detail["hqVideoStatus"] = "Cancelled"
        self.assertEqual(self.poll(), [])
        self.assertEqual(self.cameras["device"]["saved_videos"], [])

    def test_completed_generic_order_bucket_identity(self):
        self.detail["hqPhotoStatus"] = "Completed"
        for bucket in ("other", "prod.env.sc"):
            self.detail["hqImageUrls"] = [f"https://s3.us-east-1.amazonaws.com/{bucket}/42/{GUID}.mp4?example"]
            self.assertEqual(len(self.poll()), int(bucket == "prod.env.sc"))

    def test_generic_photo_status_needs_matching_video(self):
        self.detail["hqPhotoStatus"] = "Completed"
        self.assertEqual(self.poll(), [])
        self.detail["hqVideoUrl"] = f"https://cdn.stealthcamcommand.com/43/{GUID}.mp4"
        self.assertEqual(self.poll(), [])
        self.assertEqual(self.client.session.get.call_count, 2)
        self.detail["hqVideoUrl"] = f"https://cdn.stealthcamcommand.com/42/{GUID}.mp4"
        self.assertEqual(len(self.poll()), 1)

    def test_ready_beyond_first_600(self):
        self.client.capture_page = [{"createdDateTime": NOW.isoformat()}] * 600
        self.capture["hqPhotoStatus"] = "Completed"
        self.detail["hqVideoStatus"] = "Completed"
        self.client.history_page.return_value = [self.capture]
        self.cameras["device"]["recent_photos"] = []
        self.assertEqual(len(self.poll()), 1)
        self.client.history_page.assert_called_once_with(600, 600)

    def test_requires_matching_ready_detail(self):
        self.capture["hqPhotoStatus"] = "Completed"
        for change in ({"deviceId": 43}, {"imageGuid": "different"}, {"type": "Photo"},
                       {"hqVideoStatus": "Pending"}, {"hqVideoStatus": "NotRequested"},
                       {"hqPhotoStatus": None}):
            self.detail = {**self.capture, "hqVideoUrl": f"https://cdn.stealthcamcommand.com/42/{GUID}.mp4", **change}
            self.client.session.get.reset_mock()
            self.assertEqual(self.poll(), [])
            self.assertEqual(self.client.session.get.call_count, 1)

    def test_redirect_and_invalid_media_retried(self):
        self.capture["hqVideoStatus"] = self.detail["hqVideoStatus"] = "Completed"
        self.status = 302
        self.assertEqual(self.poll(), [])
        self.status = 200
        self.body = b"<html>login</html>"
        self.assertEqual(self.poll(), [])
        self.body = CLIP
        self.assertEqual(len(self.poll()), 1)


if __name__ == "__main__":
    unittest.main()
