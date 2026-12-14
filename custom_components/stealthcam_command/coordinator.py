"""DataUpdateCoordinator for Trail Camera Monitor."""
import datetime
import logging
import sqlite3
from pathlib import Path

from .archive import sync_archive
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .camera_api.client import TrailCameraClient, TrailCameraAuthError, TrailCameraAPIError
from .const import DOMAIN, CONF_EMAIL, CONF_PASSWORD, CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL

_LOGGER = logging.getLogger(__name__)


class TrailCameraDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching trail camera data from cloud."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize coordinator."""
        self.entry = entry
        email = entry.data[CONF_EMAIL]
        password = entry.data[CONF_PASSWORD]
        self.client = TrailCameraClient(email=email, password=password)
        self.last_sync = None
        self.video_state = Path(hass.config.path(f"stealthcam_videos_{entry.entry_id}.json"))
        media_dir = hass.config.media_dirs.get("local")
        self.cache_dir = Path(media_dir) / "stealthcam_command" / entry.entry_id if media_dir else None
        self.media_hosts = frozenset()
        scan_interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=datetime.timedelta(seconds=scan_interval),
        )

    async def _async_update_data(self):
        """Fetch data from the camera service."""
        try:
            data = await self.hass.async_add_executor_job(self.client.get_full_camera_data)
            self.last_sync = datetime.datetime.now(datetime.timezone.utc)
            if self.cache_dir:
                try:
                    await self.hass.async_add_executor_job(
                        sync_archive, self.client, data, self.cache_dir, self.video_state
                    )
                except (OSError, ValueError, sqlite3.Error, TrailCameraAPIError, TrailCameraAuthError) as err:
                    for camera in data.values():
                        camera["cache_status"] = "error"
                    _LOGGER.warning("Archive update failed (%s), retrying next poll", type(err).__name__)
            else:
                _LOGGER.warning("Local media directory unavailable, skipping camera downloads")
            return data
        except (TrailCameraAuthError, TrailCameraAPIError) as err:
            raise UpdateFailed(f"Error communicating with trail camera API: {err}") from err
