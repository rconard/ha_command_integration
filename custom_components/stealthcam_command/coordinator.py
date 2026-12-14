"""DataUpdateCoordinator for Stealth Cam Command."""
import datetime
import logging
from pathlib import Path

from .media import cache_media
from .videos import sync_videos
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .stealthcam_api.client import StealthCamClient, StealthCamAuthError, StealthCamAPIError
from .const import DOMAIN, CONF_EMAIL, CONF_PASSWORD, CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL

_LOGGER = logging.getLogger(__name__)


class StealthCamDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching Stealth Cam data from cloud."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize coordinator."""
        self.entry = entry
        email = entry.data[CONF_EMAIL]
        password = entry.data[CONF_PASSWORD]
        self.client = StealthCamClient(email=email, password=password)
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
        """Fetch data from Stealth Cam Command API."""
        try:
            data = await self.hass.async_add_executor_job(self.client.get_full_camera_data)
            self.last_sync = datetime.datetime.now(datetime.timezone.utc)
            if self.cache_dir:
                try:
                    await self.hass.async_add_executor_job(
                        cache_media, data, self.cache_dir, self.media_hosts
                    )
                except OSError:
                    _LOGGER.warning("Unable to save COMMAND media to the local media directory")
                try:
                    await self.hass.async_add_executor_job(
                        sync_videos, self.client, data, self.cache_dir, self.video_state
                    )
                except (OSError, ValueError, StealthCamAPIError, StealthCamAuthError):
                    _LOGGER.warning("COMMAND video tracking failed, will retry on next refresh")
            else:
                _LOGGER.warning("Local media directory unavailable, skipping COMMAND downloads")
            return data
        except (StealthCamAuthError, StealthCamAPIError) as err:
            raise UpdateFailed(f"Error communicating with Stealth Cam API: {err}") from err
