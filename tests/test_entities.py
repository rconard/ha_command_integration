"""Exercise the platforms with a minimal coordinator and entity stand-ins."""
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1] / "custom_components/stealthcam_command"


class Coordinator:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.async_write_ha_state = MagicMock()
        self._trigger_event = MagicMock()

    @property
    def available(self):
        return self.coordinator.last_update_success

    async def async_added_to_hass(self):
        pass


def platform(name):
    modules = {key: MagicMock() for key in (
        "homeassistant.components.event", "homeassistant.components.sensor",
        "homeassistant.config_entries", "homeassistant.const", "homeassistant.core",
        "homeassistant.helpers.entity", "homeassistant.helpers.entity_platform",
        "homeassistant.helpers.update_coordinator", "offline.const", "offline.coordinator",
    )}
    modules["homeassistant.components.event"].EventEntity = object
    modules["homeassistant.components.sensor"].SensorEntity = object
    modules["homeassistant.helpers.update_coordinator"].CoordinatorEntity = Coordinator
    modules["homeassistant.core"].callback = lambda fn: fn
    spec = importlib.util.spec_from_file_location("offline." + name, ROOT / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(module)
    return module


class EntityTests(unittest.TestCase):
    def setUp(self):
        self.camera = dict(name="Test", capture_feed={"old": {}}, tag_lookup="ok")
        self.coord = SimpleNamespace(entry=SimpleNamespace(entry_id="entry"),
                                     last_update_success=True, data={"p": self.camera})

    def test_burst_restart_and_retries(self):
        entity = platform("event").CameraActivity(self.coord, "p", self.camera)
        entity._handle_coordinator_update()
        entity._trigger_event.assert_not_called()
        feed = {"b": {"guid": "b", "is_video": True},
                "a": {"guid": "a", "is_video": False}, "old": {}}
        self.coord.data["p"] = dict(self.camera, capture_feed=feed, saved_videos=[{"guid": "x"}])
        entity._handle_coordinator_update()
        entity._handle_coordinator_update()
        self.coord.data["p"] = dict(self.camera, capture_feed=feed)
        entity._handle_coordinator_update()
        self.assertEqual([(call.args[0], call.args[1]["guid"])
                          for call in entity._trigger_event.call_args_list],
                         [("photo", "a"), ("video_preview", "b"), ("video_saved", "x")])
        self.coord.data.clear()
        entity._handle_coordinator_update()
        self.assertFalse(entity.available)

    def test_tag_activity_handles_delayed_person_without_replaying(self):
        self.camera["capture_feed"] = {"old": {"tags": ["Fox"]}}
        entity = platform("event").TagActivity(self.coord, "p", self.camera)
        entity._handle_coordinator_update()
        entity._trigger_event.assert_not_called()
        for tags in (["Fox", "Human"], [], ["human", "Fox"], ["Human", "Fox", "Bird"]):
            feed = {"old": {"guid": "old", "tags": tags, "is_person": bool(tags)}}
            self.coord.data["p"] = dict(self.camera, capture_feed=feed)
            entity._handle_coordinator_update()
        self.assertEqual([(c.args[0], c.args[1]["added_tags"])
                          for c in entity._trigger_event.call_args_list],
                         [("person_tagged", ["Human"]), ("tags_added", ["Bird"])])

    def test_timestamp_units_and_missing_values(self):
        sensors = platform("sensor")
        check = sensors.TrailCameraLastCheckinSensor(self.coord, "Test", "p")
        capture = sensors.TrailCameraLastCaptureSensor(self.coord, "Test", "p")
        for ts in (1700000000, "1700000000000"):
            self.camera["last_sync_unix"] = ts
            self.assertEqual(check.native_value.timestamp(), 1700000000)
        self.camera["last_positive_hit"] = "2026-01-01T00:00:00-08:00"
        self.assertEqual(capture.native_value.utcoffset().total_seconds(), -28800)
        for value in (None, "invalid", "NaN", True):
            self.camera["last_sync_unix"] = value
            self.assertIsNone(check.native_value)
            self.assertIsNone(sensors._number(value))
        self.assertEqual(sensors._number("0"), 0)
