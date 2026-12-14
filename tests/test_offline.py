"""Offline regression checks. Never import HA or a real HTTP client."""
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "stealthcam_command"


class CameraTests(unittest.TestCase):
    def setUp(self):
        self.http = MagicMock()
        self.http.RequestException = OSError
        with patch.dict(sys.modules, {"requests": self.http}):
            self.api = runpy.run_path(str(COMPONENT / "camera_api" / "client.py"))
            self.media = runpy.run_path(str(COMPONENT / "media.py"))
        self.client = self.api["TrailCameraClient"]("sample@example.invalid", "dummy")
        self.hosts = frozenset({"photos.example.invalid"})
        self.url = "https://photos.example.invalid/photo.jpg"

    def test_marketplace_text_encoding(self):
        for path in [COMPONENT.parents[1] / "README.md", *COMPONENT.rglob("*.json"),
                     *COMPONENT.rglob("*.py")]:
            path.read_text(encoding="utf-8")

    def test_signed_vendor_bucket(self):
        guid = "11111111-2222-3333-4444-555555555555"
        base = f"https://s3.us-east-1.amazonaws.com/prod.env.sc/42/{guid}"
        signature = "?X-Amz-Expires=60&X-Amz-Signature=" + "a" * 64
        url = base + "_1.JPG" + signature
        record = {"device_id": 42, "guid": guid, "is_video": True, "frame_urls": [url]}
        self.assertEqual(self.media["select_still"](record), url)
        self.assertEqual(list(self.media["media_groups"](record)), [[("frame1.jpg", url)]])
        self.assertEqual(self.media["select_still"]({
            "id": 42, "latest_image_guid": guid, "latest_is_video": True,
            "latest_frame_urls": [url]}, latest=True), url)
        for bad in (url.replace("/42/", "/43/"), url.replace(guid, "a" * 36),
                    url.replace("prod.env.sc", "other"), url.split("?")[0],
                    url.replace("_1.JPG", ".mp4"), url.replace("_1.JPG", "_4.JPG")):
            self.assertIsNone(self.media["select_still"]({**record, "frame_urls": [bad]}))
        self.http.Session.reset_mock()
        for bad in (url.replace("prod.env.sc", "other"), url.split("?")[0],
                    url.replace("amazonaws.com", "amazonaws.com.invalid")):
            self.assertIsNone(self.media["fetch_photo"](bad, frozenset()))
        self.http.Session.assert_not_called()
        session = self.http.Session.return_value.__enter__.return_value
        response = session.get.return_value.__enter__.return_value
        response.status_code = 200
        response.headers = {}
        response.iter_content.return_value = [bytes.fromhex("ffd8ff01ffd9")]
        self.assertIsNotNone(self.media["fetch_photo"](url, frozenset()))
        self.assertFalse(session.get.call_args.kwargs["allow_redirects"])

    def test_fresh_install_signed_media_and_rotating_urls(self):
        session = self.http.Session.return_value.__enter__.return_value
        response = session.get.return_value.__enter__.return_value
        response.status_code = 200
        response.headers = {}
        jpeg = bytes.fromhex("ffd8ff01ffd9")
        response.iter_content.return_value = [jpeg]

        def poll(signature):
            cameras = {}
            for device in (123, 456):
                guid = f"12345678-1234-1234-1234-{device:012d}"
                base = f"https://s3.us-east-1.amazonaws.com/prod.env.sc/{device}/{guid}"
                query = "?X-Amz-Signature=" + signature * 64
                urls = [base + suffix + ".JPG" + query for suffix in
                        ([""] if device == 123 else ["_1", "_2", "_3"])]
                cameras[str(device)] = dict(id=device, latest_image_guid=guid,
                    latest_frame_urls=urls, latest_image_url=urls[0],
                    latest_is_video=device == 456, recent_photos=[])
            self.media["cache_media"](cameras, root, frozenset())
            self.assertEqual(cameras["123"]["cached_stills"], 1)
            self.assertEqual(cameras["456"]["cached_stills"], 3)
            for camera in cameras.values():
                self.assertEqual(camera["cache_status"], "ready")
                self.assertEqual(self.media["camera_still"](camera, frozenset(), latest=True), jpeg)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "new" / "entry"
            poll("a")
            poll("b")
            self.assertEqual(session.get.call_count, 4)
            self.assertEqual(len(list(root.glob("*.jpg"))), 4)

    def test_photo_permissions(self):
        self.http.Session.reset_mock()
        for bad in [self.url + ".mp4?name=preview.jpg", "https://photos.example.invalid/download",
                    "http://photos.example.invalid/a", "https://unapproved.invalid/a",
                    "https://photos.example.invalid:8443/a", "file:///sample", None]:
            self.assertIsNone(self.media["fetch_photo"](bad, self.hosts))
        self.http.Session.assert_not_called()

    def test_video_preview_only(self):
        select = self.media["select_still"]
        for prefix in ("", "latest_"):
            capture = {prefix + "is_video": True, prefix + "video_url": "video.mp4",
                       prefix + "hd_image_url": "hq.jpg", prefix + "image_url": "video.mp4"}
            capture[prefix + "thumb_url"] = "https://cdn.stealthcamcommand.com/42/sample_1_thumb.png"
            capture["latest_image_guid" if prefix else "guid"] = "sample"
            frame = "https://cdn.stealthcamcommand.com/42/sample_1.JPG?signature=dummy"
            for bad in [None, "video.mp4", "hq.jpg", frame.replace("sample", "other"),
                        frame.replace("cdn.", "untrusted."), frame.replace("_1.JPG", ".mp4")]:
                capture[prefix + "frame_urls"] = [bad]
                self.assertIsNone(select(capture, latest=bool(prefix)))
            capture[prefix + "frame_urls"] = [frame, frame.replace("_1", "_2"), frame.replace("_1", "_3")]
            self.assertEqual(select(capture, latest=bool(prefix)), frame)
            capture[prefix + "hd_image_url"] = frame
            capture[prefix + "frame_urls"] = [frame]
            self.assertIsNone(select(capture, latest=bool(prefix)))
        self.assertEqual(select({"image_url": "still.jpg"}), "still.jpg")

    def test_camera_preview(self):
        base = "https://cdn.stealthcamcommand.com/42/sample"
        frames = [f"{base}_{i}.JPG" for i in range(1, 4)]
        video = self.api["extract_video_info"]({
            "type": "AnimatedThumbnails", "imageUrls": frames,
            "thumbnailUrls": [base + "_1_thumb.png"], "hqVideoUrl": base + ".mp4",
        })
        self.assertTrue(video["is_video"])
        url = self.media["select_still"]({**video, "guid": "sample"})
        session = self.http.Session.return_value.__enter__.return_value
        response = session.get.return_value.__enter__.return_value
        response.status_code = 200
        response.headers = {}
        response.iter_content.return_value = [b"\xff\xd8\xffsample\xff\xd9"]
        self.assertIsNotNone(self.media["fetch_photo"](url, frozenset()))
        session.get.assert_called_once()
        self.assertEqual(session.get.call_args.args, (frames[0],))

    def test_preview_cache(self):
        base = "https://cdn.stealthcamcommand.com/42/sample"
        frames = [f"{base}_{i}.JPG" for i in range(1, 4)]
        record = {"guid": "sample", "is_video": True, "frame_urls": frames,
                  "video_url": base + ".mp4", "hq_photo_status": "NotRequested"}
        data = {"camera": {"latest_image_guid": "sample", "recent_photos": [record]}}
        cache = self.media["cache_media"]
        with tempfile.TemporaryDirectory() as tmp, patch.dict(cache.__globals__, {"_download": MagicMock(return_value=b"example") }):
            download = cache.__globals__["_download"]
            cache(data, tmp, self.hosts)
            self.assertEqual([call.args[0] for call in download.call_args_list], frames)
            self.assertEqual(len(list(Path(tmp).iterdir())), 3)
            record["hq_video_status"] = "Pending"
            cache(data, tmp, self.hosts)
            self.assertEqual(download.call_count, 3)
            record["hq_video_status"] = "Completed"
            cache(data, tmp, self.hosts)
            # Even completed videos go through the separate readiness gate.
            self.assertEqual(download.call_count, 3)
            self.assertFalse(list(Path(tmp).glob("*.mp4")))
            self.assertEqual(len(record["local_files"]), 3)
            self.assertEqual(self.media["camera_still"](data["camera"], self.hosts, latest=True), b"example")

    def test_cache_limit(self):
        cache = self.media["cache_media"]
        with tempfile.TemporaryDirectory() as tmp, patch.dict(cache.__globals__, {"_download": MagicMock(return_value=b"test")}):
            other = Path(tmp) / "owner.jpg"
            other.write_bytes(b"keep")
            for guid in ("first", "second"):
                record = {"guid": guid, "image_url": self.url}
                cache({"a": {"recent_photos": [record]}}, tmp, self.hosts, budget=4)
            self.assertEqual(len(list(Path(tmp).iterdir())), 2)
            self.assertEqual(other.read_bytes(), b"keep")
            self.assertTrue(Path(record["local_files"][0]).exists())

    def test_existing_photo_priority(self):
        cache = self.media["cache_media"]
        record = {"guid": "test", "hd_image_url": "hd.jpg", "standard_url": "standard.jpg",
                  "thumb_url": "thumbnail.png"}
        data = {"camera": {"recent_photos": [record]}}
        download = MagicMock(side_effect=[None, b"regular", b"high"])
        with tempfile.TemporaryDirectory() as tmp, patch.dict(cache.__globals__, {"_download": download}):
            cache(data, tmp, self.hosts)
            cache(data, tmp, self.hosts)
            cache(data, tmp, self.hosts)
            self.assertEqual([call.args[0] for call in download.call_args_list],
                             ["hd.jpg", "standard.jpg", "hd.jpg"])
            self.assertEqual(Path(record["local_files"][-1]).read_bytes(), b"high")

    def test_streaming(self):
        session = self.http.Session.return_value.__enter__.return_value
        response = session.get.return_value.__enter__.return_value
        response.headers = {}
        response.status_code = 200
        jpeg = b"\xff\xd8\xffsample\xff\xd9"
        response.iter_content.return_value = [jpeg]
        fetch = self.media["fetch_photo"]
        self.assertEqual(fetch(self.url, self.hosts), jpeg)
        self.assertFalse(session.trust_env)
        self.assertFalse(session.get.call_args.kwargs["allow_redirects"])
        response.iter_content.return_value = [b"not an image"]
        self.assertIsNone(fetch(self.url, self.hosts))
        response.iter_content.return_value = [jpeg, bytes(self.media["MAX_PHOTO_BYTES"])]
        self.assertIsNone(fetch(self.url, self.hosts))
        response.status_code = 302
        response.iter_content.return_value = [jpeg]
        self.assertIsNone(fetch(self.url, self.hosts))

    def test_error_redaction(self):
        response = self.client.session.post.return_value
        response.status_code = 403
        response.text = "sensitive response"
        with self.assertRaises(self.api["TrailCameraAuthError"]) as caught:
            self.client.login()
        self.assertNotIn(response.text, str(caught.exception))
        self.assertFalse(self.client.session.post.call_args.kwargs["allow_redirects"])

    def test_capture_labels(self):
        classify = self.api["extract_species_tag"]
        for name, expected in (("Deer", "deer"), ("Whitetail Fawn", "fawn"),
                               ("Whitetail Doe", "doe"), ("Buck", "buck"),
                               ("People", "person"), ("Antlerless Deer", "deer")):
            self.assertEqual(classify({"imageGuid": "a"}, {"a": name}), expected)
            self.assertEqual(classify({"species": name}, {}), expected)
            self.assertEqual(classify({"tags": [{"name": name}]}, {}), expected)
        self.assertEqual(classify({"isDoeScored": True}, {}), "")
        self.assertEqual(classify({"imageGuid": "a"}, {"a": True}), "")

    def test_partial_tag_lookup(self):
        self.client.ensure_auth = MagicMock()
        session = self.client.session
        session.get.return_value.status_code = 200
        session.get.return_value.json.return_value = ["Fox"]
        session.post.return_value.status_code = 503
        self.assertEqual(self.client.fetch_cloud_tags(), {})
        self.assertEqual(self.client.tag_lookup, "partial")
        session.get.return_value.status_code = 503
        self.assertEqual(self.client.fetch_cloud_tags(), {})
        self.assertEqual(self.client.tag_lookup, "unavailable")

    def test_multiple_vendor_tags(self):
        self.client.ensure_auth = MagicMock()
        session = self.client.session
        session.get.return_value.status_code = 200
        session.get.return_value.json.return_value = ["River Otter", "Doe", "Doe", None]
        session.post.return_value.status_code = 200
        session.post.return_value.json.return_value = {"images": [{"guid": "a"}]}
        self.assertEqual(self.client.fetch_cloud_tags(), {"a": ["River Otter", "Doe"]})
        self.assertEqual(session.post.call_count, 2)

    def test_vendor_data_is_separate_from_estimates(self):
        record = {"isBuck": False, "isDoe": True, "score": 0.75, "points": 4,
                  "tags": [{"label": "Example", "confidence": None}]}
        source = {**record, "api_key": "private", "tags": [
            {**record["tags"][0], "accessToken": "private", "Password": "private"}
        ]}
        self.assertEqual(self.api["vendor_record"](source), record)
        self.assertIsNone(self.api["extract_buck_score"](record))
        self.assertEqual(self.api["extract_buck_score"]({"buckScore": 75}), "75")

    def test_read_only_poll(self):
        devices = [{"deviceId": i, "name": "Trail", "physicalDeviceIdentifier": str(i),
                    "latitude": 12.34, "longitude": 23.45} for i in (1, 2)]
        captures = [{"deviceId": 2, "imageGuid": str(i), "imageUrl": self.url,
                     "isPerson": True} for i in range(40)]
        def reply(data):
            response = MagicMock(status_code=200)
            response.json.return_value = data
            return response
        session = self.client.session
        session.get.side_effect = [reply(devices), reply({"cameraStatuses": [
                                       {"physicalDeviceIdentifier": "2", "newField": 0}]}),
                                   reply([captures[0]]), reply(["Person"])]
        session.post.side_effect = [reply({"accessToken": "fake"}),
                                    reply({"images": captures}), reply({"images": captures})]
        data = self.client.get_full_camera_data()
        self.assertEqual(set(data), {"1", "2"})
        self.assertIsNone(data["1"]["latest_image_guid"])
        self.assertEqual(data["2"]["latest_image_guid"], "0")
        self.assertEqual(data["2"]["latitude"], 12.34)
        self.assertEqual(len(data["2"]["recent_photos"]), 36)
        self.assertEqual(data["2"]["recent_photos"][0]["image_url"], self.url)
        self.assertEqual(data["2"]["person_hits_count"], 40)
        self.assertIsNone(data["2"]["battery_level"])
        self.assertEqual(len(data["2"]["capture_feed"]), 40)
        self.assertEqual(data["2"]["tag_lookup"], "ok")
        self.assertEqual(data["2"]["vendor_device"], devices[1])
        self.assertEqual(data["2"]["vendor_status"]["newField"], 0)
        self.assertEqual(data["2"]["vendor_capture"], captures[0])
        self.assertEqual(data["2"]["vendor_tags"], ["Person"])
        self.assertEqual(data["2"]["vendor_captures"], captures[:36])
        self.assertEqual(data["2"]["recent_photos"][35]["vendor_tags"], ["Person"])
        self.assertNotIn("vendor_capture", data["2"]["recent_photos"][0])
        self.assertEqual(data["1"]["vendor_tags"], [])
        for call in session.get.call_args_list + session.post.call_args_list:
            self.assertTrue(call.args[0].startswith("https://app.stealthcamcommand.com/"))
            self.assertFalse(call.kwargs["allow_redirects"])
        base = self.api["BASE_URL_US"]
        self.assertEqual([call.args[0].split("?")[0] for call in session.get.call_args_list],
                         [base + path for path in ("/api/v1/device-management/devices",
                                                   "/api/v4/device-management/devices/status",
                                                   "/api/v3/file-manager/images/latest",
                                                   "/api/v1/file-manager/tags")])
        self.assertEqual([call.args[0] for call in session.post.call_args_list],
                         [base + "/api/v1/login"] + [base + "/api/v6/file-manager/images"] * 2)
        self.assertEqual([call.kwargs["json"] for call in session.post.call_args_list[1:]],
                         [{"takeCount": 600, "skipCount": 0},
                          {"takeCount": 600, "skipCount": 0, "tags": ["Person"]}])
        session.patch.assert_not_called()
        session.delete.assert_not_called()
        session.put.assert_not_called()


if __name__ == "__main__":
    unittest.main()
