"""Per-camera activity for automations, independent of moving photo slots."""

from homeassistant.components.event import EventEntity
from homeassistant.core import callback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import subscribe_cameras


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = entry.runtime_data
    subscribe_cameras(
        coordinator,
        async_add_entities,
        _activity_events,
        selected_factory=_observation_events,
    )


def _activity_events(coordinator, pdi, camera):
    yield CameraActivity(coordinator, pdi, camera)
    yield TagActivity(coordinator, pdi, camera)


def _observation_events(coordinator, pdi, camera):
    yield Observation(coordinator, pdi, camera)


class Observation(EventEntity):
    """One AI result on the matching camera, independent of vendor activity."""

    _attr_should_poll = False
    _attr_event_types = [
        "person_detected",
        "animal_detected",
        "uncertain",
        "no_subject",
        "analysis_failed",
    ]
    _attr_translation_key = "observation"
    _unrecorded_attributes = frozenset({"record", "preview"})

    def __init__(self, coordinator, pdi, camera):
        identifier = f"{coordinator.entry.entry_id}_{pdi}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, identifier)}, name=camera["name"])
        self._attr_unique_id = f"{identifier}_observation"
        self._attr_name = f"{camera['name']} AI Observation"
        self._worker = coordinator.analysis
        self._device = str(camera["id"])

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self._worker.events[self._device] = self._receive
        self.async_on_remove(lambda: self._worker.events.pop(self._device, None))

    @callback
    def _receive(self, kind, attrs):
        self._trigger_event(kind, attrs)
        self.async_write_ha_state()


class CameraActivity(CoordinatorEntity, EventEntity):
    """Publish each newly observed capture once within a bounded recent window."""

    _attr_event_types = ["photo", "video_preview", "video_saved"]
    _attr_icon = "mdi:camera-wireless"
    _unrecorded_attributes = frozenset({"local_file", "metadata_file", "preferred_file"})

    def __init__(self, coordinator, pdi, camera):
        super().__init__(coordinator)
        self.pdi = pdi
        identifier = f"{coordinator.entry.entry_id}_{pdi}"
        self._attr_unique_id = f"{identifier}_activity"
        self._attr_name = f"{camera['name']} Activity"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, identifier)}, name=camera["name"])
        self._seen = dict.fromkeys(camera["capture_feed"])
        self._last_poll = None

    @property
    def available(self):
        return super().available and self.pdi in self.coordinator.data

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self._handle_coordinator_update()

    @callback
    def _handle_coordinator_update(self):
        camera = self.coordinator.data.get(self.pdi)
        if not self.available or camera is self._last_poll:
            self.async_write_ha_state()
            return
        self._last_poll = camera
        feed = camera["capture_feed"]
        events = self._events(camera, feed)
        for kind, attrs in events:
            self._trigger_event(kind, attrs)
            self.async_write_ha_state()
        if not events:
            self.async_write_ha_state()

    def _events(self, camera, feed):
        events = []
        for guid, item in reversed(feed.items()):
            if guid not in self._seen:
                kind = "video_preview" if item["is_video"] else "photo"
                events.append((kind, dict(item, tag_lookup=camera["tag_lookup"])))
        # Retain the current page and a page of displaced IDs across brief gaps.
        self._seen = dict.fromkeys(list(dict.fromkeys([*feed, *self._seen]))[:1200])
        events.extend(("video_saved", item) for item in camera.get("saved_videos", []))
        return events


class TagActivity(CameraActivity):
    """One event per tagged capture or newly added labels, including delayed tags."""

    _attr_event_types = ["person_tagged", "tags_added"]
    _attr_icon = "mdi:tag-multiple-outline"

    def __init__(self, coordinator, pdi, camera):
        super().__init__(coordinator, pdi, camera)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{pdi}_tag_activity"
        self._attr_name = f"{camera['name']} Tag Activity"
        self._seen = {guid: self._labels(item) for guid, item in camera["capture_feed"].items()}

    @staticmethod
    def _labels(item):
        labels = {s.casefold() for s in item.get("tags", [])}
        if item.get("is_person"):
            labels.add("person")
        return labels

    def _events(self, camera, feed):
        events = []
        current = {}
        for guid, item in reversed(feed.items()):
            seen = self._seen.get(guid, set())
            labels = self._labels(item)
            current[guid] = seen | labels
            added = [s for s in item.get("tags", []) if s.casefold() not in seen]
            if added:
                kind = "person_tagged" if "person" in labels - seen else "tags_added"
                events.append((kind, dict(item, added_tags=added, tag_lookup=camera["tag_lookup"])))
        self._seen = {
            k: current[k] if k in current else self._seen[k]
            for k in list(dict.fromkeys([*feed, *self._seen]))[:1200]
        }
        return events
