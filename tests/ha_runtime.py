"""Additional local contract tests. Requires Home Assistant Core.
The external HTTP transport is mocked. No account, live camera or network required.
"""

import asyncio
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.data_entry_flow import AbortFlow
from homeassistant.util import dt as dt_util
from PIL import Image

from custom_components import stealthcam_command as integration
from custom_components.stealthcam_command import config_flow
from custom_components.stealthcam_command.analysis import (
    gemini,
    ledger,
    sensors,
    worker,
)
from custom_components.stealthcam_command.config_flow import TrailCameraConfigFlow
from custom_components.stealthcam_command.event import Observation

TEST_KEY = "example-credential-abcdefghijklmnop"
LOGIN = {"email": "example@example.invalid", "password": "vendor-testing-password"}


def response_data(**fields):
    return {
        "responseId": "google-response",
        "modelVersion": "gemini-4-hydrogen",
        "candidates": [
            {"finishReason": "STOP", "content": {"parts": [{"text": json.dumps(fields)}]}}
        ],
        "usageMetadata": {
            "promptTokenCount": 2020,
            "cachedContentTokenCount": 0,
            "thoughtsTokenCount": 900,
            "candidatesTokenCount": 60,
            "totalTokenCount": 2980,
            "promptTokensDetails": [
                {"modality": "IMAGE", "tokenCount": 1100},
                {"modality": "TEXT", "tokenCount": 920},
            ],
        },
    }


class Runtime(unittest.IsolatedAsyncioTestCase):
    def options_flow(self):
        flow = TrailCameraConfigFlow.async_get_options_flow(self.entry)
        flow.hass = self.hass
        flow.handler = "account"
        flow.context = {}
        return flow

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.entry = NS(
            entry_id="account",
            disabled_by=None,
            options={"scan_interval": 300},
            data={**LOGIN, "gemini_api_key": TEST_KEY, "gemini_key_id": "first"},
        )
        self.cam = {"name": "Test camera", "id": 42}
        self.now = dt_util.now()
        self.coord = self.entry.runtime_data = NS(
            entry=self.entry,
            last_update_success=True,
            last_sync=self.now,
            update_interval=timedelta(minutes=5),
            cache_dir=base / "media" / "stealthcam_command" / "account",
            video_state=base / "archive.json",
            data={"pdi": self.cam},
        )
        self.coord.cache_dir.mkdir(parents=True)
        self.path = self.coord.video_state.with_suffix(".sqlite3")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE captures (device TEXT,guid TEXT,folder TEXT)")
        self.hass = NS(
            config=NS(time_zone="UTC"),
            data={},
            async_add_executor_job=asyncio.to_thread,
            config_entries=NS(async_entries=lambda domain: []),
        )
        self.real_generate = gemini.generate
        self.generate = self.enterContext(
            patch.object(gemini, "generate", side_effect=self.response)
        )
        self.flow = self.options_flow()
        self.enterContext(patch.object(dt_util, "now", return_value=self.now))
        form = await self.flow.async_step_init()
        self.assertFalse(form["data_schema"]({})["enabled"])
        form = await self.flow.async_step_init({"enabled": True})
        data = form["data_schema"](
            {
                "cameras": ["pdi"],
                "region": "Example",
                "limit": 200,
            }
        )
        confirm = await self.flow.async_step_select(data)
        self.assertEqual(confirm["step_id"], "confirm")
        self.assertFalse(confirm["data_schema"]({})["consent"])
        result = await self.flow.async_step_confirm({"consent": True})
        self.generate.assert_not_called()
        self.entry.options = result["data"]
        self.assertEqual(self.entry.options["scan_interval"], 300)
        self.entry.options["analysis"]["since"] = (self.now - timedelta(hours=1)).timestamp()
        self.w = worker.Worker(self.hass, self.coord)
        self.coord.analysis = self.w
        self.w._active = True
        self.obs = Observation(self.coord, "pdi", self.cam)
        self.obs.async_write_ha_state = Mock()
        self.w.events["42"] = self.obs._receive
        self.folder = self.add_capture("1")

    def add_capture(self, n):
        guid = n * 8 + "-2222-3333-4444-555555555555"
        relative = "test/2026/capture_" + guid
        folder = self.coord.cache_dir / relative
        folder.mkdir(parents=True)
        doc = {
            "guid": guid,
            "device_id": "42",
            "first_seen": self.now.isoformat(),
            "latest": {
                "deviceId": 42,
                "imageGuid": guid,
                "createdDateTime": self.now.isoformat(),
                "type": "CameraPhoto",
            },
            "files": ["photo.jpg"],
        }
        (folder / "metadata.json").write_text(json.dumps(doc))
        Image.new("RGB", (120, 100), "green").save(folder / "photo.jpg")
        with ledger.connect(self.path) as db:
            db.execute("INSERT INTO captures VALUES(?,?,?)", ("42", guid, relative))
            ledger.ready(db, self.entry.options["analysis"], ("42", guid), "pdi", doc)
        return folder

    async def response(self, hass, key, body):
        assert key == TEST_KEY
        assert "Example" in json.loads(body)["contents"][0]["parts"][0]["text"]
        assert TEST_KEY.encode() not in body
        return response_data(
            person="present",
            animal="absent",
            person_frames=[1],
            visibility="clear",
            other_motion="none",
            summary="One person.",
            human_description="Blue jacket.",
        )

    async def test_event_and_meters(self):
        await self.w._run()
        self.assertEqual(self.w.status, "idle")
        self.assertEqual(self.obs.state_attributes["event_type"], "person_detected")
        self.assertEqual(self.obs.state_attributes["person_frames"], [1])
        saved = (self.folder / "analysis.json").read_text()
        for secret in (TEST_KEY, *LOGIN.values(), "inlineData"):
            self.assertNotIn(secret, saved)
            self.assertNotIn(secret, json.dumps(self.entry.options))
            self.assertNotIn(secret, json.dumps(self.obs.state_attributes))
            self.assertNotIn(secret.encode(), self.path.read_bytes())
        self.assertEqual(json.loads(saved)["response"]["responseId"], "google-response")
        self.assertEqual(self.w.values["remaining"], 199)
        self.assertEqual(self.w.values["thinking_tokens"], 900)
        self.assertGreater(self.w.values["tokens"], 1120)
        entities = [
            *sensors.meters(self.coord),
            *sensors.camera_meters(self.coord, "pdi", self.cam),
        ]
        self.assertEqual(len({s.unique_id for s in entities}), len(entities))
        for s in entities:
            if s.key != "last_animal":
                self.assertIsNotNone(s.native_value)
                self.assertIsNotNone(s.state)
        await self.w._run()
        self.generate.assert_awaited_once()
        self.assertFalse(list(self.coord.cache_dir.parent.parent.glob("trail_analysis_*")))

    async def test_key_replaced_or_missing(self):
        self.entry.data["gemini_key_id"] = "replacement"
        await self.w._run()
        self.assertEqual(self.w.status, "check_key")
        self.entry.data["gemini_key_id"] = "first"
        self.entry.data.pop("gemini_api_key")
        await self.w._run()
        self.assertEqual(self.w.status, "check_key")
        self.generate.assert_not_called()
        no_key = await self.flow.async_step_init({"enabled": True})
        self.assertEqual(no_key["reason"], "missing_key")

    async def test_options_require_loaded_entry(self):
        del self.entry.runtime_data
        result = await self.flow.async_step_init({"enabled": True})
        self.assertEqual(result["reason"], "no_archive")
        self.generate.assert_not_called()

    async def test_regions_reject_credentials_before_confirmation(self):
        self.flow = self.options_flow()
        await self.flow.async_step_init({"enabled": True})
        data = {
            "cameras": ["pdi"],
            "kinds": ["photos"],
            "limit": 200,
            "overrides": True,
        }
        for secret in (TEST_KEY, *LOGIN.values(), "AIza" + "x" * 35):
            result = await self.flow.async_step_select({**data, "region": f"Near {secret}"})
            self.assertEqual(result["step_id"], "select")
            self.assertEqual(result["errors"]["base"], "invalid_region")
            self.assertNotIn(secret, repr(result))
            result = await self.flow.async_step_select({**data, "region": "Example"})
            self.assertEqual(result["step_id"], "regions")
            result = await self.flow.async_step_regions({"42": secret})
            self.assertEqual(result["errors"]["base"], "invalid_region")
            self.assertNotIn(secret, repr(result))
            self.assertNotIn(secret, repr(self.flow.selected))
        result = await self.flow.async_step_regions({"42": "Sample city"})
        self.assertIn("Sample city", result["description_placeholders"]["cameras"])
        self.generate.assert_not_called()

    async def test_saved_region_cannot_leak_credentials(self):
        cfg = self.entry.options["analysis"]
        for values in ({"region": TEST_KEY}, {"regions": {"42": LOGIN["password"]}}):
            with patch.dict(cfg, values):
                flow = self.options_flow()
                result = await flow.async_step_init({"enabled": True})
                self.assertEqual(result["reason"], "invalid_region")
                self.assertNotIn(TEST_KEY, repr(result))
                await self.w._run()
                self.assertEqual(self.w.status, "check_key")
                self.assertEqual(self.w.values["attempts"], 0)
                disabled = await flow.async_step_init({"enabled": False})
                self.assertNotIn("analysis", disabled["data"])
        self.generate.assert_not_called()
        self.assertFalse((self.folder / "analysis.json").exists())

    async def test_stale_or_missing_camera_stays_queued(self):
        self.coord.last_sync = self.now - timedelta(hours=1)
        await self.w._run()
        self.assertEqual(self.w.status, "camera_unavailable")
        self.coord.last_sync = self.now
        self.coord.last_update_success = False
        await self.w._run()
        self.assertEqual(self.w.status, "camera_unavailable")
        self.coord.last_update_success = True
        for data in ({}, {"pdi": {"name": "Replacement", "id": 43}}):
            self.coord.data = data
            await self.w._run()
            self.assertEqual(self.w.status, "camera_unavailable")
            self.assertEqual(self.w.values["queued"], 1)
            self.assertEqual(self.w.values["attempts"], 0)
        self.generate.assert_not_called()
        self.coord.data = {"pdi": self.cam}
        await self.w._run()
        self.generate.assert_awaited_once()
        self.assertEqual(self.w.status, "idle")

    async def test_capture_to_http_and_saved_response(self):
        self.generate.side_effect = self.real_generate
        session = Mock()
        reply = response_data(
            person="absent", animal="absent", visibility="clear", other_motion="water"
        )

        async def chunks(_size):
            yield json.dumps(reply).encode()

        session.request.return_value = NSContext(
            NS(status=200, content_type="application/json", content=NS(iter_chunked=chunks))
        )
        with patch.object(gemini, "async_create_clientsession", return_value=session):
            await self.w._run()
            await self.w._run()
        session.request.assert_called_once()
        args, kw = session.request.call_args
        self.assertEqual(args, ("POST", gemini.MODEL_URL + ":generateContent"))
        self.assertEqual(kw["headers"]["x-goog-api-key"], TEST_KEY)
        wire = json.loads(kw["data"])
        self.assertEqual(len(wire["contents"][0]["parts"]), 2)
        self.assertEqual(wire["contents"][0]["parts"][1]["inlineData"]["mimeType"], "image/jpeg")
        self.assertEqual(wire["cacheControl"], {"mode": "OFF"})
        self.assertNotIn(TEST_KEY.encode(), kw["data"])
        self.assertNotIn(LOGIN["password"].encode(), kw["data"])
        raw = (self.folder / "analysis.json").read_text()
        record = json.loads(raw)
        self.assertEqual(record["response"], reply)
        self.assertEqual(record["usage"]["total_tokens"], 2980)
        self.assertEqual(self.w.values["tokens"], 2980)
        self.assertEqual(self.obs.state_attributes["event_type"], "no_subject")
        self.assertNotIn(TEST_KEY, raw)
        self.assertNotIn("inlineData", raw)
        self.assertNotIn(TEST_KEY.encode(), self.path.read_bytes())
        self.assertEqual(self.w.values["attempts"], 1)

    async def test_quota_rejection_stops_batch(self):
        self.add_capture("2")
        self.generate.side_effect = gemini.GeminiError("rate_limited")
        await self.w._run()
        await self.w._run()
        self.assertEqual(self.w.status, "rate_limited")
        self.assertEqual(self.w.values["queued"], 1)
        restarted = worker.Worker(self.hass, self.coord)
        restarted._active = True
        await restarted._run()
        self.assertEqual(restarted.status, "rate_limited")
        self.generate.assert_awaited_once()

    async def test_unauthorized_pauses_other_work(self):
        self.add_capture("2")
        self.generate.side_effect = gemini.GeminiError("invalid_key")
        await self.w._run()
        await self.w._run()
        self.assertEqual(self.w.status, "invalid_key")
        self.assertEqual(self.w.values["queued"], 1)
        restarted = worker.Worker(self.hass, self.coord)
        restarted._active = True
        await restarted._run()
        self.assertEqual(restarted.status, "invalid_key")
        self.generate.assert_awaited_once()

    async def test_timeout_never_retried(self):
        self.generate.side_effect = TimeoutError()
        await self.w._run()
        await self.w._run()
        self.assertEqual(self.obs.state_attributes["event_type"], "analysis_failed")
        self.assertEqual(self.w.values["attempts"], 1)
        self.assertEqual(self.w.values["unmetered"], 1)
        self.assertEqual(self.w.values["tokens"], 0)
        self.generate.assert_awaited_once()

    async def test_revocation_and_legacy_conflict(self):
        observer = NS(data={"account": "different"}, disabled_by=None, state=NS(value="loaded"))
        self.hass.config_entries.async_entries = lambda domain: (
            [observer] if domain == "trail_observer" else []
        )
        await self.w._run()
        self.assertEqual(self.w.status, "legacy_active")
        observer.disabled_by = "user"
        await self.w._run()
        self.assertEqual(self.w.status, "legacy_active")
        observer.state.value = "not_loaded"
        self.assertIsNotNone(self.w.binding())
        self.entry.options = {}
        await self.w._run()
        self.assertEqual(self.w.status, "disabled")
        self.generate.assert_not_called()

    async def test_recover_interrupted_call_without_alert_or_charge(self):
        # Simulate process loss after committing a reservation, before the service returned.
        self.generate.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.w._run()
        restarted = worker.Worker(self.hass, self.coord)
        restarted._active = True
        restarted.events["42"] = Mock()
        await restarted._run()
        self.generate.assert_awaited_once()
        restarted.events["42"].assert_not_called()
        self.assertEqual(restarted.values["remaining"], 199)
        self.assertEqual(restarted.values["unmetered"], 1)
        record = json.loads((self.folder / "analysis.json").read_text())
        self.assertEqual((record["status"], record["error"]), ("unknown", "interrupted"))

    async def test_disabling_during_preparation_prevents_dispatch(self):
        original = worker.media.prepare

        def revoke(*args):
            result = original(*args)
            self.entry.options = {}
            return result

        with patch.object(worker.media, "prepare", side_effect=revoke):
            await self.w._run()
        self.generate.assert_not_called()
        self.assertEqual(self.w.values["attempts"], 0)
        self.assertFalse(list(self.coord.cache_dir.parent.parent.glob("trail_analysis_*")))

    async def test_failure_backoff(self):
        for n in "234":
            self.add_capture(n)
        self.generate.side_effect = TimeoutError()
        await self.w._run()
        await self.w._run()
        self.assertEqual(self.w.status, "failure_backoff")
        self.assertEqual(self.generate.await_count, 3)
        self.assertEqual(self.w.values["queued"], 1)
        self.coord.last_sync = self.now + timedelta(hours=1)
        with patch.object(dt_util, "now", return_value=self.coord.last_sync):
            await self.w._run()
        self.assertEqual(self.generate.await_count, 4)

    async def test_publication_conflict_isolated_from_other_captures(self):
        second = self.add_capture("2")
        publish = worker.media.publish

        def conflict(root, relative, record):
            if root / relative == self.folder:
                raise ValueError("conflicting file")
            return publish(root, relative, record)

        with (
            patch.object(worker.media, "publish", side_effect=conflict),
            self.assertLogs(worker.__name__, level="WARNING"),
        ):
            await self.w._run()
        self.assertEqual(self.w.status, "save_conflict")
        self.assertEqual(self.w.values["save_conflicts"], 1)
        self.assertTrue((second / "analysis.json").exists())
        await self.w._run()
        self.assertFalse((self.folder / "analysis.json").exists())
        self.coord.last_sync = self.now + timedelta(hours=1)
        with patch.object(dt_util, "now", return_value=self.coord.last_sync):
            await self.w._run()
        self.assertTrue((self.folder / "analysis.json").exists())
        self.assertEqual(self.w.values["save_conflicts"], 0)
        self.assertEqual(self.generate.await_count, 2)

    async def test_failed_local_save_retries_only_disk(self):
        with (
            patch.object(worker.media, "publish", side_effect=OSError("disk full")),
            self.assertLogs(worker.__name__, level="WARNING"),
        ):
            await self.w._run()
        self.obs.async_write_ha_state.assert_not_called()
        self.assertEqual(self.w.values["attempts"], 1)
        await self.w._run()
        self.obs.async_write_ha_state.assert_called_once()
        self.generate.assert_awaited_once()

    async def test_conflicting_account_and_timezone(self):
        other = NS(entry_id="other", options={"analysis": {"cameras": {"another": "42"}}})
        self.hass.config_entries.async_entries = lambda domain: (
            [other] if domain == "stealthcam_command" else []
        )
        await self.w._run()
        self.assertEqual(self.w.status, "duplicate_camera")
        self.hass.config.time_zone = "America/Los_Angeles"
        await self.w._run()
        self.assertEqual(self.w.status, "timezone_changed")
        self.generate.assert_not_called()

    async def test_entry_lifecycle_off_then_on(self):
        entry, coord, hass = self.entry, self.coord, self.hass
        entry.async_on_unload = Mock()
        entry.async_create_background_task = lambda h, target, name: asyncio.create_task(target)
        coord.client = Mock()
        coord.async_config_entry_first_refresh = AsyncMock()
        unsubscribe = Mock()
        coord.async_add_listener = Mock(return_value=unsubscribe)
        hass.config_entries.async_forward_entry_setups = AsyncMock()
        hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
        options = entry.options
        entry.options = {}
        del entry.runtime_data
        coord.analysis = None
        with (
            patch.object(integration, "TrailCameraDataUpdateCoordinator", return_value=coord),
            patch.object(worker, "async_track_time_interval") as timer,
        ):
            self.assertTrue(await integration.async_setup_entry(hass, entry))
            self.assertIs(entry.runtime_data, coord)
            self.assertIsNone(coord.analysis)
            timer.assert_not_called()
            self.assertTrue(await integration.async_unload_entry(hass, entry))
            entry.options = options
            self.assertTrue(await integration.async_setup_entry(hass, entry))
            current = coord.analysis
            running = current._running
            current.wake()
            self.assertIs(running, current._running)
            await running
            self.assertTrue(await integration.async_unload_entry(hass, entry))
            timer.return_value.assert_called_once()
            unsubscribe.assert_called_once()
            self.assertFalse(current._active)
            self.generate.assert_awaited_once()

    async def test_three_frame_preview_with_usage_metadata(self):
        doc = json.loads((self.folder / "metadata.json").read_text())
        doc["latest"]["type"] = "AnimatedThumbnails"
        doc["files"] = [f"frame_{i}.jpg" for i in (1, 2, 3)]
        for name in doc["files"]:
            (self.folder / name).write_bytes((self.folder / "photo.jpg").read_bytes())
        (self.folder / "metadata.json").write_text(json.dumps(doc))
        with ledger.connect(self.path) as db:
            db.execute("DELETE FROM ai_jobs")
            ledger.ready(db, self.entry.options["analysis"], ("42", doc["guid"]), "pdi", doc)

        async def preview(hass, key, body):
            self.assertEqual(len(json.loads(body)["contents"][0]["parts"]), 4)
            result = response_data(
                person="present",
                person_frames=[1],
                animal="present",
                animals=["dog"],
                animal_frames=[1, 3],
                animal_description="One dog.",
            )
            result["usageMetadata"] = {
                "promptTokenCount": 0,
                "cachedContentTokenCount": 0,
                "thoughtsTokenCount": 932,
                "candidatesTokenCount": 50,
                "totalTokenCount": 5338,
            }
            return result

        self.generate.side_effect = preview
        await self.w._run()
        self.generate.assert_awaited_once()
        self.obs.async_write_ha_state.assert_called_once()
        self.assertEqual(self.obs.state_attributes["event_type"], "person_detected")
        self.assertEqual(self.obs.state_attributes["animals"], ["dog"])
        self.assertEqual(self.obs.state_attributes["total_tokens"], 5338)
        self.assertEqual(self.w.values["cost"], 0.013899)
        self.assertEqual(self.w.values["input_tokens"], 4356)
        record = json.loads((self.folder / "analysis.json").read_text())
        self.assertEqual(record["response"]["usageMetadata"]["totalTokenCount"], 5338)
        self.assertTrue(record["usage"]["input_inferred"])

    async def test_storage_pressure_never_calls_provider(self):
        with (
            patch.object(worker.media, "check_storage", side_effect=[None, OSError("full")]),
            self.assertLogs(worker.__name__, level="WARNING"),
        ):
            await self.w._run()
        self.assertEqual(self.w.status, "processing_error")
        self.assertEqual(self.w.values["attempts"], 0)
        self.assertEqual(self.w.values["queued"], 1)
        self.generate.assert_not_called()
        self.assertFalse(list(self.coord.cache_dir.parent.parent.glob("trail_analysis_*")))

    async def test_missing_counts_stay_unknown(self):
        async def missing_usage(*args, **kwargs):
            result = await self.response(*args, **kwargs)
            result.pop("usageMetadata")
            return result

        self.generate.side_effect = missing_usage
        await self.w._run()
        self.assertEqual(self.w.values["unmetered"], 1)
        self.assertEqual(self.w.values["attempts"], 1)
        self.assertEqual(self.obs.state_attributes["event_type"], "person_detected")
        self.assertIsNone(self.obs.state_attributes["total_tokens"])
        self.assertIsNone(self.obs.state_attributes["estimated_usd"])
        for s in (*sensors.meters(self.coord), *sensors.camera_meters(self.coord, "pdi", self.cam)):
            if s.key in ("tokens", "cost", "input_tokens"):
                self.assertIsNone(s.native_value)


class CredentialsAndTransport(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.flow = TrailCameraConfigFlow()
        self.hass = self.flow.hass = NS(async_add_executor_job=asyncio.to_thread)
        self.flow.handler = "stealthcam_command"
        self.flow.context = {"source": "user"}
        self.flow.async_set_unique_id = AsyncMock()
        self.flow._abort_if_unique_id_configured = Mock()
        self.client = self.enterContext(patch.object(config_flow, "TrailCameraClient"))
        self.session = Mock()
        self.factory = self.enterContext(
            patch.object(gemini, "async_create_clientsession", return_value=self.session)
        )
        self.reply(
            {"name": "models/gemini-4-hydrogen", "supportedGenerationMethods": ["generateContent"]}
        )

    def reply(self, data, status=200):
        async def chunks(size):
            body = json.dumps(data).encode()
            for offset in range(0, len(body), size):
                yield body[offset : offset + size]

        response = NS(
            status=status, content_type="application/json", content=NS(iter_chunked=chunks)
        )
        self.session.request.return_value = NSContext(response)

    def reconfigure(self, entry):
        self.flow.context = {"source": "reconfigure"}
        self.flow._get_reconfigure_entry = Mock(return_value=entry)
        self.flow.async_update_reload_and_abort = Mock(return_value={"type": "abort"})

    async def test_user_activation_masks_key_and_checks_only_catalog(self):
        form = await self.flow.async_step_user()
        schema = form["data_schema"]
        for field in ("password", "gemini_api_key"):
            self.assertEqual(schema.schema[field].config["type"], "password")
        self.factory.assert_not_called()
        result = await self.flow.async_step_user(
            schema({**LOGIN, "gemini_api_key": " " + TEST_KEY + " "})
        )
        self.client.assert_called_once_with(**LOGIN)
        self.client.return_value.session.close.assert_called_once()
        self.assertEqual(result["data"]["gemini_api_key"], TEST_KEY)
        self.assertTrue(result["data"]["gemini_key_id"])
        self.assertNotIn(TEST_KEY, result["title"])
        self.assertFalse(result.get("options"))
        self.session.request.assert_called_once()
        args, kw = self.session.request.call_args
        self.assertEqual(
            args,
            ("GET", "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen"),
        )
        self.assertIsNone(kw["data"])
        self.assertEqual(kw["headers"]["x-goog-api-key"], TEST_KEY)
        self.assertFalse(kw["allow_redirects"])
        self.assertNotIn(LOGIN["password"], repr(kw))
        self.session.detach.assert_called_once()

    async def test_blank_or_omitted_key_is_camera_only(self):
        schema = (await self.flow.async_step_user())["data_schema"]
        for fields in (LOGIN, {**LOGIN, "gemini_api_key": "  "}):
            result = await self.flow.async_step_user(schema(fields))
            self.assertEqual(result["data"], LOGIN)
        self.factory.assert_not_called()

    async def test_reject_autofill_and_control_characters(self):
        for invalid in (LOGIN["password"], LOGIN["email"], TEST_KEY + "\r\nheader", "short"):
            result = await self.flow.async_step_user({**LOGIN, "gemini_api_key": invalid})
            self.assertEqual(result["errors"], {"gemini_api_key": "invalid_key"})
        for fields in (
            {"password": TEST_KEY, "gemini_api_key": TEST_KEY},
            {"email": TEST_KEY + "@example.invalid", "gemini_api_key": TEST_KEY},
            {"password": "AIza" + "x" * 35},
            {"email": TEST_KEY},
            {"gemini_api_key": "prefix-" + LOGIN["password"]},
        ):
            result = await self.flow.async_step_user({**LOGIN, **fields})
            self.assertTrue(result["errors"])
            self.assertNotIn(TEST_KEY, repr(result))
        self.flow.async_set_unique_id.assert_not_awaited()
        self.client.assert_not_called()
        self.factory.assert_not_called()

    def reauth(self):
        entry = NS(
            data={**LOGIN, "gemini_api_key": TEST_KEY, "gemini_key_id": "first"},
            unique_id=LOGIN["email"],
            entry_id="account",
            options={"analysis": {"window": "old"}, "analysis_ledger": "existing"},
        )
        self.flow.context = {"source": "reauth", "unique_id": entry.unique_id}
        self.flow._get_reauth_entry = Mock(return_value=entry)
        self.flow.async_update_reload_and_abort = Mock(return_value={"type": "abort"})
        return entry

    async def test_reauth_only_updates_bound_account_password(self):
        entry = self.reauth()
        form = await self.flow.async_step_reauth({"email": "other@example.invalid"})
        self.assertEqual(form["step_id"], "reauth_confirm")
        self.assertEqual(set(form["data_schema"].schema), {"password"})
        self.assertEqual(form["data_schema"].schema["password"].config["type"], "password")
        for secret in (TEST_KEY, LOGIN["password"]):
            self.assertNotIn(secret, repr(form))
        replacement = {"password": "replacement-password"}
        await self.flow.async_step_reauth_confirm(form["data_schema"](replacement))
        self.flow.async_set_unique_id.assert_awaited_once_with(LOGIN["email"])
        self.client.assert_called_once_with(email=LOGIN["email"], **replacement)
        self.client.return_value.session.close.assert_called_once()
        self.flow.async_update_reload_and_abort.assert_called_once_with(
            entry, data_updates=replacement
        )
        self.factory.assert_not_called()

    async def test_reauth_rejects_key_or_account_mixup(self):
        entry = self.reauth()
        result = await self.flow.async_step_reauth_confirm({"password": TEST_KEY})
        self.assertEqual(result["errors"], {"base": "invalid_auth"})
        self.assertNotIn(TEST_KEY, repr(result))
        entry.unique_id = "other@example.invalid"
        with self.assertRaises(AbortFlow) as abort:
            await self.flow.async_step_reauth_confirm({"password": "replacement-password"})
        self.assertEqual(abort.exception.reason, "wrong_account")
        self.client.assert_not_called()
        self.factory.assert_not_called()
        self.flow.async_update_reload_and_abort.assert_not_called()

    async def test_reauth_failures_remain_private(self):
        self.reauth()
        for err, expected in (
            (config_flow.TrailCameraAuthError(TEST_KEY), "invalid_auth"),
            (TimeoutError(TEST_KEY), "cannot_connect"),
        ):
            self.client.return_value.login.side_effect = err
            result = await self.flow.async_step_reauth_confirm({"password": "replacement"})
            self.assertEqual(result["errors"], {"base": expected})
            self.assertNotIn(TEST_KEY, repr(result))
        self.assertEqual(self.client.return_value.session.close.call_count, 2)
        self.flow.async_update_reload_and_abort.assert_not_called()
        self.factory.assert_not_called()

    async def test_failed_vendor_login_never_submits_key(self):
        self.client.return_value.login.side_effect = config_flow.TrailCameraAuthError("denied")
        result = await self.flow.async_step_user({**LOGIN, "gemini_api_key": TEST_KEY})
        self.assertEqual(result["errors"], {"base": "invalid_auth"})
        self.factory.assert_not_called()

    async def test_failed_key_check_is_private(self):
        self.reply({"message": TEST_KEY}, 403)
        result = await self.flow.async_step_user({**LOGIN, "gemini_api_key": TEST_KEY})
        self.assertEqual(result["errors"], {"gemini_api_key": "invalid_key"})
        self.assertNotIn(TEST_KEY, repr(result))
        self.assertNotIn(LOGIN["password"], repr(result))
        self.reply({"name": "models/mismatch", "supportedGenerationMethods": ["generateContent"]})
        result = await self.flow.async_step_user({**LOGIN, "gemini_api_key": TEST_KEY})
        self.assertEqual(result["errors"], {"gemini_api_key": "model_unavailable"})

    async def test_add_rotate_and_remove(self):
        entry = NS(data=LOGIN, options={"analysis_ledger": "existing", "scan_interval": 123})
        self.reconfigure(entry)
        first = await self.flow.async_step_reconfigure()
        self.assertNotIn("remove_key", first["data_schema"].schema)
        result = await self.flow.async_step_reconfigure({"gemini_api_key": LOGIN["password"]})
        self.assertEqual(result["errors"], {"gemini_api_key": "invalid_key"})
        self.factory.assert_not_called()
        await self.flow.async_step_reconfigure({"gemini_api_key": TEST_KEY})
        entry.data = self.flow.async_update_reload_and_abort.call_args.kwargs["data"]
        old_id = entry.data["gemini_key_id"]
        self.assertEqual(entry.data["password"], LOGIN["password"])
        entry.options["analysis"] = {"destination": {"key_id": old_id}}
        form = await self.flow.async_step_reconfigure()
        self.assertNotIn(TEST_KEY, repr(form))
        await self.flow.async_step_reconfigure(
            form["data_schema"]({"gemini_api_key": TEST_KEY + "-next"})
        )
        change = self.flow.async_update_reload_and_abort.call_args.kwargs
        self.assertNotEqual(change["data"]["gemini_key_id"], old_id)
        self.assertEqual(change["options"], {"analysis_ledger": "existing", "scan_interval": 123})
        self.assertNotIn(TEST_KEY, repr(change["options"]))
        entry.data = change["data"]
        self.session.request.reset_mock()
        for invalid in ({}, {"remove_key": True, "gemini_api_key": TEST_KEY}):
            failed = await self.flow.async_step_reconfigure(invalid)
            self.assertEqual(failed["errors"]["base"], "choose_key_action")
        await self.flow.async_step_reconfigure({"remove_key": True})
        removed = self.flow.async_update_reload_and_abort.call_args.kwargs
        self.assertEqual(removed["data"], LOGIN)
        self.assertEqual(removed["options"], change["options"])
        self.session.request.assert_not_called()

    async def test_single_direct_post_and_raw_response(self):
        data = response_data(person="absent", animal="absent")
        self.reply(data)
        response = await gemini.generate(self.hass, TEST_KEY, b'{"contents":[]}')
        self.assertEqual(response, data)
        self.session.request.assert_called_once()
        args, kw = self.session.request.call_args
        self.assertEqual(
            args,
            (
                "POST",
                "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen:generateContent",
            ),
        )
        self.assertFalse(kw["allow_redirects"])
        self.assertFalse(self.factory.call_args.kwargs["trust_env"])
        self.assertEqual(kw["headers"]["x-goog-api-key"], TEST_KEY)
        self.assertNotIn(TEST_KEY.encode(), kw["data"])
        self.session.detach.assert_called_once()

    async def test_no_retry_or_secret_in_transport_errors(self):
        for status in (200, 302, 400, 401, 403, 404, 429, 500):
            self.reply({"echo": TEST_KEY}, status)
            self.session.request.reset_mock()
            with self.assertRaises(gemini.GeminiError) as caught:
                await gemini.generate(self.hass, TEST_KEY, b"{}")
            self.assertNotIn(TEST_KEY, str(caught.exception))
            self.session.request.assert_called_once()
        self.reply({"body": "x" * 1_000_001})
        with self.assertRaisesRegex(gemini.GeminiError, "invalid_response"):
            await gemini.generate(self.hass, TEST_KEY, b"{}")


class NSContext:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, *args):
        pass
