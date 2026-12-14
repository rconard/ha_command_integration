"""Retrieve a bounded still image without sending the account session."""

from pathlib import Path
import re
from urllib.parse import urlsplit

import requests

MAX_PHOTO_BYTES = 12 * 1024 * 1024
APP_HOST = "app.stealthcamcommand.com"
MEDIA_HOST = "cdn.stealthcamcommand.com"


S3_HOST = "s3.us-east-1.amazonaws.com"
S3_BUCKET = "/prod.env.sc"
IMAGE_PATH = re.compile(
    r"/prod\.env\.sc/([0-9]{1,20})/(?:colorized/|enhancedcolorized/|enhanced-colorized/|hd/|hq/)?([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})"
    r"(?:_[0-9]{1,3}|_hd|_hq)?(?:_thumb)?\.(?:jpe?g|png)", re.I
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
                expected = int(response.headers.get("Content-Length", 0))
                if expected and len(data) != expected:
                    return None
                # Some vendor .png objects contain JPEGs, even with image/png headers.
                if kind == "png" and data.startswith(b"\x89PNG\r\n\x1a\n"):
                    return bytes(data)
                if data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
                    return bytes(data)
    except (requests.RequestException, ValueError):
        # Exceptions can contain the full signed URL.
        return None
    return None

def camera_still(record, hosts, *, latest=False):
    """Prefer the locally rendered loop, falling back to the original JPEG."""
    for filename in record.get("latest_local_files" if latest else "local_files", []):
        path = Path(filename)
        if path.suffix in (".gif", ".jpg") and not path.is_symlink():
            limit = 48 * 1024 * 1024 if path.suffix == ".gif" else MAX_PHOTO_BYTES
            try:
                with path.open("rb") as stream:
                    data = stream.read(limit + 1)
                if data and len(data) <= limit:
                    return data
            except OSError:
                continue
    return fetch_photo(select_still(record, latest=latest), hosts)
