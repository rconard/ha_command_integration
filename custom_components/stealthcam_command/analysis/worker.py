"""One independent background worker per opted-in camera account."""

import asyncio
import logging
import sqlite3
import time
from datetime import timedelta

from homeassistant.core import callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from ..const import CONF_GEMINI_API_KEY
from . import gemini, ledger, media
from .authorization import conflict, destination
from .observation import event_type, extract, parse
from .usage import accounting

_LOGGER = logging.getLogger(__name__)


class Worker:
    def __init__(self, hass, coordinator):
        self.hass = hass
        self.coord = coordinator
        self.entry = coordinator.entry
        self.options = self.entry.options["analysis"]
        self.path = coordinator.video_state.with_suffix(".sqlite3")
        self.root = coordinator.cache_dir
        self.io = hass.async_add_executor_job
        self.events = {}
        self.listeners = set()
        self.values = {}
        self.status = "starting"
        self._active = False
        self._running = None
        self._last = None
        self._cleaned = False
        self._unsaved = None
        self._published_status = None

    @callback
    def start(self):
        self._active = True
        self._timer = async_track_time_interval(self.hass, self.wake, timedelta(seconds=30))
        self._unsub = self.coord.async_add_listener(self.wake)
        self.wake()

    async def stop(self):
        self._active = False
        self._timer()
        self._unsub()
        if self._running:
            await asyncio.shield(self._running)

    @callback
    def wake(self, _now=None):
        if self._active and (not self._running or self._running.done()):
            self._running = self.entry.async_create_background_task(
                self.hass, self._run(), "Trail camera analysis"
            )

    def _notify(self):
        if self._active:
            self._published_status = self.status
            for notify in tuple(self.listeners):
                notify()

    def binding(self):
        if (
            not self._active
            or self.entry.options.get("analysis") != self.options
            or self.entry.disabled_by is not None
        ):
            self.status = "disabled"
            return None
        if self.options["zone"] != self.hass.config.time_zone:
            self.status = "timezone_changed"
            return None
        reason = conflict(self.hass, self.entry.entry_id, self.options["cameras"])
        if reason:
            self.status = reason
            return None
        binding = destination(self.entry)
        if not binding or binding != self.options.get("destination"):
            self.status = "check_key"
            return None
        # The coordinator retains its previous data when a refresh fails.
        # Never authorize an upload solely from that cached device list.
        last_sync = self.coord.last_sync
        interval = self.coord.update_interval or timedelta(minutes=5)
        if (
            self.coord.last_update_success is not True
            or not last_sync
            or not last_sync.tzinfo
            or not 0
            <= dt_util.now().timestamp() - last_sync.timestamp()
            <= max(600, 2 * interval.total_seconds())
        ):
            self.status = "camera_unavailable"
            return None
        return binding

    async def _run(self):
        try:
            if not self.root:
                self.status = "media_unavailable"
                return
            if not self._cleaned:
                await self.io(ledger.recover, self.path, self.options["ledger"])
                self._cleaned = True
            await self._flush()
            # Yield to normal polling and unload between bounded batches.
            for _ in range(3):
                if not self.binding():
                    break
                devices = tuple(
                    device for device in self.options["cameras"].values() if self.camera(device)
                )
                job, reason = await self.io(
                    ledger.next_job, self.path, self.options, dt_util.now(), self._last, devices
                )
                if not self.binding():
                    break
                if not job:
                    missing = len(devices) < len(self.options["cameras"])
                    self.status = reason or ("camera_unavailable" if missing else "idle")
                    break
                self._last = job["device"]
                if not await self._one(job):
                    break
        except Exception as err:  # noqa: BLE001 - isolate the optional worker from HA polling
            self.status = "processing_error"
            _LOGGER.warning("Capture analysis paused (%s)", type(err).__name__)
        finally:
            previous = self.values
            try:
                self.values = await self.io(
                    ledger.snapshot, self.path, self.options, dt_util.now(), previous
                )
                if self.status == "idle" and self.values["save_conflicts"]:
                    self.status = "save_conflict"
            except (OSError, ValueError, sqlite3.Error):
                self.status = "ledger_error"
                self.values = {}
            if self.values is not previous or self._published_status != self.status:
                self._notify()

    def camera(self, device):
        for pdi, cam in (self.coord.data or {}).items():
            if self.options["cameras"].get(str(pdi)) == device and str(cam.get("id")) == device:
                return cam
        return None

    async def _one(self, job):
        camera = self.camera(job["device"])
        if not camera:
            self.status = "camera_unavailable"
            return False
        binding = self.binding()
        if not binding:
            return False
        try:
            prepared = await self.io(
                media.prepare,
                self.root,
                job,
                self.options,
                camera["name"],
                getattr(self.coord, "media_alias", "local"),
            )
        except (ValueError, IndexError, KeyError, TypeError, AttributeError):
            await self.io(ledger.skip, self.path, job, "invalid")
            return True
        if not prepared:
            await self.io(ledger.skip, self.path, job, "existing")
            return True
        body, record = prepared
        await self.io(media.check_storage, self.path.parent)
        if self.binding() != binding:
            return False
        if not self.camera(job["device"]):
            self.status = "camera_unavailable"
            return False
        now = dt_util.now()
        record.update(
            started_at=now.isoformat(),
            billing_day=ledger.day_of(now),
            status="unknown",
            response=None,
        )
        recovery = dict(
            record, error="interrupted", completed_at=None, elapsed_ms=None, usage=accounting(None)
        )
        if not await self.io(
            ledger.reserve, self.path, job, self.options, now, record["request_id"], recovery
        ):
            return False
        start = time.monotonic()
        # Every outcome after reservation is terminal, even an ambiguous timeout.
        checked = dt_util.now()
        if (
            self.binding() != binding
            or not self.camera(job["device"])
            or checked.date() != now.date()
            or not all(
                0 <= checked.timestamp() - job[field] < ledger.DAY
                for field in ("captured", "first_seen")
            )
        ):
            record["error"] = "pre_dispatch_change"
        else:
            self.status = "analyzing"
            self._notify()
            try:
                async with asyncio.timeout(150):
                    response = await gemini.generate(
                        self.hass, self.entry.data[CONF_GEMINI_API_KEY], body
                    )
                record["response"] = response
                observation = parse(extract(response), job["frames"])
                record["status"] = "observed" if observation else "failed"
                if observation:
                    record["observation"] = observation
                else:
                    record["error"] = "invalid_observation"
            except gemini.GeminiError as err:
                record["error"] = err.code
                if err.code in ledger.PAUSE_ERRORS:
                    record["status"] = "failed"
            except Exception as err:  # noqa: BLE001 - never log provider exceptions verbatim
                record["error"] = type(err).__name__
        record.update(
            completed_at=dt_util.now().isoformat(),
            elapsed_ms=round((time.monotonic() - start) * 1000),
            usage=accounting(record["response"]),
        )
        self._unsaved = record
        await self._flush()
        reason = record.get("error")
        self.status = reason if reason in ledger.PAUSE_ERRORS else "idle"
        return self.status == "idle"

    async def _flush(self):
        if self._unsaved:
            await self.io(ledger.finish, self.path, self._unsaved, self.options)
            self._unsaved = None
        while pending := await self.io(
            ledger.pending_save, self.path, self.options["ledger"], dt_util.now()
        ):
            relative, record = pending
            try:
                created = await self.io(media.publish, self.root, relative, record)
            except (ValueError, FileExistsError, NotADirectoryError, IsADirectoryError):
                # Preserve the result and the conflicting file. A single invalid
                # folder must not hold up unrelated observations. Disk pressure
                # and other storage errors still stop further paid submissions.
                await self.io(ledger.defer_save, self.path, record["request_id"], dt_util.now())
                _LOGGER.warning(
                    "Capture analysis file conflict. Result retained in the local index"
                )
                continue
            # Mark before publishing to avoid duplicate alerts after a restart.
            if (
                not await self.io(ledger.saved, self.path, record["request_id"])
                or not created
                or not self._active
            ):
                continue
            capture = record["capture"]
            notify = self.events.get(capture["camera_id"])
            if notify and record.get("error") != "interrupted":
                observation = record.get("observation", {})
                notify(
                    event_type(observation),
                    {
                        **capture,
                        **observation,
                        "request_id": record["request_id"],
                        "status": record["status"],
                        "completed_at": record["completed_at"],
                        "elapsed_ms": record["elapsed_ms"],
                        "total_tokens": record["usage"]["total_tokens"],
                        "estimated_usd": record["usage"]["cost_usd"],
                    },
                )
