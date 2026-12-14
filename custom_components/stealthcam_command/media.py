"""Retrieve a bounded still image without sending the account session."""

import hashlib
from pathlib import Path
import re
import shutil
import tempfile
import time
from urllib.parse import urlsplit

import requests

MAX_PHOTO_BYTES = 12 * 1024 * 1024
APP_HOST = "app.stealthcamcommand.com"
MEDIA_HOST = "cdn.stealthcamcommand.com"


S3_HOST = "s3.us-east-1.amazonaws.com"
S3_BUCKET = "/prod.env.sc"
IMAGE_PATH = re.compile(
    r"/prod\.env\.sc/([0-9]{1,20})/([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})"
    r"(?:_[123])?(?:_thumb)?\.(?:jpe?g|png)", re.I
)


def _bucket_path(parts, device=None, guid=None):
    """Only signed stills inside the vendor bucket, never arbitrary S3 objects."""
    match = IMAGE_PATH.fullmatch(parts.path)
    return (
        parts.scheme == "https" and parts.netloc.lower() == S3_HOST
        and parts.path.startswith(S3_BUCKET + "/")
        and match is not None
        and (device is None or str(device) == match[1])
        and (guid is None or str(guid).lower() == match[2].lower())
        and re.search(r"(?:^|&)X-Amz-Signature=[a-fA-F0-9]{64}(?:&|$)", parts.query)
        is not None
    )


def _matches_capture(url, device, guid):
    if not isinstance(url, str) or not url:
        return False
    try:
        parts = urlsplit(url)
        return parts.hostname != S3_HOST or (
            device is not None and bool(guid) and _bucket_path(parts, device, guid)
        )
    except ValueError:
        return False


def select_still(record: dict, *, latest: bool = False) -> str | None:
    """Never follow a video URL, even if it appears in a photo field."""
    prefix = "latest_" if latest else ""
    thumbnail = record.get(prefix + "thumb_url")
    video = record.get(prefix + "video_url")
    hd = record.get(prefix + "hd_image_url")
    image = record.get(prefix + "image_url")
    device = record.get("id" if latest else "device_id")
    guid = record.get("latest_image_guid" if latest else "guid")
    if record.get(prefix + "is_video") or video:
        # The viewer renders numbered stills. Never construct or request missing frames.
        if not isinstance(guid, str) or not guid:
            return None
        frames = record.get(prefix + "frame_urls") or []
        for candidate in [*frames, image, thumbnail]:
            if not isinstance(candidate, str) or candidate in (video, hd):
                continue
            try:
                parts = urlsplit(candidate)
                if parts.hostname == S3_HOST:
                    if (_matches_capture(candidate, device, guid)
                            and re.search(r"_[123]\.jpg$", parts.path, re.I)):
                        return candidate
                    continue
                if (
                    parts.scheme == "https"
                    and parts.netloc.lower() == MEDIA_HOST
                    and re.fullmatch(r"/[0-9]+/" + re.escape(guid) + r"_[123]\.jpg",
                                     parts.path, re.IGNORECASE)
                ):
                    return candidate
            except ValueError:
                continue
        return None
    standard = record.get(prefix + "standard_url")
    return next((u for u in (hd, standard, image, thumbnail) if _matches_capture(u, device, guid)), None)


def fetch_photo(url: str | None, hosts: frozenset[str]) -> bytes | None:
    return _download(url, hosts, "jpg")


def _download(url, hosts, kind):
    """Separate anonymous session, no redirects and no app API routes."""
    limit = {"jpg": MAX_PHOTO_BYTES, "png": MAX_PHOTO_BYTES}[kind]
    extensions = (".jpg", ".jpeg") if kind == "jpg" else ("." + kind,)
    if not isinstance(url, str) or not url.isascii() or "\\" in url:
        return None
    try:
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or (not _bucket_path(parts) if parts.hostname == S3_HOST
                else parts.hostname not in hosts | {APP_HOST, MEDIA_HOST})
            or parts.netloc.lower() not in (parts.hostname, f"{parts.hostname}:443")
            or not parts.path.lower().endswith(extensions)
            or parts.path.lower().lstrip("/").startswith("api/")
            or "%" in parts.path or ".." in parts.path
            or parts.fragment
        ):
            return None

        with requests.Session() as session:
            session.trust_env = False
            with session.get(
                url, timeout=(5, 10), stream=True, allow_redirects=False,
                headers={"Accept-Encoding": "identity"},
            ) as response:
                if response.status_code != 200:
                    return None
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    return None
                if int(response.headers.get("Content-Length", 0)) > limit:
                    return None
                data = bytearray()
                for chunk in response.iter_content(65536):
                    if len(data) + len(chunk) > limit:
                        return None
                    data.extend(chunk)
                if kind == "png":
                    return bytes(data) if data.startswith(b"\x89PNG\r\n\x1a\n") else None
                if data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
                    return bytes(data)
    except (requests.RequestException, ValueError):
        # Exceptions can contain the full signed URL.
        return None
    return None

# Each group contains alternatives in quality order. A video preview is
# a sequence of distinct frames, not three competing resolutions.
def media_groups(record):
    guid = record.get("guid")
    if not isinstance(guid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", guid):
        return
    if record.get("is_video") or record.get("video_url"):
        seen = set()
        for frame in [*(record.get("frame_urls") or []), record.get("image_url")]:
            candidate = select_still({**record, "frame_urls": [frame], "image_url": None, "thumb_url": None})
            if candidate:
                number = urlsplit(candidate).path[-5]
                if number not in seen:
                    seen.add(number)
                    yield [(f"frame{number}.jpg", candidate)]
        return
    alternatives = []
    for label, url in (("hd", record.get("hd_image_url")),
                       ("photo", record.get("standard_url") or record.get("image_url")),
                       ("thumb", record.get("thumb_url"))):
        if url and _matches_capture(url, record.get("device_id"), guid) and all(url != item[1] for item in alternatives):
            extension = "png" if url.partition("?")[0].lower().endswith(".png") else "jpg"
            alternatives.append((f"{label}.{extension}", url))
    if alternatives:
        yield alternatives


def cache_media(cameras, root, hosts, *, budget=512 * 1024 * 1024):
    """Bounded per-entry cache. Never delete files outside our own inventory."""
    root = Path(root)
    if root.is_symlink():
        raise OSError("Invalid cache directory")
    root.mkdir(parents=True, exist_ok=True)
    owned = re.compile(r"[0-9a-f]{64}-(?:frame[123]\.jpg|(?:photo|thumb|hd)\.(?:jpg|png))")
    files = {p.name: p.stat() for p in root.iterdir()
             if owned.fullmatch(p.name) and not p.is_symlink() and p.is_file()}
    used = sum(stat.st_size for stat in files.values())
    deadline = time.monotonic() + 45
    pending = []
    for device, camera in cameras.items():
        camera["cache_status"] = "empty"
        records = list(camera.get("recent_photos", []))
        latest = {k.removeprefix("latest_"): v for k, v in camera.items() if k.startswith("latest_")}
        latest["guid"] = latest.get("image_guid")
        latest["device_id"] = camera.get("id")
        if latest["guid"]:
            match = next((r for r in records if r.get("guid") == latest["guid"]), None)
            if match is None:
                records.insert(0, latest)
            else:
                for field, value in latest.items():
                    if value and not match.get(field):
                        match[field] = value
                latest = match
            camera["latest_local_files"] = latest.setdefault("local_files", [])
        camera["cache_expected"] = 0
        camera["cache_unsupported"] = 0
        for record in records:
            record.setdefault("local_files", []).clear()
            key = hashlib.sha256(f"{device}:{record.get('guid')}".encode()).hexdigest()
            groups = list(media_groups(record))
            if not groups:
                camera["cache_unsupported"] += 1
            camera["cache_expected"] += len(groups)
            for group in groups:
                pending.append((record, [(key + "-" + label, url) for label, url in group]))
    current = {name for _, group in pending for name, _ in group}
    stale = sorted(files.keys() - current, key=lambda name: files[name].st_mtime, reverse=True)
    for record, group in pending:
        # Check the disk first so repeated polls do not redownload successful files.
        for name, url in group:
            path = root / name
            if name not in files:
                if time.monotonic() >= deadline:
                    continue
                data = _download(url, hosts, path.suffix[1:])
                if not data or len(data) > budget:
                    continue
                while used + len(data) > budget and stale:
                    old = stale.pop()
                    (root / old).unlink(missing_ok=True)
                    used -= files.pop(old).st_size
                if used + len(data) > budget:
                    continue
                if shutil.disk_usage(root).free < len(data) + 256 * 1024 * 1024:
                    continue
                tmp = tempfile.NamedTemporaryFile(dir=root, delete=False)
                try:
                    with tmp:
                        tmp.write(data)
                    Path(tmp.name).replace(path)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
                files[name] = path.stat()
                used += len(data)
            record["local_files"].append(str(path))
            break

    for camera in cameras.values():
        saved = set(camera.get("latest_local_files", []))
        for photo in camera.get("recent_photos", []):
            saved.update(photo["local_files"])
        camera["cached_stills"] = len(saved)
        if camera["cache_unsupported"] or len(saved) < camera["cache_expected"]:
            camera["cache_status"] = "partial"
        elif saved:
            camera["cache_status"] = "ready"


def camera_still(record, hosts, *, latest=False):
    """Use a cached JPEG when available. Video files never go to the camera entity."""
    for filename in record.get("latest_local_files" if latest else "local_files", []):
        path = Path(filename)
        if path.suffix == ".jpg" and not path.is_symlink():
            try:
                with path.open("rb") as stream:
                    data = stream.read(MAX_PHOTO_BYTES + 1)
                if data and len(data) <= MAX_PHOTO_BYTES:
                    return data
            except OSError:
                continue
    return fetch_photo(select_still(record, latest=latest), hosts)
