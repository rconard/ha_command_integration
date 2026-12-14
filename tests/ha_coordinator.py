"""Integration-level compatibility checks using the Home Assistant coordinator."""

import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import yaml
from homeassistant.components.event.trigger import EVENT_RECEIVED_TRIGGER_SCHEMA
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.stealthcam_command.coordinator import (
    TrailCameraAPIError,
    TrailCameraAuthError,
    TrailCameraDataUpdateCoordinator,
)


class CameraAccount(unittest.IsolatedAsyncioTestCase):
    def test_documented_person_trigger(self):
        readme = Path(__file__).resolve().parents[1] / "readme.md"
        example = readme.read_text(encoding="utf-8").split("```yaml\n", 1)[1].split("```", 1)[0]
        config = yaml.safe_load(example)
        (trigger,) = config["triggers"]
        self.assertEqual(trigger.pop("trigger"), "event.received")
        result = EVENT_RECEIVED_TRIGGER_SCHEMA(trigger)
        self.assertEqual(result["options"]["event_type"], ["person_detected"])

    def coordinator(self, dirs):
        entry = NS(
            entry_id="fixture",
            data={"email": "test@example.invalid", "password": "dummy"},
            options={},
            async_on_unload=Mock(),
        )
        hass = NS(
            config=NS(media_dirs=dirs, path=lambda s: s), async_add_executor_job=asyncio.to_thread
        )
        coord = TrailCameraDataUpdateCoordinator(hass, entry)
        self.addCleanup(coord.client.session.close)
        self.assertIs(coord.config_entry, entry)
        return coord

    async def test_archive_selection(self):
        for dirs, alias in (
            ({"local": "main", "shared": "second"}, "local"),
            ({"wildlife": "custom"}, "wildlife"),
            ({"shared": "one", "private": "two"}, None),
            ({}, None),
        ):
            with self.subTest(dirs=dirs):
                coord = self.coordinator(dirs)
                self.assertEqual(coord.media_alias, alias)
                self.assertEqual(
                    coord.cache_dir,
                    Path(dirs[alias]) / "stealthcam_command" / "fixture" if alias else None,
                )

    async def test_only_login_failure_initiates_reauth(self):
        coord = self.coordinator({})
        for error, outcome in (
            (TrailCameraAuthError, ConfigEntryAuthFailed),
            (TrailCameraAPIError, UpdateFailed),
        ):
            coord.client.get_full_camera_data = Mock(side_effect=error)
            with self.assertRaises(outcome):
                await coord._async_update_data()
            self.assertIsNone(coord.last_sync)
        coord.client.get_full_camera_data = Mock(return_value={"a": {}})
        with self.assertLogs(coord.logger, level="WARNING"):
            result = await coord._async_update_data()
        self.assertEqual(result["a"]["cache_status"], "media_unavailable")
        self.assertIsNotNone(coord.last_sync)
