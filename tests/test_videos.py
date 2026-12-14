"""Offline mobile-order tracking with a synthetic camera feed."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from uuid import UUID

SOURCE = Path(__file__).resolve().parents[1] / "custom_components/stealthcam_command/videos.py"
NOW = datetime(2026, 12, 13, tzinfo=timezone.utc)
GUID = "11111111-2222-3333-4444-555555555555"
CLIP = b"\x00\x00\x00\x18ftypisom" + bytes(12)
BASE = "https://app.stealthcamcommand.com/api/"
ASSET = "42/hq/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.AVI"
BUCKET = "https://s3.us-east-1.amazonaws.com/prod.env.sc/"
SIGNATURE = (
    "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Date=20261213T000000Z&X-Amz-Expires=604800"
    "&X-Amz-Credential=EXAMPLE%2F20261213%2Fus-east-1%2Fs3%2Faws4_request"
    "&X-Amz-Security-Token=fictional%2Btoken%2F%3D&X-Amz-SignedHeaders=host"
    "&X-Amz-Signature=" + "7" * 64
)
AVI_URL = BUCKET + ASSET + SIGNATURE
AVI = b"RIFF" + (20).to_bytes(4, "little") + b"AVI LIST" + bytes(12)


class Archive:
    def __init__(self, root):
        self.root = root
        self.sources = {}
        self.older = []
        self.older_offset = None
        self.video_retry = False
        self.offered = []

    def offer_history(self, batch):
        self.offered.append(batch)

    def video_path(self, key, record, extension="mp4"):
        folder = self.root / key[1]
        folder.mkdir(exist_ok=True)
        return folder / ("video." + extension)


class MobileOrders(unittest.TestCase):
    def setUp(self):
        http = MagicMock()
        http.RequestException = OSError
        with patch.dict(sys.modules, {"requests": http}):
            self.module = runpy.run_path(str(SOURCE))
        self.http = http
        self.client_avi = http.Session.return_value.__enter__.return_value
        self.client_avi.get.side_effect = self.get_avi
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
        self.client.history_page.return_value = []
        self.avi_headers = {"Content-Type": "video/x-msvideo", "Content-Length": str(len(AVI))}
        self.avi_urls = {AVI_URL}

    def completed_avi(self):
        self.capture.update(hqPhotoStatus="Completed", hqImageUrls=[AVI_URL],
                            videoTranscodingStatus="InProgress")
        self.detail.update(hqPhotoStatus="Completed", hqImageUrl=ASSET,
                           videoTranscodingStatus="InProgress")
        self.body = AVI

    def get_avi(self, url, **kwargs):
        self.assertIn(url, self.avi_urls)
        self.assertFalse(self.client_avi.trust_env)
        self.assertEqual(kwargs, {"headers": {"Accept-Encoding": "identity"}, "stream": True,
                                  "timeout": (5, 15), "allow_redirects": False})
        response = MagicMock(status_code=self.status, headers=self.avi_headers)
        response.__enter__.return_value = response
        response.iter_content.return_value = [self.body[:10], self.body[10:]]
        return response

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

    def poll(self, days=0, archive=None):
        self.module["sync_videos"](self.client, self.cameras, self.root, self.root / "state.json",
                                   NOW + timedelta(days=days), archive=archive)
        self.client.session.patch.assert_not_called()
        self.client.session.post.assert_not_called()
        return list((self.root / "videos").iterdir())

    def test_fulfilled_avi_anonymous_once_without_proxy(self):
        self.completed_avi()
        files = self.poll()
        self.assertEqual(files, [self.root / "videos" / f"42-{GUID}.avi"])
        self.assertEqual(files[0].read_bytes(), AVI)
        camera = self.cameras["device"]
        self.assertEqual(camera["saved_videos"], [{"guid": GUID, "local_file": str(files[0])}])
        self.assertEqual(camera["recent_photos"][0]["local_files"], [str(files[0])])
        self.assertEqual(self.poll(), files)
        self.assertEqual(camera["saved_videos"], [])
        self.client.session.get.assert_called_once()
        self.client_avi.get.assert_called_once()
        self.assertNotIn("X-Amz", (self.root / "state.json").read_text())

    def test_avi_reject_mismatched_history_or_detail(self):
        self.completed_avi()
        signed = self.module["_signed_avi"]
        key = ("42", GUID)
        self.assertEqual(signed(self.capture, self.detail, key, NOW), AVI_URL)
        for change in ({"deviceId": 43}, {"imageGuid": str(UUID(int=99))}, {"type": "Photo"},
                       {"guid": str(UUID(int=99))}, {"hqPhotoStatus": "Pending"},
                       {"hqVideoStatus": "Cancelled"}):
            self.assertIsNone(signed({**self.capture, **change}, self.detail, key, NOW))
            self.assertIsNone(signed(self.capture, {**self.detail, **change}, key, NOW))
        for asset in (ASSET.replace("aaa", "bbb"), ASSET.replace("42/", "43/"),
                      "/" + ASSET, AVI_URL, ASSET + "?download", ASSET.replace("/hq/", "/hd/")):
            self.detail.update(hqImageUrl=asset, hqVideoStatus="Completed")
            self.assertEqual(self.poll(), [])
        self.assertEqual(self.client.session.get.call_count, 6)
        self.http.Session.assert_not_called()

    def test_avi_require_exact_fresh_signed_history_object(self):
        self.completed_avi()
        for urls in (
            [], [AVI_URL, AVI_URL], [AVI_URL.replace("https:", "http:")],
            [AVI_URL.replace("amazonaws.com", "amazonaws.com.example.invalid")],
            [AVI_URL.replace("prod.env.sc", "other")], [AVI_URL.replace("/42/", "/43/")],
            [AVI_URL.replace("/hq/", "/hq/../hq/")], [AVI_URL.replace("aaa", "bbb")],
            [AVI_URL.replace("/hq/", "/%68q/")], [AVI_URL.replace("/hq/", "/hd/")],
            [AVI_URL.replace("s3.", "someone@s3.")], [AVI_URL + "#fragment"],
            [AVI_URL + "&X-Amz-Signature=" + "7" * 64], [AVI_URL + "&versionId=other"],
            [AVI_URL.replace("us-east-1%2F", "us-west-1%2F")],
            [AVI_URL.replace("AWS4-HMAC-SHA256", "other")], [AVI_URL[:-1]],
            [AVI_URL.replace("604800", "604801")], [AVI_URL.replace("604800", "0")],
            [AVI_URL.replace("T000000", "T220000")], [BUCKET + ASSET],
        ):
            self.capture["hqImageUrls"] = urls
            self.assertEqual(self.poll(), [])
        self.capture["hqImageUrls"] = [AVI_URL]
        self.assertEqual(self.poll(days=7), [])
        self.http.Session.assert_not_called()
        self.assertNotIn("X-Amz", (self.root / "state.json").read_text())

    def test_avi_detail_without_fresh_history_waits_for_reconciliation(self):
        self.assertEqual(self.poll(), [])
        self.completed_avi()
        self.client.capture_page = []
        self.assertEqual(self.poll(), [])
        watch = json.loads((self.root / "state.json").read_text())["watch"][0]
        self.assertEqual(watch["status"], "Completed")
        self.assertTrue(watch["avi"])
        self.client.session.get.reset_mock()
        self.assertEqual(self.poll(), [])
        self.client.session.get.assert_not_called()
        self.http.Session.assert_not_called()
        self.client.capture_page = [self.capture]
        self.assertEqual(len(self.poll()), 1)

    def test_avi_reject_redirect_corruption_and_retry_only_fresh_source(self):
        self.completed_avi()
        self.status = 302
        self.assertEqual(self.poll(), [])
        self.status = 200
        for payload in (AVI[:12], CLIP, AVI.replace(b"RIFF", b"HTML"),
                        AVI.replace(b"LIST", b"JUNK"), AVI.replace(b"AVI ", b"WAVE"),
                        AVI[:4] + bytes(4) + AVI[8:]):
            self.body = payload
            self.assertEqual(self.poll(), [])
        self.body = AVI
        headers = self.avi_headers
        for change in ({"Content-Length": "0"}, {"Content-Length": str(129 * 1024 * 1024)},
                       {"Content-Type": "text/html"}, {"Content-Encoding": "gzip"},
                       {"Content-Range": "bytes 0-27/400"}):
            self.avi_headers = {**headers, **change}
            self.assertEqual(self.poll(), [])
        self.avi_headers = headers
        self.client_avi.get.side_effect = OSError(AVI_URL)
        with self.assertLogs(level="WARNING") as logs:
            self.assertEqual(self.poll(), [])
        self.assertNotIn("X-Amz", str(logs.output))
        self.assertNotIn("X-Amz", (self.root / "state.json").read_text())
        self.client_avi.get.side_effect = self.get_avi
        self.assertEqual(len(self.poll()), 1)

    def seed_history(self, positions, count):
        """Pre-upgrade watches, unrelated asset UUIDs and 200-row history pages."""
        self.completed_avi()
        archive = Archive(self.root)
        stamp = (NOW - timedelta(days=700)).isoformat()
        history = [dict(deviceId=42, imageGuid=str(UUID(int=n + 1)), type="CameraPhoto",
                        createdDateTime=stamp) for n in range(count)]
        watches = []
        details = {}
        self.avi_urls = set()
        for index in positions:
            row = history[index]
            asset = f"42/hq/{UUID(int=count + index + 1)}.AVI"
            url = BUCKET + asset + SIGNATURE
            self.avi_urls.add(url)
            row.update(type="AnimatedThumbnails", hqPhotoStatus="Completed", hqImageUrls=[url])
            detail = dict(row, hqImageUrl=asset)
            detail.pop("hqImageUrls")
            details[BASE + f"v3/file-manager/images/{row['imageGuid']}/42"] = detail
            watches.append(dict(status="Completed", imageGuid=row["imageGuid"], deviceId="42",
                                createdDateTime=stamp, stale_link=url))
        (self.root / "state.json").write_text(json.dumps({"offset": 600, "watch": watches}))

        def detail_for(url, **kwargs):
            self.assertFalse(kwargs["allow_redirects"])
            reply = MagicMock(status_code=200)
            reply.__enter__.return_value = reply
            reply.json.return_value = details[url]
            return reply

        self.client.session.get.side_effect = detail_for
        self.client.capture_page = history[:200]
        self.client.history_page.side_effect = lambda offset, limit: history[offset:offset + 200]
        archive.older = history[200:400]
        archive.older_offset = 200
        return archive

    def test_upgrade_recovers_completed_avi_from_short_history_pages(self):
        archive = self.seed_history([0, 1, *range(1000, 1006), *range(2000, 2004)], 3800)
        offsets = []
        for _ in range(5):
            self.client.history_page.reset_mock()
            self.client.session.get.reset_mock()
            self.poll(archive=archive)
            self.assertLessEqual(self.client.history_page.call_count, 2)
            self.assertLessEqual(self.client.session.get.call_count, 8)
            offsets.extend(call.args[0] for call in self.client.history_page.call_args_list)
            self.assertNotIn("X-Amz", (self.root / "state.json").read_text())
        self.assertEqual(offsets, list(range(400, 2001, 200)))
        self.assertEqual(len(archive.offered), len(offsets))
        self.assertEqual(len(archive.sources), 12)
        self.assertEqual(self.cameras["device"]["watched_videos"], 0)
        self.assertEqual(len(list(self.root.glob("*/video.avi"))), 12)
        self.assertEqual(len(list(self.root.glob("*/video.mp4"))), 0)
        self.client.history_page.reset_mock()
        self.client.session.get.reset_mock()
        self.poll(archive=archive)
        self.client.history_page.assert_not_called()
        self.client.session.get.assert_not_called()
        self.assertEqual(self.client_avi.get.call_count, 12)
        self.assertEqual({call.args[0] for call in self.client_avi.get.call_args_list}, self.avi_urls)

    def test_avi_busy_history_page_resumes_and_does_not_repeat_orders(self):
        archive = self.seed_history(range(200, 211), 600)
        self.poll(archive=archive)
        self.assertTrue(archive.video_retry)
        self.assertEqual(self.client_avi.get.call_count, 8)
        archive.video_retry = False
        self.poll(archive=archive)
        self.assertFalse(archive.video_retry)
        self.assertEqual(self.client_avi.get.call_count, 11)
        self.assertEqual(self.cameras["device"]["watched_videos"], 0)

    def test_avi_busy_extra_page_resumes_without_losing_unattempted_orders(self):
        archive = self.seed_history(range(400, 411), 1200)
        self.poll(archive=archive)
        self.assertEqual(self.client_avi.get.call_count, 8)
        state = json.loads((self.root / "state.json").read_text())
        self.assertEqual(state["completed_offset"], 400)
        self.poll(archive=archive)
        self.assertEqual(self.client_avi.get.call_count, 11)
        self.assertEqual(self.cameras["device"]["watched_videos"], 0)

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
