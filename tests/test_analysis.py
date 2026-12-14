"""Regression tests for optional paid capture analysis. No real services."""

import base64
import hashlib
import json
import sqlite3
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from importlib import import_module
from io import BytesIO
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

import test_archive as fx
from PIL import Image

PACKAGE = ModuleType("offline_analysis")
PACKAGE.__path__ = fx.PACKAGE.__path__
modules = {"offline_analysis": PACKAGE, "requests": fx.http}
with patch.dict(sys.modules, modules):
    archive = import_module("offline_analysis.archive")
    ledger = import_module("offline_analysis.analysis.ledger")
    media = import_module("offline_analysis.analysis.media")
    observation = import_module("offline_analysis.analysis.observation")
    usage = import_module("offline_analysis.analysis.usage")
    modules.update({k: v for k, v in sys.modules.items() if k.startswith("offline_analysis.")})

NOW = datetime.fromisoformat(fx.STAMP) + timedelta(minutes=1)


class Analysis(unittest.TestCase):
    def setUp(self):
        self.fixture = fx.ArchiveTests()
        f = self.fixture
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.enterContext(patch.dict(sys.modules, modules))
        self.enterContext(patch.object(archive, "_download", f.download))
        clock = self.enterContext(patch.object(archive, "datetime", wraps=datetime))
        clock.now.return_value = NOW
        self.path = f.state.with_suffix(".sqlite3")
        self.root = f.root / "stealthcam_command" / "account"
        with closing(sqlite3.connect(self.path)) as db:
            archive.Archive(self.root, db, f.client, f.data, None)
        self.cfg = {
            "ledger": ledger.initialize(self.path),
            "since": NOW.timestamp() - 120,
            "cameras": {"pdi": "42"},
            "window": "a",
            "destination": {"key_id": "first"},
            "kinds": ["photos", "previews"],
            "region": "Example region",
            "regions": {},
            "limit": 200,
        }

    def poll(self):
        f = self.fixture
        archive.sync_archive(f.client, f.data, self.root, f.state, self.cfg)
        f.client.session.post.assert_not_called()
        return ledger.next_job(self.path, self.cfg, NOW, None)[0]

    def test_ready_without_other_metadata(self):
        f = self.fixture
        f.client.session.get.side_effect = fx.http.RequestException()
        self.assertEqual(self.poll()["frames"], 3)
        self.assertEqual(f.cam["archive"]["pending"], 1)
        self.assertEqual(self.poll()["guid"], fx.GUID)
        self.assertEqual(ledger.snapshot(self.path, self.cfg, NOW)["queued"], 1)

    def test_partial_then_complete_then_already_observed(self):
        f = self.fixture
        f.download.side_effect = lambda url, *a: None if "_2.JPG" in url else f.fetch(url, *a)
        self.assertIsNone(self.poll())
        f.download.side_effect = f.fetch
        job = self.poll()
        self.assertEqual(job["frames"], 3)
        folder = self.root / job["folder"]
        for name in ("gemini.json", "analysis.json"):
            (folder / name).write_text("{}")
            self.assertIsNone(media.prepare(self.root, job, self.cfg, "Private"))
            (folder / name).unlink()
        wire, record = media.prepare(self.root, job, self.cfg, "Private", "wildlife")
        relative = folder.relative_to(self.fixture.root).as_posix()
        self.assertEqual(
            record["capture"]["preview"],
            f"media-source://media_source/wildlife/{relative}/preview.gif",
        )
        self.assertEqual(record["capture"]["record"], relative + "/analysis.json")
        params = record["request"]["parameters"]
        payload = json.loads(wire)
        parts = payload["contents"][0]["parts"]
        self.assertEqual(len(parts), 4)
        self.assertIn("Example region", parts[0]["text"])
        self.assertEqual(params["contents"][0]["parts"], [parts[0]])
        self.assertEqual(payload["cacheControl"], {"mode": "OFF"})
        self.assertEqual(
            payload["generationConfig"]["responseFormat"]["text"]["mimeType"], "APPLICATION_JSON"
        )
        self.assertNotIn("inlineData", json.dumps(record))
        for index, part in enumerate(parts[1:], 1):
            image = part["inlineData"]
            self.assertEqual(image["mimeType"], "image/jpeg")
            data = base64.b64decode(image["data"], validate=True)
            source = folder / f"frame_{index}.jpg"
            self.assertEqual(data, media.clean_jpeg(source.read_bytes())[0])
            self.assertEqual(
                hashlib.sha256(data).hexdigest(),
                record["request"]["attachments"][index - 1]["sha256"],
            )
        for private in ("Private", fx.GUID, "Signature", "deviceId", "person_tagged"):
            self.assertNotIn(private, wire.decode())
        self.assertFalse(list(self.root.parent.parent.glob("trail_analysis_*")))

    def test_extract_only_complete_json_and_skip_thoughts(self):
        parts = [
            {"thought": True, "text": "internal"},
            {"text": '{"person":'},
            {"text": '"absent"}'},
        ]
        candidate = {"finishReason": "STOP", "content": {"parts": parts}}
        self.assertEqual(observation.extract({"candidates": [candidate]}), {"person": "absent"})
        for invalid in (
            None,
            [],
            [candidate, candidate],
            [dict(candidate, finishReason="MAX_TOKENS")],
            [{"finishReason": "STOP", "content": {"parts": [{"text": "no json"}]}}],
        ):
            self.assertIsNone(observation.extract({"candidates": invalid}))

    def test_still_and_expiry_exact_boundary(self):
        f = self.fixture
        photo = dict(f.record, type="CameraPhoto", imageUrls=[fx.BASE + fx.GUID + ".JPG" + fx.SIG])
        f.client.capture_page = [photo]
        f.cam["vendor_capture"] = photo
        job = self.poll()
        self.assertEqual(job["frames"], 1)
        at = NOW + timedelta(hours=23, minutes=59)
        self.assertFalse(ledger.reserve(self.path, job, self.cfg, at, "blocked"))
        self.assertEqual(ledger.next_job(self.path, self.cfg, at, None), (None, None))
        values = ledger.snapshot(self.path, self.cfg, at)
        self.assertEqual((values["expired"], values["attempts"]), (1, 0))

    def test_disabled_does_not_create_ledger(self):
        f = self.fixture
        other = f.state.with_name("plain.json")
        archive.sync_archive(f.client, f.data, self.root, other)
        with closing(sqlite3.connect(other.with_suffix(".sqlite3"))) as db:
            self.assertFalse(
                db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'ai_%'").fetchall()
            )

    def test_ledger_change_cannot_block_archive(self):
        self.cfg["ledger"] = "wrong"
        f = self.fixture
        with self.assertLogs(archive.__name__, level="WARNING"):
            archive.sync_archive(f.client, f.data, self.root, f.state, self.cfg)
        self.assertTrue(Path(f.cam["latest_preferred_file"]).is_file())
        with self.assertRaises(ValueError):
            ledger.next_job(self.path, self.cfg, NOW, None)

    def test_scopes(self):
        self.cfg["cameras"] = {}
        self.assertIsNone(self.poll())
        self.cfg["cameras"] = {"pdi": "42"}
        self.cfg["since"] = NOW.timestamp()
        with ledger.connect(self.path) as db:
            db.execute("UPDATE captures SET pending=1")
        self.assertIsNone(self.poll())

    def test_old_and_bad_timestamps(self):
        f = self.fixture
        for stamp in ("2020-01-01T01:00:00+00:00", fx.STAMP[:-6], None):
            f.record["createdDateTime"] = stamp
            f.cam["vendor_capture"]["createdDateTime"] = stamp
            self.assertIsNone(self.poll())

    def enroll(self, guid, captured=NOW, seen=NOW):
        doc = {
            "device_id": "42",
            "guid": guid,
            "latest": {
                "deviceId": 42,
                "imageGuid": guid,
                "createdDateTime": captured.isoformat(),
                "type": "CameraPhoto",
            },
            "first_seen": seen.isoformat(),
            "files": ["photo.jpg"],
        }
        with ledger.connect(self.path) as db:
            db.execute("INSERT INTO captures(device,guid,folder) VALUES('42',?,?)", (guid, guid))
            ledger.ready(db, self.cfg, ("42", guid), "pdi", doc)

    def test_discovery_age_limits_future_camera_clock(self):
        far_future = NOW + timedelta(days=30)
        self.enroll(fx.GUID, captured=far_future)
        self.assertEqual(ledger.snapshot(self.path, self.cfg, NOW)["queued"], 0)
        self.assertEqual(ledger.next_job(self.path, self.cfg, far_future, None), (None, None))

        # Slight clock skew must wait until both times are in the past, and
        # can't extend the original deadline in a long outage.
        ahead = NOW + timedelta(minutes=2)
        self.enroll("2" + fx.GUID[1:], captured=ahead)
        self.assertEqual(ledger.next_job(self.path, self.cfg, NOW, None), (None, None))
        job, _ = ledger.next_job(self.path, self.cfg, ahead, None)
        self.assertEqual(job["first_seen"], NOW.timestamp())
        self.assertFalse(ledger.reserve(self.path, job, self.cfg, NOW, "early"))
        deadline = NOW + timedelta(days=1)
        self.assertFalse(ledger.reserve(self.path, job, self.cfg, deadline, "late"))
        self.assertEqual(ledger.next_job(self.path, self.cfg, deadline, None), (None, None))
        values = ledger.snapshot(self.path, self.cfg, deadline)
        self.assertEqual((values["expired"], values["attempts"]), (1, 0))

    def test_missing_device_waits_without_blocking_other_work(self):
        self.enroll(fx.GUID)
        for devices, reason in (((), "camera_unavailable"), (("43",), None)):
            self.assertEqual(
                ledger.next_job(self.path, self.cfg, NOW, None, devices), (None, reason)
            )
        self.assertEqual(ledger.snapshot(self.path, self.cfg, NOW)["queued"], 1)
        job, _ = ledger.next_job(self.path, self.cfg, NOW, None, ("42",))
        self.assertEqual(job["guid"], fx.GUID)

    def reject_request(self, reason):
        self.enroll(fx.GUID)
        self.enroll("2" + fx.GUID[1:])
        job, _ = ledger.next_job(self.path, self.cfg, NOW, None)
        self.assertTrue(ledger.reserve(self.path, job, self.cfg, NOW, "first-request"))
        prepared, _ = ledger.next_job(self.path, self.cfg, NOW, None)
        record = {
            "request_id": "first-request",
            "status": "failed",
            "error": reason,
            "completed_at": (NOW + timedelta(seconds=20)).isoformat(),
            "usage": usage.accounting(None),
        }
        ledger.finish(self.path, record, self.cfg)
        ledger.saved(self.path, record["request_id"])
        ledger.recover(self.path, self.cfg["ledger"])
        self.assertEqual(ledger.next_job(self.path, self.cfg, NOW, None), (None, reason))
        self.assertFalse(ledger.reserve(self.path, prepared, self.cfg, NOW, "bypass"))
        values = ledger.snapshot(self.path, self.cfg, NOW)
        self.assertEqual((values["attempts"], values["failed"], values["queued"]), (1, 1, 1))
        return job, prepared

    def test_rate_limit_persists_for_an_hour_after_response(self):
        rejected, prepared = self.reject_request("rate_limited")
        until = NOW + timedelta(hours=1, seconds=20)
        before = until - timedelta(seconds=1)
        self.assertEqual(ledger.next_job(self.path, self.cfg, before, None), (None, "rate_limited"))
        self.assertFalse(ledger.reserve(self.path, rejected, self.cfg, until, "again"))
        self.assertTrue(ledger.reserve(self.path, prepared, self.cfg, until, "next"))

    def test_rejected_key_pauses_until_new_credential_generation(self):
        self.reject_request("invalid_key")
        after = NOW + timedelta(hours=5)
        self.assertEqual(ledger.next_job(self.path, self.cfg, after, None), (None, "invalid_key"))
        rotated = dict(self.cfg, destination={"key_id": "replacement"}, window="new")
        self.assertEqual(ledger.next_job(self.path, rotated, after, None), (None, None))
        self.assertEqual(ledger.snapshot(self.path, rotated, after)["attempts"], 1)

    def test_conflict_keeps_result_and_unblocks_next_save(self):
        self.enroll(fx.GUID)
        self.enroll("2" + fx.GUID[1:])
        for request in ("a", "b"):
            job, _ = ledger.next_job(self.path, self.cfg, NOW, None)
            self.assertTrue(ledger.reserve(self.path, job, self.cfg, NOW, request))
            ledger.finish(
                self.path,
                {"request_id": request, "status": "unknown", "usage": usage.accounting(None)},
            )
        token = self.cfg["ledger"]
        _, first = ledger.pending_save(self.path, token, NOW)
        ledger.defer_save(self.path, first["request_id"], NOW)
        _, second = ledger.pending_save(self.path, token, NOW)
        self.assertNotEqual(first["request_id"], second["request_id"])
        self.assertTrue(ledger.saved(self.path, second["request_id"]))
        self.assertIsNone(ledger.pending_save(self.path, token, NOW))
        before = ledger.snapshot(self.path, self.cfg, NOW)
        self.assertEqual(before["save_conflicts"], 1)
        later = NOW + timedelta(hours=1)
        self.assertEqual(ledger.pending_save(self.path, token, later)[1], first)
        self.assertTrue(ledger.saved(self.path, first["request_id"]))
        after = ledger.snapshot(self.path, self.cfg, later, before)
        self.assertEqual((after["attempts"], after["queued"], after["save_conflicts"]), (2, 0, 0))

    def test_reserve_200_concurrent_and_restart(self):
        a = self.poll()
        b = dict(a, guid="second")
        with ledger.connect(self.path) as db:
            db.executemany(
                "INSERT INTO ai_jobs(device,guid,day,request,status) VALUES('other',?,?,?,'observed')",
                [(str(n), NOW.date().isoformat(), str(n)) for n in range(199)],
            )
            db.execute(
                """INSERT INTO ai_jobs(device,guid,window,captured,first_seen,status)
                VALUES('42','second','a',?,?,'ready')""",
                (a["captured"], a["first_seen"]),
            )
        with ThreadPoolExecutor(2) as pool:
            results = list(
                pool.map(lambda j: ledger.reserve(self.path, j, self.cfg, NOW, j["guid"]), [a, b])
            )
        self.assertEqual(sum(results), 1)
        self.assertEqual(ledger.next_job(self.path, self.cfg, NOW, None)[1], "daily_limit")
        self.assertEqual(ledger.snapshot(self.path, self.cfg, NOW)["today"], 200)
        tomorrow = NOW + timedelta(hours=10)
        self.assertEqual(ledger.snapshot(self.path, self.cfg, tomorrow)["today"], 0)
        self.assertFalse(
            ledger.reserve(self.path, [a, b][results.index(True)], self.cfg, tomorrow, "again")
        )

    def test_response_journal_and_meter_restart(self):
        a = self.poll()
        self.assertTrue(ledger.reserve(self.path, a, self.cfg, NOW, "request"))
        self.assertFalse(ledger.reserve(self.path, a, self.cfg, NOW, "retry"))
        self.assertEqual(ledger.snapshot(self.path, self.cfg, NOW)["unmetered"], 1)
        response = {
            "data": {"person": "present"},
            "usageMetadata": {
                "promptTokenCount": 4356,
                "thoughtsTokenCount": 932,
                "candidatesTokenCount": 50,
                "totalTokenCount": 5338,
            },
        }
        result = {
            "request_id": "request",
            "usage": usage.accounting(response),
            "response": response,
            "observation": response["data"],
            "capture": {"capture_id": a["guid"]},
            "status": "observed",
        }
        ledger.finish(self.path, result)
        relative, record = ledger.pending_save(self.path, self.cfg["ledger"])
        self.assertTrue(media.publish(self.root, relative, record))
        self.assertFalse(media.publish(self.root, relative, record))
        self.assertTrue(ledger.saved(self.path, "request"))
        self.assertFalse(ledger.saved(self.path, "request"))
        self.assertIsNone(ledger.pending_save(self.path, self.cfg["ledger"]))
        self.assertIsNone(self.poll())
        values = ledger.snapshot(self.path, self.cfg, NOW)
        self.assertEqual(values["tokens"], result["usage"]["total_tokens"])
        self.assertEqual(values["cameras"]["42"]["cost"], values["cost_today"])
        self.assertEqual(values["unmetered"], 0)
        self.assertEqual(values["thinking_tokens"], 932)
        self.assertEqual(values["cameras"]["42"]["last_person"], a["captured"])

    def test_remove_exif_and_trailing_data(self):
        img = Image.new("RGB", (100, 80), "green")
        out = BytesIO()
        exif = Image.Exif()
        exif[270] = "sensitive"
        img.save(out, "JPEG", exif=exif)
        clean, size, mode = media.clean_jpeg(out.getvalue() + b"sensitive")
        self.assertNotIn(b"sensitive", clean)
        self.assertEqual((size, mode), ((100, 80), "color"))
        with self.assertRaises(ValueError):
            media.folder_for(self.root, "../../elsewhere", fx.GUID)

    def test_estimate_logged_residual(self):
        raw = {
            "promptTokenCount": 0,
            "cachedContentTokenCount": 0,
            "thoughtsTokenCount": 932,
            "candidatesTokenCount": 50,
            "totalTokenCount": 5338,
        }
        values = usage.accounting({"data": {}, "usageMetadata": raw})
        self.assertEqual(values["input_tokens"], 4356)
        self.assertTrue(values["input_inferred"])
        self.assertIsNone(values["image_tokens"])
        self.assertEqual(values["cost_usd"], 0.013899)
        self.assertEqual(values["total_tokens"], 5338)
        self.assertIsNone(usage.accounting(None)["total_tokens"])
        self.assertIsNone(usage.reported_usage(dict(raw, totalTokenCount=1)))
        local = usage.accounting({"data": {"text": "a" * 500}})
        self.assertEqual(local["source"], "unavailable")
        self.assertIsNone(local["total_tokens"])
        self.assertIsNone(local["cost_usd"])

    def test_categories_and_missing_fields(self):
        for p, a, event in [
            ("present", "present", "person_detected"),
            ("absent", "present", "animal_detected"),
            ("uncertain", "absent", "uncertain"),
            ("absent", "absent", "no_subject"),
        ]:
            obs = observation.parse(
                dict(
                    person=p,
                    animal=a,
                    animals=["Deer", "deer"],
                    summary="text",
                    human_description="test",
                    animal_description="test",
                    animal_frames=[1, 3],
                ),
                3,
            )
            self.assertEqual(observation.event_type(obs), event)
            self.assertEqual(obs.get("animals", []), ["deer"] if a == "present" else [])
            self.assertEqual("human_description" in obs, p == "present")
            self.assertEqual("summary" in obs, "present" in (a, p))
        self.assertIsNone(observation.parse({"person": "absent"}, 1))
        self.assertEqual(
            observation.event_type(observation.parse({"person": "present"}, 1)),
            "person_detected",
        )

    def test_rotation_and_retired_consent(self):
        first = self.poll()
        with ledger.connect(self.path) as db:
            for device in ("11", "22", "33"):
                db.execute(
                    "INSERT INTO captures(device,guid,folder) VALUES(?,?,?)",
                    (device, fx.GUID, "example"),
                )
                db.execute(
                    """INSERT INTO ai_jobs(device,guid,window,captured,first_seen,status)
                    VALUES(?,?,'a',?,?,'ready')""",
                    (device, fx.GUID, first["captured"], first["first_seen"]),
                )
        last = None
        for expected in ("11", "22", "33", "42", "11"):
            job, reason = ledger.next_job(self.path, self.cfg, NOW, last)
            self.assertIsNone(reason)
            last = job["device"]
            self.assertEqual(last, expected)
        self.cfg["window"] = "new"
        self.assertEqual(ledger.next_job(self.path, self.cfg, NOW, last), (None, None))
        self.assertEqual(ledger.snapshot(self.path, self.cfg, NOW)["queued"], 0)
        self.assertFalse(ledger.reserve(self.path, first, self.cfg, NOW, "stale"))

    def test_reported_usage_cache_and_modalities(self):
        raw = {
            "promptTokenCount": 3000,
            "cachedContentTokenCount": 500,
            "thoughtsTokenCount": 100,
            "candidatesTokenCount": 50,
            "totalTokenCount": 3150,
        }
        values = usage.accounting({"data": {}, "usageMetadata": raw})
        self.assertEqual(values["source"], "usageMetadata")
        detail = usage.reported_usage(
            dict(
                raw,
                promptTokensDetails=[
                    {"modality": "IMAGE", "tokenCount": 2300},
                    {"modality": "TEXT", "tokenCount": 700},
                ],
            )
        )
        self.assertEqual((detail["image_tokens"], detail["text_tokens"]), (2300, 700))
        self.assertEqual(values["thinking_tokens"], 100)
        self.assertFalse(values["input_inferred"])
        self.assertEqual(values["cost_nusd"], 2500 * 1500 + 500 * 75 + 150 * 7500)
        for invalid in (
            {"toolUsePromptTokenCount": 5},
            {"promptTokenCount": False},
            {"cachedContentTokenCount": 3001},
            {"totalTokenCount": 3000},
        ):
            self.assertIsNone(usage.reported_usage({**raw, **invalid}))

    def test_usage_refresh_tracks_activity_and_local_calendar(self):
        empty = ledger.snapshot(self.path, self.cfg, NOW)
        self.assertIs(empty, ledger.snapshot(self.path, self.cfg, NOW, empty))
        a = self.poll()
        current = ledger.snapshot(self.path, self.cfg, NOW, empty)
        self.assertEqual(current["queued"], 1)
        self.assertTrue(ledger.reserve(self.path, a, self.cfg, NOW, "request"))
        reserved = ledger.snapshot(self.path, self.cfg, NOW, current)
        self.assertEqual(reserved["remaining"], 199)
        midnight = (NOW + timedelta(days=1)).replace(hour=0, minute=0, second=0)
        after = ledger.snapshot(self.path, self.cfg, midnight, reserved)
        self.assertEqual(after["today"], 0)
        self.assertEqual(after["attempts"], 1)
        self.assertEqual(
            ledger.next_job(self.path, self.cfg, NOW - timedelta(days=1), None)[1], "clock_changed"
        )
