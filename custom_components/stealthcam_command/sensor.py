"""Sensor platform for Trail Camera Monitor integration."""
import datetime
from importlib import import_module
import math
from typing import Any, Dict, Optional

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfElectricPotential, UnitOfTemperature, UnitOfPressure
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import TrailCameraDataUpdateCoordinator, subscribe_cameras


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up all trail camera sensors based on a config entry."""
    coordinator: TrailCameraDataUpdateCoordinator = entry.runtime_data
    entities = [TrailCameraLastCloudSyncSensor(coordinator)]
    selected_factory = None
    if coordinator.analysis:
        analysis = await hass.async_add_executor_job(import_module, ".analysis.sensors", __package__)
        entities.extend(analysis.meters(coordinator))
        selected_factory = analysis.camera_meters
    async_add_entities(entities)
    subscribe_cameras(
        coordinator, async_add_entities, _camera_sensors, selected_factory=selected_factory
    )


def _camera_sensors(coordinator, pdi, data):
    entities = []
    name = data["name"]

    entities.append(TrailCameraBatterySensor(coordinator, name, pdi))
    for key, label, device_class, unit in (
        ("externalBatteryLevel", "External Battery", SensorDeviceClass.BATTERY, PERCENTAGE),
        ("batteryVolt", "Battery Voltage", SensorDeviceClass.VOLTAGE, UnitOfElectricPotential.VOLT),
        ("externalBatteryVolt", "External Battery Voltage", SensorDeviceClass.VOLTAGE, UnitOfElectricPotential.VOLT),
        ("rssi", "Raw RSSI", None, None),
        ("rawErrors", "Camera Error Code", None, None),
    ):
        entities.append(StatusSensor(coordinator, name, pdi, key, label, device_class, unit))
    entities.append(TrailCameraSignalSensor(coordinator, name, pdi))
    entities.append(TrailCameraSDFreeSensor(coordinator, name, pdi))
    entities.append(TrailCameraLastCheckinSensor(coordinator, name, pdi))
    entities.append(TrailCameraLastCaptureSensor(coordinator, name, pdi))
    entities.append(TrailCameraBuckDetectionsSensor(coordinator, name, pdi))
    entities.append(TrailCameraDoeDetectionsSensor(coordinator, name, pdi))
    entities.append(TrailCameraPersonCapturesSensor(coordinator, name, pdi))
    entities.append(TrailCameraPeakWindowSensor(coordinator, name, pdi))
    entities.append(TrailCameraLocationSensor(coordinator, name, pdi))

    # Weather data can appear only after a camera sends its first image.
    entities.extend([
        TrailCameraTemperatureSensor(coordinator, name, pdi),
        TrailCameraPressureSensor(coordinator, name, pdi),
        TrailCameraWindSensor(coordinator, name, pdi),
        TrailCameraMoonPhaseSensor(coordinator, name, pdi),
        CaptureCountSensor(coordinator, name, pdi, "captures_24h_count", "Captures Last 24 Hours"),
        CaptureCountSensor(coordinator, name, pdi, "video_24h_count", "Videos Last 24 Hours"),
        CaptureCountSensor(coordinator, name, pdi, "watched_videos", "Pending Video Downloads"),
    ])
    return entities


class TrailCameraBaseEntity(CoordinatorEntity):
    """Base entity for trail camera."""

    def __init__(
        self,
        coordinator: TrailCameraDataUpdateCoordinator,
        camera_name: str,
        pdi: str,
    ) -> None:
        """Initialize base entity."""
        super().__init__(coordinator)
        self.camera_name = camera_name
        self.pdi = pdi

    @property
    def available(self) -> bool:
        return super().available and self.pdi in self.coordinator.data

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


def _number(value):
    """Missing or invalid measurements must not trigger low-value alerts."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return number if math.isfinite(number) else None


class StatusSensor(TrailCameraBaseEntity, SensorEntity):
    """Expose individual vendor measurements without guessing RSSI units."""

    def __init__(self, coordinator, camera_name, pdi, key, label, device_class, unit):
        super().__init__(coordinator, camera_name, pdi)
        self.key = key
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{pdi}_{key}"
        self._attr_name = f"{camera_name} {label}"
        self._attr_device_class = device_class
        self._attr_native_unit_of_measurement = unit
        if unit:
            self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self):
        value = self.camera_data.get("vendor_status", {}).get(self.key)
        if self.key == "rawErrors":
            return value if isinstance(value, (str, int)) else None
        return _number(value)


class CaptureCountSensor(TrailCameraBaseEntity, SensorEntity):
    """Current rolling count, not a lifetime counter."""

    _attr_icon = "mdi:counter"

    def __init__(self, coordinator, camera_name, pdi, key, label):
        super().__init__(coordinator, camera_name, pdi)
        self.key = key
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{pdi}_{key}"
        self._attr_name = f"{camera_name} {label}"
        self._attr_native_unit_of_measurement = "videos" if "video" in key else "captures"

    @property
    def native_value(self):
        return self.camera_data.get(self.key)


class TrailCameraBatterySensor(TrailCameraBaseEntity, SensorEntity):
    """Battery percentage sensor."""
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE

    def __init__(self, coordinator, camera_name: str, pdi: str) -> None:
        super().__init__(coordinator, camera_name, pdi)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{pdi}_battery"
        self._attr_name = f"{camera_name} Battery"

    @property
    def native_value(self) -> Optional[int]:
        return _number(self.camera_data.get("battery_level"))

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        return {
            "battery_volt": self.camera_data.get("battery_volt"),
            "latitude": self.camera_data.get("latitude"),
            "longitude": self.camera_data.get("longitude"),
        }


class TrailCameraSignalSensor(TrailCameraBaseEntity, SensorEntity):
    """Cellular signal rating sensor."""
    _attr_icon = "mdi:signal-cellular-3"

    def __init__(self, coordinator, camera_name: str, pdi: str) -> None:
        super().__init__(coordinator, camera_name, pdi)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{pdi}_signal"
        self._attr_name = f"{camera_name} Cellular Signal"

    @property
    def native_value(self) -> Optional[str]:
        return self.camera_data.get("signal_strength")

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        return {
            "rssi": self.camera_data.get("rssi"),
            "carrier": self.camera_data.get("carrier"),
        }


class TrailCameraSDFreeSensor(TrailCameraBaseEntity, SensorEntity):
    """SD storage free space percentage sensor."""
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_icon = "mdi:sd"

    def __init__(self, coordinator, camera_name: str, pdi: str) -> None:
        super().__init__(coordinator, camera_name, pdi)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{pdi}_sd_free"
        self._attr_name = f"{camera_name} SD Free Space"

    @property
    def native_value(self) -> Optional[int]:
        return _number(self.camera_data.get("sd_card_free_space"))


class TrailCameraLastCheckinSensor(TrailCameraBaseEntity, SensorEntity):
    """Cellular check-in timestamp sensor."""
    _attr_icon = "mdi:cloud-check-outline"

    def __init__(self, coordinator, camera_name: str, pdi: str) -> None:
        super().__init__(coordinator, camera_name, pdi)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{pdi}_last_checkin"
        self._attr_name = f"{camera_name} Last Check-In"

    _attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def native_value(self):
        ts = _number(self.camera_data.get("last_sync_unix"))
        if ts is None or ts <= 0:
            return None
        try:
            return datetime.datetime.fromtimestamp(
                ts / 1000 if ts >= 100_000_000_000 else ts, tz=datetime.timezone.utc
            )
        except (ValueError, OverflowError, OSError):
            return None


class TrailCameraLastCaptureSensor(TrailCameraBaseEntity, SensorEntity):
    """Time of the most recent capture, regardless of tag."""
    _attr_icon = "mdi:camera-clock"

    def __init__(self, coordinator, camera_name: str, pdi: str) -> None:
        super().__init__(coordinator, camera_name, pdi)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{pdi}_last_hit"
        self._attr_name = f"{camera_name} Last Capture"

    _attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def native_value(self):
        try:
            dt = datetime.datetime.fromisoformat(self.camera_data.get("last_positive_hit"))
        except (ValueError, TypeError):
            return None
        return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        return {
            # Activity and tags in the available history
            "total_analyzed_captures": self.camera_data.get("total_analyzed_captures", 0),
            "buck_hits_count": self.camera_data.get("buck_hits_count", 0),
            "doe_hits_count": self.camera_data.get("doe_hits_count", 0),
            "person_hits_count": self.camera_data.get("person_hits_count", 0),
            "video_captures_count": self.camera_data.get("video_captures_count", 0),
            "raw_buck_photos_count": self.camera_data.get("raw_buck_photos_count", 0),
            "raw_doe_photos_count": self.camera_data.get("raw_doe_photos_count", 0),
            "human_activity_alert": self.camera_data.get("person_hits_count", 0) > 0,
            "morning_hits": self.camera_data.get("morning_hits", 0),
            "evening_hits": self.camera_data.get("evening_hits", 0),
            "night_hits": self.camera_data.get("night_hits", 0),
            "midday_hits": self.camera_data.get("midday_hits", 0),
            "peak_window": self.camera_data.get("peak_window", "Variable"),
            # 24-hour movement & species
            "captures_24h": self.camera_data.get("captures_24h_count", 0),
            "buck_hits_24h": self.camera_data.get("buck_hits_24h", 0),
            "doe_hits_24h": self.camera_data.get("doe_hits_24h", 0),
            "person_hits_24h": self.camera_data.get("person_hits_24h", 0),
            "video_24h": self.camera_data.get("video_24h_count", 0),
            "morning_24h": self.camera_data.get("morning_24h", 0),
            "evening_24h": self.camera_data.get("evening_24h", 0),
            "night_24h": self.camera_data.get("night_24h", 0),
            "midday_24h": self.camera_data.get("midday_24h", 0),
            "peak_window_24h": self.camera_data.get("peak_window_24h", "Variable"),
        }


class TrailCameraBuckDetectionsSensor(TrailCameraBaseEntity, SensorEntity):
    """Consecutive captures tagged as buck count as one detection."""
    _attr_icon = "mdi:deer"
    _attr_native_unit_of_measurement = "detections"

    def __init__(self, coordinator, camera_name: str, pdi: str) -> None:
        super().__init__(coordinator, camera_name, pdi)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{pdi}_buck_hits"
        self._attr_name = f"{camera_name} Buck Detections"

    @property
    def native_value(self) -> int:
        return self.camera_data.get("buck_hits_count", 0)

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        return {
            "buck_hits_24h": self.camera_data.get("buck_hits_24h", 0),
            "raw_buck_photos_count": self.camera_data.get("raw_buck_photos_count", 0),
            "deduplicated_consecutive": True,
        }


class TrailCameraDoeDetectionsSensor(TrailCameraBaseEntity, SensorEntity):
    """Consecutive captures tagged as doe count as one detection."""
    _attr_icon = "mdi:deer"
    _attr_native_unit_of_measurement = "detections"

    def __init__(self, coordinator, camera_name: str, pdi: str) -> None:
        super().__init__(coordinator, camera_name, pdi)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{pdi}_doe_hits"
        self._attr_name = f"{camera_name} Doe Detections"

    @property
    def native_value(self) -> int:
        return self.camera_data.get("doe_hits_count", 0)

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        return {
            "doe_hits_24h": self.camera_data.get("doe_hits_24h", 0),
            "raw_doe_photos_count": self.camera_data.get("raw_doe_photos_count", 0),
            "deduplicated_consecutive": True,
        }


class TrailCameraPersonCapturesSensor(TrailCameraBaseEntity, SensorEntity):
    """Number of captures tagged as containing a person."""
    _attr_icon = "mdi:account-outline"
    _attr_native_unit_of_measurement = "captures"

    def __init__(self, coordinator, camera_name: str, pdi: str) -> None:
        super().__init__(coordinator, camera_name, pdi)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{pdi}_person_hits"
        self._attr_name = f"{camera_name} Person-Tagged Captures"

    @property
    def native_value(self) -> int:
        return self.camera_data.get("person_hits_count", 0)


    @property
    def extra_state_attributes(self):
        return {
            "last_24_hours": self.camera_data.get("person_hits_24h"),
            "tag_lookup": self.camera_data.get("tag_lookup"),
        }


class TrailCameraPeakWindowSensor(TrailCameraBaseEntity, SensorEntity):
    """Peak movement window sensor."""
    _attr_icon = "mdi:chart-bell-curve"

    def __init__(self, coordinator, camera_name: str, pdi: str) -> None:
        super().__init__(coordinator, camera_name, pdi)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{pdi}_peak_window"
        self._attr_name = f"{camera_name} Peak Capture Window"

    @property
    def native_value(self) -> str:
        return self.camera_data.get("peak_window", "Variable")

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        return {
            "morning_count": self.camera_data.get("morning_hits", 0),
            "evening_count": self.camera_data.get("evening_hits", 0),
            "night_count": self.camera_data.get("night_hits", 0),
            "midday_count": self.camera_data.get("midday_hits", 0),
        }


class TrailCameraLocationSensor(TrailCameraBaseEntity, SensorEntity):
    """Camera GPS coordinates and heading sensor."""
    _attr_icon = "mdi:map-marker-outline"

    def __init__(self, coordinator, camera_name: str, pdi: str) -> None:
        super().__init__(coordinator, camera_name, pdi)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{pdi}_location"
        self._attr_name = f"{camera_name} Camera Location"

    @property
    def native_value(self) -> str:
        lat = self.camera_data.get("latitude")
        lon = self.camera_data.get("longitude")
        heading = self.camera_data.get("heading", "Unknown")
        lat, lon = _number(lat), _number(lon)
        if lat is not None and lon is not None:
            return f"{lat:.4f}, {lon:.4f} ({heading})"
        return "No GPS lock"

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        return {
            "latitude": self.camera_data.get("latitude"),
            "longitude": self.camera_data.get("longitude"),
            "heading": self.camera_data.get("heading"),
        }


class TrailCameraTemperatureSensor(TrailCameraBaseEntity, SensorEntity):
    """Field ambient temperature sensor."""
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT

    def __init__(self, coordinator, camera_name: str, pdi: str) -> None:
        super().__init__(coordinator, camera_name, pdi)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{pdi}_temperature"
        self._attr_name = f"{camera_name} Field Temperature"

    @property
    def native_value(self) -> Optional[float]:
        val = _number(self.camera_data.get("temperature"))
        return round(val, 1) if val is not None else None


class TrailCameraPressureSensor(TrailCameraBaseEntity, SensorEntity):
    """Barometric pressure sensor."""
    _attr_device_class = SensorDeviceClass.ATMOSPHERIC_PRESSURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPressure.INHG

    def __init__(self, coordinator, camera_name: str, pdi: str) -> None:
        super().__init__(coordinator, camera_name, pdi)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{pdi}_pressure"
        self._attr_name = f"{camera_name} Barometric Pressure"

    @property
    def native_value(self) -> Optional[float]:
        val = _number(self.camera_data.get("pressure"))
        return round(val, 2) if val is not None else None

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        return {
            "pressure_tendency": self.camera_data.get("pressure_tendency")
        }


class TrailCameraWindSensor(TrailCameraBaseEntity, SensorEntity):
    """Field wind speed and direction sensor."""
    _attr_icon = "mdi:weather-windy"

    def __init__(self, coordinator, camera_name: str, pdi: str) -> None:
        super().__init__(coordinator, camera_name, pdi)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{pdi}_wind"
        self._attr_name = f"{camera_name} Field Wind"

    @property
    def native_value(self) -> Optional[str]:
        spd = self.camera_data.get("wind_speed")
        direction = self.camera_data.get("wind_direction")
        if spd is not None:
            return f"{spd} mph ({direction}°)"
        return None


class TrailCameraMoonPhaseSensor(TrailCameraBaseEntity, SensorEntity):
    """Moon phase sensor."""
    _attr_icon = "mdi:moon-waning-crescent"

    def __init__(self, coordinator, camera_name: str, pdi: str) -> None:
        super().__init__(coordinator, camera_name, pdi)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{pdi}_moon_phase"
        self._attr_name = f"{camera_name} Moon Phase"

    @property
    def native_value(self) -> Optional[str]:
        return self.camera_data.get("moon_phase")


class TrailCameraLastCloudSyncSensor(CoordinatorEntity, SensorEntity):
    """Timestamp of last successful Home Assistant sync with the camera service."""

    _attr_icon = "mdi:sync"
    _attr_name = "Trail Camera Last Cloud Sync"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator):
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_last_cloud_sync"

    @property
    def native_value(self):
        return self.coordinator.last_sync

    @property
    def extra_state_attributes(self):
        cams = self.coordinator.data or {}
        return {
            "scan_interval_seconds": self.coordinator.update_interval.total_seconds(),
            "cameras_synced": len(cams),
            "total_photos_indexed": sum(len(c.get("recent_photos", [])) for c in cams.values()),
        }
