"""Collect already fulfilled mobile orders. There is no ordering API here."""

from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import re
import shutil
import tempfile
import time
from urllib.parse import parse_qsl

import requests

_LOGGER = logging.getLogger(__name__)
APP = "https://app.stealthcamcommand.com"
GUID = re.compile(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}", re.I)
WINDOW = timedelta(days=14)
# Allow for polling lag and orders made just before the deadline.
GRACE = timedelta(days=1)
MAX_BYTES = 128 * 1024 * 1024
PAGE = 600
AVI_ORIGIN = "https://s3.us-east-1.amazonaws.com/prod.env.sc/"
SIGNED_FIELDS = {
    "X-Amz-Algorithm", "X-Amz-Credential", "X-Amz-Date", "X-Amz-Expires",
    "X-Amz-Security-Token", "X-Amz-Signature", "X-Amz-SignedHeaders",
}
WATCH = ("Pending", "Requested", "Processing", "InProgress", "Completed")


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


def _mentions_avi(item):
    """An AVI indication must never fall through to the authenticated MP4 proxy."""
    if str(item.get("fileExtension")).lstrip(".").lower() == "avi":
        return True
    links = [item.get("fullFilename"), item.get("filename")]
    for field in ("hqImage", "hqVideo", "video", "image"):
        links.append(item.get(field + "Url"))
        field += "Urls"
        value = item.get(field)
        links.extend(value if isinstance(value, list) else [value])
    return any(isinstance(link, str) and ".avi" in link.lower() for link in links)


def _signed_avi(history, detail, key, now):
    """Only a fresh, authenticated history/detail pair can authorize an AVI.

    The asset UUID is independent of the capture GUID. Never construct a URL
    from the relative detail path or reuse an earlier poll's signature.
    """
    device, guid = key
    for row in (history, detail):
        if (not isinstance(row, dict) or _identity(row) != key or not _video(row)
                or _status(row) != "Completed" or row.get("hqPhotoStatus") != "Completed"
                or any(str(row[k]).lower() != guid for k in ("imageGuid", "guid") if row.get(k))):
            return None
    asset = detail.get("hqImageUrl")
    if (not isinstance(asset, str) or not asset.isascii()
            or not re.fullmatch(re.escape(device) + "/hq/(?i:" + GUID.pattern + r")\.AVI", asset)):
        return None
    urls = history.get("hqImageUrls")
    if not isinstance(urls, list) or len(urls) != 1:
        return None
    url = urls[0]
    if (not isinstance(url, str) or len(url) > 8192
            or not url.startswith(AVI_ORIGIN + asset + "?")):
        return None
    query = url.partition("?")[2]
    if not re.fullmatch(r"[A-Za-z0-9_./~%+=&-]+", query):
        return None
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True,
                          encoding="ascii", errors="strict", max_num_fields=len(SIGNED_FIELDS))
        params = dict(pairs)
        if (params.keys() != SIGNED_FIELDS or any(not value.isprintable() or not value for _, value in pairs)
                or params["X-Amz-Algorithm"] != "AWS4-HMAC-SHA256"
                or params["X-Amz-SignedHeaders"] != "host"
                or not re.fullmatch(r"[a-fA-F0-9]{64}", params["X-Amz-Signature"])
                or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", params["X-Amz-Date"])
                or not re.fullmatch(r"[0-9]{1,6}", params["X-Amz-Expires"])):
            return None
        date = params["X-Amz-Date"]
        if not re.fullmatch(r"[A-Z0-9]+/" + date[:8] + "/us-east-1/s3/aws4_request",
                            params["X-Amz-Credential"]):
            return None
        issued = datetime.strptime(date, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        ttl = int(params["X-Amz-Expires"])
        # The service can sign a page a few seconds after a poll starts.
        if not 0 < ttl <= 604800 or not -300 <= (now - issued).total_seconds() < ttl:
            return None
    except (TypeError, ValueError):
        return None
    return url


def _save_clip(response, path, deadline):
    """Keep only a complete, bounded clip. Never publish a partial file."""
    if response.status_code != 200 or response.headers.get("Content-Encoding", "identity") != "identity":
        return False
    length = int(response.headers.get("Content-Length", 0))
    if length < 0 or length > MAX_BYTES:
        return False
    avi = path.suffix == ".avi"
    if avi and (length <= 16 or response.headers.get("Content-Range")
                or response.headers.get("Content-Type", "").partition(";")[0].lower() != "video/x-msvideo"):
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
            header = tmp.read(16)
            if avi:
                if (header[:4] != b"RIFF" or header[8:] != b"AVI LIST"
                        or int.from_bytes(header[4:8], "little") + 8 != length):
                    return False
            elif header[4:8] != b"ftyp":
                return False
        if path.is_symlink():
            return False
        Path(tmp.name).replace(path)
        return True
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _collect(client, key, paths, deadline, history, watch, now):
    """Read fresh detail metadata first. Never probe the HD route for readiness."""
    device, guid = key
    path, avi_path = paths
    began = time.monotonic()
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
    if time.monotonic() >= deadline or shutil.disk_usage(path.parent).free < MAX_BYTES + 256 * 1024 * 1024:
        return False

    if watch.get("avi") or _mentions_avi(detail):
        watch["avi"] = True
        watch["status"] = "Completed"
        url = _signed_avi(history, detail, key, now + timedelta(seconds=time.monotonic() - began))
        if not url:
            return False
        # Never attach the command account's credentials, environment proxies,
        # .netrc authentication, or cookies to the signed object request.
        with requests.Session() as session:
            session.trust_env = False
            with session.get(
                url, headers={"Accept-Encoding": "identity"}, stream=True,
                timeout=(5, 15), allow_redirects=False,
            ) as response:
                return _save_clip(response, avi_path, deadline)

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
    # Only the existing file from the web viewer's HD Ready download control.
    # Never follow a redirect or forward the account token to another host.
    with client.session.get(
        f"{APP}/api/v2/file-proxy/image/{guid}/{device}/hd",
        headers={"Accept-Encoding": "identity"}, stream=True, timeout=(5, 15),
        allow_redirects=False,
    ) as response:
        return _save_clip(response, path, deadline)


def _watch(key, item, status, avi):
    """Rebuild even loaded watches from an allowlist. Never store signed links."""
    captured = _timestamp(item)
    watch = {"deviceId": key[0], "imageGuid": key[1], "status": status,
             "createdDateTime": captured.isoformat() if captured else None}
    if avi:
        watch["avi"] = True
    return watch


def _pages(client, archive, state, queue, now, cutoff):
    """Share pages with the archive. Advance by delivered rows, not requested rows."""
    first = client.capture_page
    pages = [first]
    cache = {0: first}
    if archive is not None and archive.older:
        pages.append(archive.older)
        cache[archive.older_offset] = archive.older
    size = len(first)
    # Older versions requested 600 rows and assumed they received that many.
    # Reset both cursors if the actual size changes, including on upgrade.
    previous = state if state.get("page_size") == size else {}
    progress = {"page_size": size, "offset": size, "completed_offset": size}
    if not first:
        return pages, progress, cache

    def fetch(offset):
        if offset not in cache:
            batch = client.history_page(offset, PAGE)
            if batch and _identity(first[0]) and _identity(batch[0]) == _identity(first[0]):
                batch = []  # Service ignored the requested offset.
            cache[offset] = batch
            if batch:
                pages.append(batch)
                if archive is not None:
                    archive.offer_history(batch)
        return cache[offset]

    # One page per poll to discover recent mobile orders outside the first page.
    if any((_timestamp(row) or now) >= cutoff for row in first[-10:]):
        offset = max(size, int(previous.get("offset", size)))
        page = fetch(offset)
        if page is None:
            progress["offset"] = offset
        elif page and any((_timestamp(row) or now) >= cutoff for row in page[-10:]):
            progress["offset"] = offset + len(page)

    # Pre-upgrade AVI orders can be many pages old. Reacquire a fresh history
    # signature instead of cycling through stale detail-only requests forever.
    missing = {key for key, watch in queue.items() if watch["status"] == "Completed"}
    for page in pages:
        missing.difference_update(_identity(row) for row in page)
    if archive is not None and missing:
        resume = previous.get("completed_resume", 0)
        if now.timestamp() < resume:
            progress["completed_resume"] = resume
            return pages, progress, cache
        offset = max(size, int(previous.get("completed_offset", size)))
        budget = 2
        while missing and (offset in cache or budget):
            if offset not in cache:
                budget -= 1
            page = fetch(offset)
            if page is None:
                break
            if not page:
                # Revisit outstanding orders without endlessly sweeping the
                # full account for an asset that is no longer listed.
                offset = size
                progress["completed_resume"] = now.timestamp() + 3600
                break
            missing.difference_update(_identity(row) for row in page)
            offset += len(page)
        progress["completed_offset"] = offset if missing else size
    return pages, progress, cache


def sync_videos(client, cameras, root, state_file, now=None, *, archive=None):
    """Poll the shared cloud feed and remember pending orders across restarts."""
    started = time.monotonic()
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
        if key and key[0] in devices and item.get("status") in WATCH:
            queue[key] = _watch(key, item, item["status"], item.get("avi") is True)
    pages, progress, cache = _pages(client, archive, state, queue, now, cutoff)
    history = {}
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
            if status in WATCH:
                history[key] = item
                avi = queue.get(key, {}).get("avi") or _mentions_avi(item)
                queue[key] = _watch(key, item, status, avi)
            elif status in ("Cancelled", "Canceled", "Failed", "NotRequested"):
                queue.pop(key, None)
                history.pop(key, None)

    deadline = time.monotonic() + 30
    checked_keys = set()
    # A fixed file name serves as a receipt across refreshes and restarts.
    # Serve active mobile orders and fresh matches ahead of old watches.
    order = sorted(queue, key=lambda k: k not in history and queue[k]["status"] == "Completed")
    for key in order:
        device, guid = key
        paths = tuple(
            archive.video_path(key, queue[key], extension) if archive is not None
            else directory / f"{device}-{guid}.{extension}"
            for extension in ("mp4", "avi")
        )
        if any(path.is_symlink() for path in paths):
            continue
        if any(path.is_file() and path.stat().st_size > 0 for path in paths):
            del queue[key]
            continue
        if (queue[key].get("avi") and queue[key]["status"] == "Completed"
                and key not in history):
            continue
        if len(checked_keys) >= 8 or time.monotonic() >= deadline:
            break
        checked_keys.add(key)
        item = queue.pop(key)
        try:
            checked = now + timedelta(seconds=time.monotonic() - started)
            if _collect(client, key, paths, deadline, history.get(key), item, checked):
                for path in paths:
                    if path.is_file() and not path.is_symlink() and path.stat().st_size:
                        devices[device]["saved_videos"].append({"guid": guid, "local_file": str(path)})
                        if archive is not None and key in history:
                            archive.sources.setdefault(key, {})["history"] = history[key]
                continue
        except (OSError, ValueError, requests.RequestException):
            _LOGGER.warning("Video retrieval failed, will retry")
        queue[key] = item  # Rotate so one slow camera cannot starve other orders.

    if archive is not None and any(
        _identity(row) in queue and _status(row) == "Completed" and _mentions_avi(row)
        for row in archive.older
    ):
        archive.video_retry = True
    if archive is not None:
        # A separate history page can exceed the same eight-check or time
        # budget. Resume there for unattempted deliveries, never store URLs.
        for offset, rows in cache.items():
            if not offset or not rows or offset == archive.older_offset:
                continue
            if any(
                (key := _identity(row)) in queue and key not in checked_keys
                and _status(row) == "Completed" and _mentions_avi(row)
                for row in rows
            ):
                progress["completed_offset"] = offset
                progress.pop("completed_resume", None)
                break

    for device, camera in devices.items():
        camera["watched_videos"] = sum(d == device for d, _ in queue)
        if archive is not None:
            continue
        for record in camera.get("recent_photos", []):
            guid = record.get("guid")
            if isinstance(guid, str) and GUID.fullmatch(guid):
                for extension in ("mp4", "avi"):
                    path = directory / f"{device}-{guid.lower()}.{extension}"
                    if path.is_file() and not path.is_symlink():
                        files = record.setdefault("local_files", [])
                        if str(path) not in files:
                            files.append(str(path))

    new_state = {**progress, "watch": list(queue.values())}
    if new_state != state:
        tmp = tempfile.NamedTemporaryFile(dir=state_file.parent, mode="w", delete=False)
        try:
            with tmp:
                json.dump(new_state, tmp)
            Path(tmp.name).replace(state_file)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
