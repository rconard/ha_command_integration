"""DataUpdateCoordinator for Trail Camera Monitor."""

import datetime
import logging
import sqlite3
from pathlib import Path

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .archive import sync_archive
from .camera_api.client import (
    TrailCameraAPIError,
    TrailCameraAuthError,
    TrailCameraClient,
)
from .const import (
    CONF_EMAIL,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


class TrailCameraDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching trail camera data from cloud."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize coordinator."""
        self.entry = entry
        self.analysis = None
        email = entry.data[CONF_EMAIL]
        password = entry.data[CONF_PASSWORD]
        self.client = TrailCameraClient(email=email, password=password)
        self.last_sync = None
        self.video_state = Path(hass.config.path(f"stealthcam_videos_{entry.entry_id}.json"))
        # Prefer the default. Never pick an arbitrary share among multiple mounts.
        directories = hass.config.media_dirs
        self.media_alias = (
            "local"
            if "local" in directories
            else (next(iter(directories)) if len(directories) == 1 else None)
        )
        media_dir = directories.get(self.media_alias)
        self.cache_dir = (
            Path(media_dir) / "stealthcam_command" / entry.entry_id if media_dir else None
        )
        self.media_hosts = frozenset()
        scan_interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)

        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=datetime.timedelta(seconds=scan_interval),
        )

    async def _async_update_data(self):
        """Fetch data from the camera service."""
        try:
            data = await self.hass.async_add_executor_job(self.client.get_full_camera_data)
            refreshed_at = datetime.datetime.now(datetime.timezone.utc)
            if self.cache_dir:
                try:
                    await self.hass.async_add_executor_job(
                        sync_archive,
                        self.client,
                        data,
                        self.cache_dir,
                        self.video_state,
                        self.entry.options.get("analysis"),
                    )
                except (OSError, ValueError, sqlite3.Error, TrailCameraAPIError) as err:
                    for camera in data.values():
                        camera["cache_status"] = "error"
                    _LOGGER.warning(
                        "Archive update failed (%s), retrying next poll", type(err).__name__
                    )
            else:
                _LOGGER.warning("Local media directory unavailable, skipping camera downloads")
                for camera in data.values():
                    camera["cache_status"] = "media_unavailable"
            self.last_sync = refreshed_at
            return data
        except TrailCameraAuthError as err:
            raise ConfigEntryAuthFailed("Camera service rejected the login") from err
        except TrailCameraAPIError as err:
            raise UpdateFailed(f"Error communicating with trail camera API: {err}") from err


@callback
def subscribe_cameras(coordinator, async_add_entities, factory, *, selected_factory=None):
    """Discover cameras on every successful update, retaining entities across gaps."""
    known = set()
    selected = set()

    @callback
    def discover():
        if not coordinator.last_update_success:
            return
        entities = []
        for pdi, camera in coordinator.data.items():
            if pdi not in known:
                entities.extend(factory(coordinator, pdi, camera))
                known.add(pdi)
            # A physical camera can reappear with a different account device ID.
            # Register its analysis entities only for the exact approved pair.
            if (
                selected_factory
                and coordinator.analysis
                and pdi not in selected
                and coordinator.analysis.options["cameras"].get(str(pdi)) == str(camera["id"])
            ):
                entities.extend(selected_factory(coordinator, pdi, camera))
                selected.add(pdi)
        if entities:
            async_add_entities(entities)

    discover()
    coordinator.entry.async_on_unload(coordinator.async_add_listener(discover))
