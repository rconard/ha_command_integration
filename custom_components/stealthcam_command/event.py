"""Per-camera activity for automations, independent of moving photo slots."""
from homeassistant.components.event import EventEntity
from homeassistant.core import callback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([
        CameraActivity(coordinator, pdi, camera)
        for pdi, camera in coordinator.data.items()
    ])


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
        events = []
        for guid, item in reversed(feed.items()):
            if guid not in self._seen:
                kind = "video_preview" if item["is_video"] else "photo"
                events.append((kind, dict(item, tag_lookup=camera["tag_lookup"])))
        # Retain the current page and a page of displaced IDs across brief gaps.
        self._seen = dict.fromkeys(list(dict.fromkeys([*feed, *self._seen]))[:1200])
        events.extend(("video_saved", item) for item in camera.get("saved_videos", []))
        for kind, attrs in events:
            self._trigger_event(kind, attrs)
            self.async_write_ha_state()
        if not events:
            self.async_write_ha_state()
