"""Collect already fulfilled mobile orders. There is no ordering API here."""

from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import re
import shutil
import tempfile
import time

import requests

_LOGGER = logging.getLogger(__name__)
APP = "https://app.stealthcamcommand.com"
GUID = re.compile(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}", re.I)
WINDOW = timedelta(days=14)
# Allow for polling lag and orders made just before the deadline.
GRACE = timedelta(days=1)
MAX_BYTES = 128 * 1024 * 1024
PAGE = 600


def _identity(item):
    device = str(item.get("deviceId", ""))
    guid = item.get("imageGuid") or item.get("guid")
    if re.fullmatch(r"[0-9]{1,20}", device) and isinstance(guid, str) and GUID.fullmatch(guid):
        return device, guid.lower()
    return None


def _timestamp(item):
    try:
        dt = datetime.fromisoformat(item.get("createdDateTime") or item.get("uploadedTime"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _status(item):
    # Some capture records use the generic HQ photo field even for videos.
    video = item.get("hqVideoStatus")
    return video if video is not None else item.get("hqPhotoStatus")


def _video(item):
    if item.get("isVideo") is False or str(item.get("type")).lower() in ("photo", "cameraphoto"):
        return False
    return (item.get("isVideo") is True
            or str(item.get("type")).lower() in ("animatedthumbnails", "cameravideo", "video")
            or str(item.get("fileExtension")).upper() == "MP4"
            or str(item.get("fullFilename") or item.get("filename")).upper().endswith(("_V.JPG", ".MP4"))
            or bool(item.get("videoUrl") or item.get("hqVideoUrl")))


def _save_clip(response, path, deadline):
    """Keep only a complete, bounded MP4. Never publish a partial file."""
    if response.status_code != 200 or response.headers.get("Content-Encoding", "identity") != "identity":
        return False
    length = int(response.headers.get("Content-Length", 0))
    if length < 0 or length > MAX_BYTES:
        return False
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp:
            for chunk in response.iter_content(65536):
                if time.monotonic() >= deadline or tmp.tell() + len(chunk) > MAX_BYTES:
                    return False
                tmp.write(chunk)
            if length and tmp.tell() != length:
                return False
            tmp.seek(0)
            if tmp.read(8)[4:] != b"ftyp":
                return False
        Path(tmp.name).replace(path)
        return True
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _collect(client, device, guid, path, deadline):
    """Read fresh detail metadata first. Never probe the HD route for readiness."""
    client.ensure_auth()
    with client.session.get(
        f"{APP}/api/v3/file-manager/images/{guid}/{device}",
        timeout=(5, 10), allow_redirects=False,
    ) as response:
        if response.status_code != 200:
            return False
        detail = response.json()
    if not isinstance(detail, dict) or _identity(detail) != (device, guid):
        return False
    if _status(detail) in ("Cancelled", "Canceled", "Failed"):
        return True  # Terminal order, stop watching without downloading.
    if _status(detail) != "Completed" or not _video(detail):
        return False
    # A generic photo status alone cannot establish HD video availability.
    if detail.get("hqVideoStatus") is None:
        links = [detail.get("hqVideoUrl"), detail.get("hqImageUrl")]
        if isinstance(detail.get("hqImageUrls"), list):
            links.extend(detail["hqImageUrls"])
        pattern = re.compile(
            r"https://(?:cdn\.stealthcamcommand\.com|s3\.us-east-1\.amazonaws\.com/prod\.env\.sc)/"
            + device + "/" + re.escape(guid) + r"(?:_[a-z0-9_-]+)?\.mp4(?:\?[^#]*)?", re.I
        )
        if not any(isinstance(url, str) and pattern.fullmatch(url) for url in links):
            return False
    if time.monotonic() >= deadline or shutil.disk_usage(path.parent).free < MAX_BYTES + 256 * 1024 * 1024:
        return False

    # Only the existing file from the web viewer's HD Ready download control.
    # Never follow a redirect or forward the account token to another host.
    with client.session.get(
        f"{APP}/api/v2/file-proxy/image/{guid}/{device}/hd",
        headers={"Accept-Encoding": "identity"}, stream=True, timeout=(5, 15),
        allow_redirects=False,
    ) as response:
        return _save_clip(response, path, deadline)


def sync_videos(client, cameras, root, state_file, now=None, *, archive=None):
    """Poll the shared cloud feed and remember pending orders across restarts."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - WINDOW - GRACE
    directory = Path(root) / "videos"
    if Path(root).is_symlink() or directory.is_symlink():
        raise OSError("Invalid media directory")
    directory.mkdir(parents=True, exist_ok=True)
    state_file = Path(state_file)
    if state_file.is_symlink():
        raise OSError("Invalid tracking path")
    state = json.loads(state_file.read_text(encoding="utf8")) if state_file.exists() else {}
    devices = {str(c["id"]): c for c in cameras.values() if c.get("id") is not None}
    for camera in devices.values():
        camera["saved_videos"] = []
    queue = {}
    for item in state.get("watch", []):
        key = _identity(item)
        if key and key[0] in devices:
            queue[key] = item
    first = client.capture_page
    pages = [first]
    # Rotate through older pages without making an unbounded burst of requests.
    offset = max(PAGE, int(state.get("offset", PAGE)))
    if len(first) >= PAGE and any((_timestamp(x) or now) >= cutoff for x in first[-10:]):
        older = client.history_page(offset, PAGE)
        if older is not None:
            pages.append(older)
            more = len(older) >= PAGE and any(
                (_timestamp(x) or now) >= cutoff for x in older[-10:]
            )
            offset = offset + PAGE if more else PAGE
    else:
        offset = PAGE

    if archive is not None:
        pages.append(archive.older)
    for page in pages:
        for item in page:
            key = _identity(item)
            if not key or key[0] not in devices or not _video(item):
                continue
            captured = _timestamp(item)
            previously_completed = archive is not None and _status(item) == "Completed"
            if key not in queue and not previously_completed and (not captured or not cutoff <= captured <= now):
                continue
            status = _status(item)
            if status in ("Pending", "Requested", "Processing", "Completed"):
                queue[key] = {"deviceId": key[0], "imageGuid": key[1], "status": status,
                              "createdDateTime": captured.isoformat() if captured else None}
            elif status in ("Cancelled", "Canceled", "Failed", "NotRequested"):
                queue.pop(key, None)

    deadline = time.monotonic() + 30
    checks = 0
    # A fixed file name serves as a receipt across refreshes and restarts.
    for key in list(queue):
        device, guid = key
        path = (archive.video_path(key, queue[key]) if archive is not None
                else directory / f"{device}-{guid}.mp4")
        if path.is_symlink():
            continue
        if path.is_file() and path.stat().st_size > 0:
            del queue[key]
            continue
        if checks >= 8 or time.monotonic() >= deadline:
            break
        checks += 1
        item = queue.pop(key)
        try:
            if _collect(client, device, guid, path, deadline):
                if path.is_file() and not path.is_symlink():
                    devices[device]["saved_videos"].append({"guid": guid, "local_file": str(path)})
                continue
        except (OSError, ValueError, requests.RequestException):
            _LOGGER.warning("Video retrieval failed, will retry")
        queue[key] = item  # Rotate so one slow camera cannot starve other orders.

    for device, camera in devices.items():
        camera["watched_videos"] = sum(d == device for d, _ in queue)
        if archive is not None:
            continue
        for record in camera.get("recent_photos", []):
            guid = record.get("guid")
            if isinstance(guid, str) and GUID.fullmatch(guid):
                path = directory / f"{device}-{guid.lower()}.mp4"
                if path.is_file() and not path.is_symlink():
                    files = record.setdefault("local_files", [])
                    if str(path) not in files:
                        files.append(str(path))

    new_state = {"offset": offset, "watch": list(queue.values())}
    if new_state != state:
        tmp = tempfile.NamedTemporaryFile(dir=state_file.parent, mode="w", delete=False)
        try:
            with tmp:
                json.dump(new_state, tmp)
            Path(tmp.name).replace(state_file)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
