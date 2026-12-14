"""Run the real archive against synthetic JPEGs and a mocked, read-only service."""
import hashlib
from contextlib import closing
from datetime import datetime, timezone
from importlib import import_module
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import ModuleType
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image

PACKAGE = ModuleType("offline_camera")
PACKAGE.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components" / "stealthcam_command")]
http = MagicMock()
http.RequestException = OSError
with patch.dict(sys.modules, {"offline_camera": PACKAGE, "requests": http}):
    archive = import_module("offline_camera.archive")
    media = import_module("offline_camera.media")

GUID = "11111111-2222-3333-4444-555555555555"
BASE = "https://s3.us-east-1.amazonaws.com/prod.env.sc/42/"
SIG = "?X-Amz-Signature=" + "a" * 64
STAMP = "2026-12-13T16:06:44-08:00"


def image(color):
    stream = BytesIO()
    Image.new("RGB", (1280, 720), color).save(stream, "JPEG")
    return stream.getvalue()


def capture(guid=GUID, device=42):
    url = BASE.replace("/42/", f"/{device}/") + guid
    return dict(imageGuid=guid, deviceId=device, createdDateTime=STAMP,
                type="AnimatedThumbnails", hqPhotoStatus="NotRequested",
                imageUrls=[url + f"_{i}.JPG" + SIG for i in (1, 2, 3)],
                thumbnailUrls=[url + f"_{i}_thumb.png" + SIG for i in (1, 2, 3)])


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "media"
        self.state = Path(tmp.name) / "state.json"
        self.client = MagicMock()
        self.record = capture()
        self.client.capture_page = [self.record]
        self.client.cloud_tags = {GUID: ["Fox", "Trail"]}
        self.client.history_page.return_value = []
        self.cam = dict(id=42, name="../Test Camera", vendor_capture={**self.record, "wind": 0},
                        latest_image_guid=GUID, recent_photos=[{"guid": GUID}])
        self.data = {"pdi": self.cam}
        self.client.session.get.side_effect = self.detail
        self.frames = [image("red"), image("green"), image("blue")]
        self.download = MagicMock(side_effect=self.fetch)
        patcher = patch.object(archive, "_download", self.download)
        patcher.start()
        self.addCleanup(patcher.stop)

    def detail(self, url, **kwargs):
        self.assertFalse(kwargs["allow_redirects"])
        self.assertIn("/api/v3/file-manager/images/", url)
        guid, device = url.split("/")[-2:]
        result = MagicMock(status_code=200)
        result.__enter__.return_value = result
        result.json.return_value = dict(imageGuid=guid, deviceId=int(device), temperature=45,
                                        accessToken="private", isBuckScored=False)
        return result

    def fetch(self, url, hosts, kind):
        if kind == "png":
            return b"thumbnail"
        for i in (1, 2, 3):
            if f"_{i}.JPG" in url:
                return self.frames[i-1]
        return self.frames[0]

    def poll(self):
        archive.sync_archive(self.client, self.data, self.root, self.state)
        self.client.session.post.assert_not_called()
        self.client.session.put.assert_not_called()

    def test_loop_and_originals_survive_restart_and_expiring_links(self):
        self.poll()
        folder = Path(self.cam["latest_metadata_file"]).parent
        self.assertEqual(folder.relative_to(self.root).as_posix(),
                         f"Test_Camera_42/2026/12/13/16-06-44_{GUID}")
        doc = json.loads((folder / "metadata.json").read_text())
        self.assertNotIn("X-Amz", str(doc))
        self.assertNotIn("private", str(doc))
        self.assertEqual(doc["latest"]["wind"], 0)
        self.assertEqual(doc["detail"]["temperature"], 45)
        self.assertEqual(doc["vendor_tags"], ["Fox", "Trail"])
        self.assertEqual(len(doc["files"]), 7)
        with Image.open(folder / "preview.gif") as gif:
            self.assertEqual((gif.size, gif.n_frames, gif.info["loop"]), ((1280, 720), 3, 0))
            for i in range(3):
                gif.seek(i)
                self.assertEqual(gif.info["duration"], 1500)
                rgb = gif.convert("RGB").getpixel((100, 100))
                self.assertEqual(rgb.index(max(rgb)), i)
                self.assertEqual((folder / f"frame_{i+1}.jpg").read_bytes(), self.frames[i])
        self.assertEqual(media.camera_still(self.cam, frozenset(), latest=True),
                         (folder / "preview.gif").read_bytes())
        self.cam["name"] = "Renamed"
        self.record["imageUrls"] = [u.replace("a"*64, "b"*64) for u in self.record["imageUrls"]]
        self.cam["vendor_capture"] = {}
        self.poll()
        self.assertEqual(self.download.call_count, 6)
        self.assertEqual(self.client.session.get.call_count, 1)
        self.assertEqual(len(list(self.root.rglob("preview.gif"))), 1)
        self.client.capture_page = []
        self.poll()
        self.assertTrue((folder / "metadata.json").exists())

    def test_no_gif_until_all_originals_arrive(self):
        self.download.side_effect = lambda url, *args: None if "_2.JPG" in url else self.fetch(url, *args)
        self.poll()
        self.assertEqual(self.cam["archive"]["pending"], 1)
        self.assertFalse(list(self.root.rglob("*.gif")))
        self.download.side_effect = self.fetch
        self.poll()
        self.assertEqual(self.cam["archive"]["pending"], 0)
        self.assertEqual(self.download.call_count, 7)

    def test_legacy_cache_is_imported_without_removal(self):
        self.root.mkdir()
        key = hashlib.sha256(f"pdi:{GUID}".encode()).hexdigest()
        for i in (1, 2, 3):
            (self.root / f"{key}-frame{i}.jpg").write_bytes(self.frames[i-1])
        self.poll()
        self.assertEqual(self.download.call_count, 3)
        self.assertEqual(len(list(self.root.glob("*.jpg"))), 3)
        self.assertEqual(self.cam["archive"]["gifs"], 1)

    def test_photo_variants_and_wrong_device(self):
        self.record.update(type="CameraPhoto", imageUrls=[BASE + GUID + ".JPG" + SIG],
                           hqImageUrl=BASE + "hd/" + GUID + ".JPG" + SIG,
                           colorizedImageUrls=[BASE + "colorized/" + GUID + ".JPEG" + SIG],
                           enhancedColorizedImageUrl=BASE.replace("/42/", "/43/") + GUID + ".JPEG" + SIG,
                           thumbnailUrls=[BASE + GUID + "_thumb.png" + SIG])
        self.cam["vendor_capture"] = self.record
        self.poll()
        self.assertEqual(self.download.call_count, 4)
        self.assertEqual({Path(f).name for f in self.cam["latest_local_files"]},
                         {"photo.jpg", "hd.jpg", "thumbnail.png", "colorized.jpg"})
        self.assertTrue(self.cam["latest_preferred_file"].endswith("hd.jpg"))
        self.assertEqual(self.cam["cache_unsupported"], 1)

    def test_backfill_and_device_isolation(self):
        # Keep the independent recent mobile-order sweep outside this test.
        self.record["createdDateTime"] = "2001-01-01T00:00:00Z"
        self.data["other"] = dict(id=43, name="Same", vendor_capture={}, recent_photos=[])
        self.client.history_page.side_effect = lambda offset, limit: {
            1: [capture(device=43)], 2: [capture("2"+GUID[1:])],
        }.get(offset, [])
        self.poll()
        self.poll()
        self.poll()
        self.poll()
        self.poll()
        self.assertEqual([c.args[0] for c in self.client.history_page.call_args_list], [1, 1, 2, 2, 3])
        self.assertEqual(self.cam["archive"]["captures"], 2)
        self.assertEqual(self.data["other"]["archive"]["captures"], 1)

    def test_existing_completed_video_is_saved_next_to_frames_once(self):
        self.record["hqPhotoStatus"] = "Completed"
        calls = []
        def get(url, **kwargs):
            if "/file-proxy/" not in url:
                result = self.detail(url, **kwargs)
                result.json.return_value.update(type="AnimatedThumbnails", hqPhotoStatus="Completed",
                                                hqVideoUrl=BASE + GUID + ".mp4" + SIG)
                return result
            calls.append(url)
            response = MagicMock(status_code=200, headers={})
            response.__enter__.return_value = response
            response.iter_content.return_value = [b"1234ftyp" + bytes(8)]
            return response
        self.client.session.get.side_effect = get
        self.poll()
        folder = Path(self.cam["latest_metadata_file"]).parent
        self.assertTrue((folder / "video.mp4").exists())
        self.assertIn("video.mp4", json.loads((folder / "metadata.json").read_text())["files"])
        self.assertEqual(self.cam["archive"]["videos"], 1)
        self.poll()
        self.assertEqual(len(calls), 1)

    def test_wrong_detail_identity_never_overwrites_capture(self):
        response = self.detail(f"{archive.APP}/api/v3/file-manager/images/{GUID}/77", allow_redirects=False)
        self.client.session.get.side_effect = None
        self.client.session.get.return_value = response
        self.poll()
        self.assertEqual(self.cam["archive"]["details"], 0)
        self.assertTrue(self.cam["latest_preferred_file"].endswith(".gif"))

    def test_relative_media_keys_are_evidence_only(self):
        detail = {"originalImageUrl": f"42/{GUID}_1.JPG",
                  "thumbnailUrl": f"42/{GUID}_1_thumb.png",
                  "hqImageUrl": f"42/hq/{GUID}.AVI"}
        files, unsupported = archive._assets(("42", GUID), [detail, self.record])
        self.assertEqual(unsupported, [])
        self.assertEqual(len(files), 6)
        self.assertTrue(all(url.startswith(BASE) and url.endswith(SIG) for url in files.values()))
        self.assertEqual(archive._assets(("42", GUID), [detail]),
                         ({}, ["originalImage", "thumbnail"]))
        detail["originalImageUrl"] = f"42/{GUID}_4.JPG"
        self.assertEqual(archive._assets(("42", GUID), [self.record, detail])[1],
                         ["originalImage"])
        self.assertEqual(archive._clean(["42/photo.JPG" + SIG, "photo.JPG" + SIG,
                                         "/42/test?q=private", "wildlife?"]),
                         ["42/photo.JPG", "photo.JPG", "/42/test", "wildlife?"])

    def test_upgrade_revisits_unsupported_and_waits_for_fresh_signed_history(self):
        old = capture("2" + GUID[1:])
        guid = old["imageGuid"]
        self.record["createdDateTime"] = "2001-01-01T00:00:00Z"
        folder = self.root / "Test_42" / ("undated_" + guid)
        folder.mkdir(parents=True)
        meta = folder / "metadata.json"
        meta.write_text(json.dumps({
            "guid": guid, "device_id": "42", "first_seen": STAMP,
            "history": archive._clean(old),
            "detail": {"imageUrl": f"42/{guid}_1.JPG" + SIG},
            "files": [], "unsupported_fields": ["image", "thumbnail"],
        }))
        with closing(sqlite3.connect(self.state.with_suffix(".sqlite3"))) as db:
            db.executescript("""
                CREATE TABLE captures (
                    device TEXT, guid TEXT, folder TEXT NOT NULL, pending INTEGER DEFAULT 1,
                    attempted REAL DEFAULT 0, images INTEGER DEFAULT 0, gifs INTEGER DEFAULT 0,
                    clips INTEGER DEFAULT 0, details INTEGER DEFAULT 0,
                    unsupported INTEGER DEFAULT 0, missing INTEGER DEFAULT 0,
                    PRIMARY KEY(device,guid));
                CREATE TABLE progress(id INTEGER PRIMARY KEY, offset INTEGER, resume REAL);
                INSERT INTO progress VALUES(1,999,9999999999);
                PRAGMA user_version=1;
            """)
            db.execute("INSERT INTO captures(device,guid,folder,unsupported,pending,attempted) "
                       "VALUES('42',?,?,1,0,123)", (guid, folder.relative_to(self.root).as_posix()))
            db.commit()
        self.client.history_page.side_effect = lambda offset, limit: {
            1: [capture("3" + GUID[1:], device=73)], 2: [old],
        }.get(offset, [])

        def detail(url, **kwargs):
            response = self.detail(url, **kwargs)
            if guid in url:
                response.json.return_value.update(imageUrl=f"42/{guid}_1.JPG")
            return response

        self.client.session.get.side_effect = detail
        self.poll()
        self.assertEqual(self.cam["archive"]["pending"], 1)
        self.assertFalse(any(guid in call.args[0] for call in self.client.session.get.call_args_list))
        self.poll()
        self.assertEqual([c.args[0] for c in self.client.history_page.call_args_list], [1, 2])
        self.assertEqual(self.cam["archive"]["pending"], 0)
        self.assertEqual(self.cam["archive"]["unsupported_records"], 0)
        saved = json.loads(meta.read_text())
        self.assertEqual(saved["unsupported_fields"], [])
        self.assertIn("frame_3.jpg", saved["files"])
        self.assertNotIn("X-Amz-", meta.read_text())
        self.assertEqual(saved["first_seen"], STAMP)

    def test_waiting_transfer_does_not_spin_on_relative_detail(self):
        self.download.side_effect = lambda url, *args: None if "_2.JPG" in url else self.fetch(url, *args)
        self.poll()
        meta = Path(self.cam["latest_metadata_file"])
        before = meta.read_bytes()
        self.assertEqual(self.cam["archive"]["pending"], 1)
        self.client.capture_page = []
        self.cam["vendor_capture"] = {}
        self.client.session.get.reset_mock()
        self.download.reset_mock()
        self.poll()
        self.client.session.get.assert_not_called()
        self.download.assert_not_called()
        self.assertEqual(meta.read_bytes(), before)
        self.client.capture_page = [self.record]
        self.download.side_effect = self.fetch
        self.poll()
        self.assertEqual(self.download.call_count, 1)
        self.assertEqual(self.cam["archive"]["pending"], 0)

    def test_extra_order_page_repairs_waiting_photo_during_history_sleep(self):
        self.record["createdDateTime"] = "2001-01-01T00:00:00Z"
        self.download.side_effect = lambda url, *args: None if "_2.JPG" in url else self.fetch(url, *args)
        self.poll()
        meta = Path(self.cam["latest_metadata_file"])
        self.assertFalse((meta.parent / "frame_2.jpg").exists())
        # The regular history cursor is now asleep. A previously completed order
        # causes the separate video watcher to reacquire this same history page.
        self.cam["vendor_capture"] = {}
        self.client.capture_page = [dict(capture("2" + GUID[1:]), createdDateTime="2001-01-02T00:00:00Z")]
        self.client.history_page.reset_mock()
        self.client.history_page.return_value = [self.record]
        self.state.write_text(json.dumps({"watch": [
            {"deviceId": "42", "imageGuid": GUID, "status": "Completed", "avi": True}
        ]}))
        self.download.side_effect = self.fetch
        self.poll()
        self.client.history_page.assert_called_once_with(1, archive.PAGE)
        self.assertEqual((meta.parent / "frame_2.jpg").read_bytes(), self.frames[1])
        self.assertEqual(self.cam["archive"]["pending"], 0)

    def test_busy_video_page_gets_extra_budget_without_stalling_scan(self):
        self.record["createdDateTime"] = "2001-01-01T00:00:00Z"
        self.client.history_page.side_effect = lambda offset, limit: (
            [capture("2" + GUID[1:])] if offset == 1 else []
        )

        def busy(*args, archive):
            archive.video_retry = True

        with patch.object(archive, "sync_videos", side_effect=busy), \
                patch.object(archive.time, "time", return_value=10000) as clock:
            self.poll()
            self.poll()
            clock.return_value += 3601
            self.poll()
            self.poll()
        self.assertEqual([call.args[0] for call in self.client.history_page.call_args_list],
                         [1, 1, 1, 2])

    def test_signed_avi_appears_in_archive_and_is_never_downloaded_as_an_image(self):
        now = datetime.now(timezone.utc)
        asset = "hq/99999999-2222-3333-4444-555555555555.AVI"
        signed = (
            BASE + asset + SIG + "&X-Amz-Algorithm=AWS4-HMAC-SHA256"
            f"&X-Amz-Credential=TEST/{now:%Y%m%d}/us-east-1/s3/aws4_request"
            f"&X-Amz-Date={now:%Y%m%dT%H%M%SZ}&X-Amz-Expires=600"
            "&X-Amz-Security-Token=example&X-Amz-SignedHeaders=host"
        )
        self.record.update(hqPhotoStatus="Completed", hqImageUrls=[signed])

        def detail(url, **kwargs):
            result = self.detail(url, **kwargs)
            result.json.return_value.update(type="AnimatedThumbnails", hqPhotoStatus="Completed",
                                             hqImageUrl="42/" + asset)
            return result

        self.client.session.get.side_effect = detail
        data = b"RIFF" + (24).to_bytes(4, "little") + b"AVI LIST" + bytes(16)
        response = MagicMock(status_code=200, headers={
            "Content-Length": str(len(data)), "Content-Type": "video/x-msvideo"
        })
        response.__enter__.return_value = response
        response.iter_content.return_value = [data]
        with patch.object(http, "Session") as session:
            anonymous = session.return_value.__enter__.return_value
            anonymous.get.return_value = response
            self.poll()
            self.poll()
            anonymous.get.assert_called_once()
            self.assertEqual(anonymous.get.call_args.args[0], signed)
            self.assertFalse(anonymous.get.call_args.kwargs["allow_redirects"])
        self.assertFalse(any(".AVI" in c.args[0] for c in self.download.call_args_list))
        meta = Path(self.cam["latest_metadata_file"])
        self.assertEqual((meta.parent / "video.avi").read_bytes(), data)
        self.assertIn(str(meta.parent / "video.avi"), self.cam["latest_local_files"])
        self.assertIn("video.avi", json.loads(meta.read_text())["files"])
        self.assertNotIn("X-Amz-", meta.read_text())
        self.assertNotIn("X-Amz-", self.state.read_text())
        self.assertEqual(self.cam["archive"]["videos"], 1)
        self.assertEqual(self.cam["archive"]["unsupported_records"], 0)
        self.assertTrue(self.cam["latest_preferred_file"].endswith("preview.gif"))

    def test_jpeg_disguised_as_png(self):
        self.download.side_effect = lambda *args: self.frames[0]
        self.poll()
        self.poll()
        doc = json.loads(Path(self.cam["latest_metadata_file"]).read_text())
        self.assertIn("thumbnail_1.jpg", doc["files"])
        self.assertNotIn("thumbnail_1.png", doc["expected"])
        self.assertEqual(doc["missing"], [])
        self.assertEqual(self.download.call_count, 6)
        self.assertEqual(self.cam["archive"]["pending"], 0)

    def test_disk_guard(self):
        with patch.object(archive.shutil, "disk_usage", return_value=MagicMock(free=0)):
            with self.assertRaises(OSError):
                self.poll()
        self.download.assert_not_called()
