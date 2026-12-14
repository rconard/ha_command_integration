"""Camera platform for Trail Camera Monitor integration."""
from typing import Any, Dict, Optional
from homeassistant.components.camera import Camera
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import TrailCameraDataUpdateCoordinator
from .media import camera_still, select_still


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up trail camera camera entities based on a config entry."""
    coordinator: TrailCameraDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities = []

    for pdi, data in coordinator.data.items():
        name = data["name"]
        entities.append(TrailCameraLatestPhotoCamera(coordinator, name, pdi))
        for idx in range(36):
            entities.append(TrailCameraCapturePhotoCamera(coordinator, name, pdi, idx))

    async_add_entities(entities)


class TrailCameraLatestPhotoCamera(CoordinatorEntity, Camera):
    """Camera entity representing the latest photo captured by trail camera."""

    # Available in live state and templates without copying large records to history.
    _unrecorded_attributes = frozenset({
        "vendor_device", "vendor_status", "vendor_capture", "vendor_detail", "recent_photos",
        "buck_photos", "doe_photos", "person_photos", "local_files", "metadata_file", "preferred_file",
        "image_url", "thumbnail_url", "hd_image_url", "video_url", "frame_urls",
    })

    @property
    def available(self) -> bool:
        return super().available and self.pdi in self.coordinator.data

    def __init__(
        self,
        coordinator: TrailCameraDataUpdateCoordinator,
        camera_name: str,
        pdi: str,
    ) -> None:
        """Initialize camera entity."""
        CoordinatorEntity.__init__(self, coordinator)
        Camera.__init__(self)
        self.camera_name = camera_name
        self.pdi = pdi
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{pdi}_camera"
        self._attr_name = f"{camera_name} Trail Cam"

    _attr_icon = "mdi:cctv"

    @property
    def is_on(self) -> bool:
        """Return True if camera has images."""
        return bool(self.camera_data.get("latest_preferred_file") or select_still(self.camera_data, latest=True))

    @property
    def camera_data(self) -> Dict[str, Any]:
        """Get current camera data from coordinator."""
        return self.coordinator.data.get(self.pdi, {})

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self.coordinator.entry.entry_id}_{self.pdi}")},
            name=self.camera_name,
            manufacturer=self.camera_data.get("manufacturer"),
            model=self.camera_data.get("model"),
            sw_version=self.camera_data.get("firmware_version"),
        )

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        """Return extra state attributes."""
        return {
            "archive": self.camera_data.get("archive", {}),
            "metadata_file": self.camera_data.get("latest_metadata_file"),
            "preferred_file": self.camera_data.get("latest_preferred_file"),
            "cache_status": self.camera_data.get("cache_status", "unavailable"),
            "cached_stills": self.camera_data.get("cached_stills"),
            "cache_expected": self.camera_data.get("cache_expected"),
            "cache_unsupported": self.camera_data.get("cache_unsupported"),
            "available_tags": self.camera_data.get("available_tags", []),
            "tag_counts": self.camera_data.get("tag_counts", {}),
            "tags": self.camera_data.get("capture_feed", {}).get(
                self.camera_data.get("latest_image_guid"), {}
            ).get("tags", []),
            "tag_lookup": self.camera_data.get("tag_lookup"),
            "vendor_device": self.camera_data.get("vendor_device", {}),
            "vendor_status": self.camera_data.get("vendor_status", {}),
            "vendor_capture": self.camera_data.get("vendor_capture", {}),
            "vendor_tags": self.camera_data.get("vendor_tags", []),
            "watched_videos": self.camera_data.get("watched_videos", 0),
            "local_files": self.camera_data.get("latest_local_files", []),
            "image_url": self.camera_data.get("latest_image_url"),
            "thumbnail_url": self.camera_data.get("latest_thumb_url"),
            "image_guid": self.camera_data.get("latest_image_guid"),
            "guid": self.camera_data.get("latest_image_guid"),
            "temperature": self.camera_data.get("temperature"),
            "pressure": self.camera_data.get("pressure"),
            "pressure_tendency": self.camera_data.get("pressure_tendency"),
            "wind_speed": self.camera_data.get("wind_speed"),
            "wind_direction": self.camera_data.get("wind_direction"),
            "moon_phase": self.camera_data.get("moon_phase"),
            "latitude": self.camera_data.get("latitude"),
            "longitude": self.camera_data.get("longitude"),
            "heading": self.camera_data.get("heading"),
            "battery_level": self.camera_data.get("battery_level"),
            "signal": self.camera_data.get("signal_strength"),
            "last_positive_hit": self.camera_data.get("last_positive_hit"),
            "total_analyzed_captures": self.camera_data.get("total_analyzed_captures", 0),
            "buck_hits_count": self.camera_data.get("buck_hits_count", 0),
            "doe_hits_count": self.camera_data.get("doe_hits_count", 0),
            "person_hits_count": self.camera_data.get("person_hits_count", 0),
            "video_captures_count": self.camera_data.get("video_captures_count", 0),
            "video_24h_count": self.camera_data.get("video_24h_count", 0),
            "latest_buck_score": self.camera_data.get("latest_buck_score"),
            "buck_score": self.camera_data.get("latest_buck_score"),
            "is_hd": self.camera_data.get("latest_is_hd", False),
            "hd_image_url": self.camera_data.get("latest_hd_image_url"),
            "is_video": self.camera_data.get("latest_is_video", False),
            "media_type": self.camera_data.get("latest_media_type", "CameraPhoto"),
            "frame_count": self.camera_data.get("latest_frame_count", 1),
            "frame_urls": self.camera_data.get("latest_frame_urls", []),
            "video_url": self.camera_data.get("latest_video_url"),
            "peak_window": self.camera_data.get("peak_window", "Variable"),
            "recent_photos": self.camera_data.get("recent_photos", []),
            "buck_photos": self.camera_data.get("buck_photos", []),
            "doe_photos": self.camera_data.get("doe_photos", []),
            "person_photos": self.camera_data.get("person_photos", []),
        }

    def camera_image(
        self, width: Optional[int] = None, height: Optional[int] = None
    ) -> Optional[bytes]:
        data = camera_still(self.camera_data, self.coordinator.media_hosts, latest=True)
        self.content_type = "image/gif" if data and data.startswith(b"GIF8") else "image/jpeg"
        return data


class TrailCameraCapturePhotoCamera(CoordinatorEntity, Camera):
    """Camera entity representing a specific historical photo capture."""

    # Available in live state and templates without copying large records to history.
    _unrecorded_attributes = frozenset({
        "vendor_device", "vendor_status", "vendor_capture", "vendor_detail", "recent_photos",
        "buck_photos", "doe_photos", "person_photos", "local_files", "metadata_file", "preferred_file",
        "image_url", "thumbnail_url", "hd_image_url", "video_url", "frame_urls",
    })

    @property
    def available(self) -> bool:
        return super().available and self.pdi in self.coordinator.data

    def __init__(
        self,
        coordinator: TrailCameraDataUpdateCoordinator,
        camera_name: str,
        pdi: str,
        index: int,
    ) -> None:
        """Initialize capture photo camera entity."""
        CoordinatorEntity.__init__(self, coordinator)
        Camera.__init__(self)
        self.camera_name = camera_name
        self.pdi = pdi
        self.index = index
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{pdi}_photo_{index + 1}"
        self._attr_name = f"{camera_name} Photo {index + 1}"

    @property
    def is_on(self) -> bool:
        """Return True if photo capture exists."""
        return bool(self.photo_data.get("preferred_file") or select_still(self.photo_data))

    @property
    def photo_data(self) -> Dict[str, Any]:
        """Get photo capture data at specific index."""
        cam_data = self.coordinator.data.get(self.pdi, {})
        photos = cam_data.get("recent_photos", [])
        if self.index < len(photos):
            return photos[self.index]
        return {}

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self.coordinator.entry.entry_id}_{self.pdi}")},
            name=self.camera_name,
        )

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        """Return extra state attributes."""
        p = self.photo_data
        records = self.coordinator.data.get(self.pdi, {}).get("vendor_captures", [])
        guid = p.get("guid")
        tag = p.get("tag", "")
        is_buck = p.get("is_buck", (tag == "buck"))
        is_doe = p.get("is_doe", (tag == "doe"))
        is_person = p.get("is_person", (tag == "person"))
        return {
            "archive_missing": p.get("archive_missing", []),
            "archive_unsupported": p.get("archive_unsupported", []),
            "vendor_detail": self.coordinator.data.get(self.pdi, {}).get("archive_details", {}).get(guid, {}),
            "vendor_capture": records[self.index] if self.index < len(records) else {},
            "vendor_tags": p.get("vendor_tags", []),
            "metadata_file": p.get("metadata_file"),
            "preferred_file": p.get("preferred_file"),
            "local_files": p.get("local_files", []),
            "image_url": p.get("image_url"),
            "thumbnail_url": p.get("thumb_url"),
            "hd_image_url": p.get("hd_image_url"),
            "image_guid": guid,
            "guid": guid,
            "created_at": p.get("created_at"),
            "time_str": p.get("time_str", "Recent"),
            "tag": tag,
            "tags": p.get("tags", []),
            "recognition_status": p.get("recognition_status"),
            "is_buck": is_buck,
            "is_doe": is_doe,
            "is_person": is_person,
            "buck_score": p.get("buck_score"),
            "hq_video_status": p.get("hq_video_status"),
            "hq_photo_status": p.get("hq_photo_status"),
            "is_hd": p.get("is_hd", False),
            "is_video": p.get("is_video", False),
            "media_type": p.get("media_type", "CameraPhoto"),
            "frame_count": p.get("frame_count", 1),
            "frame_urls": p.get("frame_urls", []),
            "video_url": p.get("video_url"),
            "hour": p.get("hour", 0),
            "index": self.index + 1,
            "stand": self.camera_name,
        }

    def camera_image(
        self, width: Optional[int] = None, height: Optional[int] = None
    ) -> Optional[bytes]:
        data = camera_still(self.photo_data, self.coordinator.media_hosts)
        self.content_type = "image/gif" if data and data.startswith(b"GIF8") else "image/jpeg"
        return data
