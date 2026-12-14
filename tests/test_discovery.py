"""Offline checks for camera discovery, enrollment and archive scheduling."""

import sqlite3
import sys
import unittest
from importlib import import_module
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

PACKAGE = ModuleType("offline_discovery")
PACKAGE.__path__ = [
    str(Path(__file__).resolve().parents[1] / "custom_components/stealthcam_command")
]


class CoordinatorEntity:
    def __init__(self, coordinator):
        self.coordinator = coordinator

    @property
    def available(self):
        return self.coordinator.last_update_success


class EventEntity:
    async def async_added_to_hass(self):
        pass

    def async_on_remove(self, unsubscribe):
        self.unsubscribe = unsubscribe


async def inline_executor(function, *args):
    """All imports and platform callbacks in this test complete inline."""
    return function(*args)


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        modules = {
            name: MagicMock()
            for name in (
                "requests",
                "homeassistant.core",
                "homeassistant.config_entries",
                "homeassistant.const",
                "homeassistant.exceptions",
                "homeassistant.components.camera",
                "homeassistant.components.event",
                "homeassistant.components.sensor",
                "homeassistant.helpers.entity",
                "homeassistant.helpers.entity_platform",
                "homeassistant.helpers.update_coordinator",
            )
        }
        modules[PACKAGE.__name__] = PACKAGE
        modules["homeassistant.core"].callback = lambda fn: fn
        modules["homeassistant.components.camera"].Camera = object
        modules["homeassistant.components.event"].EventEntity = EventEntity
        modules["homeassistant.components.sensor"].SensorEntity = object
        modules["homeassistant.helpers.update_coordinator"].CoordinatorEntity = CoordinatorEntity
        modules["homeassistant.helpers.update_coordinator"].DataUpdateCoordinator = object
        self.enterContext(patch.dict(sys.modules, modules))
        self.listeners = []
        self.unload = []
        self.entities = {}
        self.entry = SimpleNamespace(entry_id="account", async_on_unload=self.unload.append)
        self.worker = SimpleNamespace(options={"cameras": {"a": "42"}}, events={})
        self.coord = SimpleNamespace(
            entry=self.entry,
            data={},
            analysis=self.worker,
            last_update_success=True,
            async_add_listener=self.listen,
        )
        self.entry.runtime_data = self.coord

    def listen(self, callback):
        self.listeners.append(callback)
        return lambda: self.listeners.remove(callback)

    def register(self, entities):
        for entity in entities:
            self.assertNotIn(entity._attr_unique_id, self.entities)
            self.entities[entity._attr_unique_id] = entity

    def complete(self, coroutine):
        # The offline suite runs without sockets, including asyncio's wakeup pair.
        with self.assertRaises(StopIteration):
            coroutine.send(None)

    def start(self):
        hass = SimpleNamespace(async_add_executor_job=inline_executor)
        for name in ("camera", "sensor", "event"):
            platform = import_module("." + name, PACKAGE.__name__)
            self.complete(platform.async_setup_entry(hass, self.entry, self.register))

    def poll(self, **devices):
        self.coord.data = {
            pdi: {"id": device, "name": "Camera " + pdi, "capture_feed": {}}
            for pdi, device in devices.items()
        }
        for discover in self.listeners:
            discover()

    def test_late_pair_registration_and_reappearance(self):
        self.start()
        self.assertIn("account_analysis_attempts", self.entities)
        self.coord.last_update_success = False
        self.poll(a=42)
        self.assertNotIn("account_a_camera", self.entities)
        self.coord.last_update_success = True
        self.poll(a=77, b=42)
        for pdi in ("a", "b"):
            for suffix in ("camera", "photo_36", "battery", "activity", "tag_activity"):
                self.assertIn(f"account_{pdi}_{suffix}", self.entities)
            self.assertNotIn(f"account_{pdi}_observation", self.entities)
            self.assertNotIn(f"account_{pdi}_analysis_last_person", self.entities)
        self.poll(a=42, b=23)
        self.assertIn("account_a_analysis_last_person", self.entities)
        self.assertIn("account_a_analysis_cost", self.entities)
        observation = self.entities["account_a_observation"]
        self.complete(observation.async_added_to_hass())
        self.assertEqual(self.worker.events, {"42": observation._receive})
        self.poll()
        self.assertFalse(self.entities["account_a_camera"].available)
        self.poll(a=42)
        self.assertTrue(self.entities["account_a_camera"].available)
        self.assertIs(self.entities["account_a_observation"], observation)
        observation.unsubscribe()
        for unsubscribe in self.unload:
            unsubscribe()
        self.assertFalse(self.listeners)
        self.assertFalse(self.worker.events)

    def test_camera_only_startup_and_later_addition(self):
        self.coord.analysis = None
        self.poll(a=42)
        self.start()
        self.assertIn("account_a_camera", self.entities)
        self.poll(a=42, b=71)
        self.assertIn("account_b_activity", self.entities)
        self.assertFalse(any("analysis" in key or "observation" in key for key in self.entities))


class ArchiveSchedulingTests(unittest.TestCase):
    def setUp(self):
        with patch.dict(sys.modules, {PACKAGE.__name__: PACKAGE, "requests": MagicMock()}):
            archive = import_module(".archive", PACKAGE.__name__)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.client = SimpleNamespace(capture_page=[])
        self.archive = archive.Archive(None, self.db, self.client, {"a": {"id": 42}}, workers=None)
        self.archive.process = MagicMock()

    def backlog(self, device):
        self.db.executemany(
            "INSERT INTO captures(device,guid,folder) VALUES(?,?,?)",
            ((device, str(i), "unused") for i in range(1300)),
        )

    def enqueue(self, n, attempted):
        guid = f"{n:08d}-2222-3333-4444-555555555555"
        key = ("42", guid)
        self.db.execute(
            "INSERT INTO captures(device,guid,folder,attempted) VALUES(?,?,?,?)",
            (*key, "unused", attempted),
        )
        self.archive.paths[key] = "unused"
        self.client.capture_page.append({"deviceId": 42, "imageGuid": guid})
        return key

    def run_batch(self):
        self.archive.run(float("inf"))
        return [call.args[0] for call in self.archive.process.call_args_list]

    def test_inactive_camera_cannot_block_retries(self):
        self.backlog("71")
        retry = self.enqueue(1, attempted=1)
        self.assertEqual(self.run_batch(), [retry])
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) FROM captures WHERE device='71' AND pending=1"
            ).fetchone()[0],
            1300,
        )

    def test_fresh_feed_wins_over_history_without_repeating_failed_transfers(self):
        self.backlog("42")
        retry = self.enqueue(1, attempted=1)
        fresh = self.enqueue(2, attempted=0)
        result = self.run_batch()
        self.assertEqual(result[0], fresh)
        self.assertNotIn(retry, result)
        self.assertEqual(len(result), 60)
        self.assertEqual(len(set(result)), 60)
