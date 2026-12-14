"""The Trail Camera Monitor integration."""

from importlib import import_module

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .coordinator import TrailCameraDataUpdateCoordinator

type CameraEntry = ConfigEntry[TrailCameraDataUpdateCoordinator]

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.CAMERA, Platform.EVENT]


async def async_setup_entry(hass: HomeAssistant, entry: CameraEntry) -> bool:
    """Set up Trail Camera Monitor from a config entry."""
    coordinator = TrailCameraDataUpdateCoordinator(hass, entry)
    entry.async_on_unload(coordinator.client.session.close)
    await coordinator.async_config_entry_first_refresh()

    if entry.options.get("analysis"):
        worker = await hass.async_add_executor_job(import_module, ".analysis.worker", __package__)
        coordinator.analysis = worker.Worker(hass, coordinator)
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    if coordinator.analysis:
        coordinator.analysis.start()

    return True


async def async_unload_entry(hass: HomeAssistant, entry: CameraEntry) -> bool:
    """Unload a config entry."""
    worker = entry.runtime_data.analysis
    if worker:
        await worker.stop()
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unload_ok and worker:
        worker.start()
    return unload_ok
