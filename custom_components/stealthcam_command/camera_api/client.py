"""Trail Camera Monitor API Client."""

from concurrent.futures import ThreadPoolExecutor
import datetime
from collections import Counter
import logging
import re
import time
from typing import Any, Dict, List, Optional
import requests

_LOGGER = logging.getLogger(__name__)

BASE_URL_US = "https://app.stealthcamcommand.com"
DEFAULT_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"


class TrailCameraAuthError(Exception):
    """Exception raised when authentication fails."""


class TrailCameraAPIError(Exception):
    """Exception raised when an API call fails."""


def degrees_to_cardinal(deg: Optional[float]) -> str:
    """Convert degree bearing to 16-point cardinal compass direction."""
    if deg is None:
        return "N/A"
    val = int((deg / 22.5) + 0.5)
    dirs = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    return dirs[(val % 16)]


_PRIVATE_FIELDS = re.compile(
    r"password|passwd|passcode|passphrase|secret|token|authorization|credential|"
    r"cookie|apikey|privatekey|sessionid|accesskey|securitycode|^pin$"
)


def vendor_record(value: Any) -> Any:
    """Keep vendor JSON names and types, excluding credential fields at every level."""
    if isinstance(value, dict):
        return {
            key: vendor_record(item)
            for key, item in value.items()
            if not _PRIVATE_FIELDS.search(re.sub("[^a-z0-9]", "", key.lower()))
        }
    if isinstance(value, list):
        return [vendor_record(item) for item in value]
    return value


PERSON_LABELS = {"person", "human", "people", "humans"}


def tag_values(*records, cloud=()):
    """Preserve labels from all sources, including multi-label captures."""
    labels = {}

    def add(value):
        if isinstance(value, str) and value.strip():
            labels.setdefault(value.strip().casefold(), value.strip())
        elif isinstance(value, list):
            for entry in value:
                add(entry)
        elif isinstance(value, dict):
            for field in ("tagName", "name", "label", "speciesName", "tag", "species", "imageTagName"):
                if value.get(field):
                    add(value[field])
                    break

    add(list(cloud))
    for record in records:
        if not record:
            continue
        for key in ("imageTags", "tags", "userTags", "aiTags", "labels", "filterTags",
                    "classifications", "objects", "objectDetection", "species", "speciesName",
                    "speciesType", "animal", "animalType", "detectionType", "label", "tag",
                    "userTag", "aiTag"):
            add(record.get(key))
        if any(record.get(key) is True for key in ("isPerson", "isHuman", "humanDetected", "isPersonDetected")):
            add("Person")
        for name in ("Buck", "Doe"):
            if any(record.get(key) is True for key in ("is" + name, "isWhitetail" + name, "whitetail" + name)):
                add(name)
    return list(labels.values())


def apply_tags(camera, details=None):
    """Refresh person counts from all labels without counting a GUID twice."""
    counts = Counter()
    people = 0
    day = 0
    now = datetime.datetime.now(datetime.timezone.utc)
    for guid, item in camera["capture_feed"].items():
        detail = (details or {}).get(guid, {})
        tags = tag_values(detail, cloud=item["tags"])
        item["tags"] = tags
        item["is_person"] = any(label.casefold() in PERSON_LABELS for label in tags)
        item["recognition_status"] = detail.get("recognitionStatus", item.get("recognition_status"))
        counts.update(tags)
        if item["is_person"]:
            people += 1
            try:
                when = datetime.datetime.fromisoformat(item["created_at"])
                when = when if when.tzinfo else when.replace(tzinfo=datetime.timezone.utc)
                day += int(0 <= (now - when).total_seconds() <= 86400)
            except (ValueError, TypeError):
                pass
    for photo in camera["recent_photos"]:
        item = camera["capture_feed"].get(photo["guid"])
        if item:
            for field in ("tags", "is_person", "recognition_status"):
                photo[field] = item[field]
    camera["person_photos"] = [p for p in camera["recent_photos"] if p.get("is_person")]
    camera["person_hits_count"] = camera["raw_person_photos_count"] = people
    camera["person_hits_24h"] = day
    camera["tag_counts"] = dict(counts)


def _capture_label(text: str) -> str:
    """Preserve generic deer and fawn labels without inferring sex."""
    words = set(re.findall(r"[a-z]+", text.lower()))
    if words & {"human", "person", "people"}:
        return "person"
    for label in ("fawn", "buck", "doe", "deer"):
        if label in words:
            return label
    return ""


def extract_species_tag(c: Dict[str, Any], active_tags: Dict[str, Any]) -> str:
    """Compatibility label. The tags list is authoritative for multi-label events."""
    guid = c.get("imageGuid") or c.get("guid")
    raw = active_tags.get(guid)
    if isinstance(raw, list):
        raw = raw[-1] if raw else None
    if isinstance(raw, str) and raw.strip():
        return _capture_label(raw) or raw.strip().lower()
    for value in tag_values(c):
        if label := _capture_label(value):
            return label
    return ""


def extract_buck_score(c: Dict[str, Any]) -> Optional[str]:
    """Extract antler points or buck score from capture metadata."""
    if not isinstance(c, dict):
        return None
    # A generic score or point value can describe something unrelated.
    score = c.get("buckScore") or c.get("antlerScore")
    if score is not None and str(score).strip() not in ("", "0", "None"):
        return str(score).strip()
    points = c.get("antlerPoints")
    if points is not None and str(points).strip() not in ("", "0", "None"):
        return f"{points}-PT"
    return None


def extract_hd_info(c: Dict[str, Any]) -> tuple[bool, Optional[str]]:
    """Extract HD availability and HD image URL."""
    if not isinstance(c, dict):
        return False, None
    hd_url = (
        c.get("hqImageUrl")
        or (c.get("hqImageUrls")[0] if (c.get("hqImageUrls") and isinstance(c.get("hqImageUrls"), list)) else None)
        or c.get("hdImageUrl")
        or (c.get("hdImageUrls")[0] if (c.get("hdImageUrls") and isinstance(c.get("hdImageUrls"), list)) else None)
        or c.get("highResImageUrl")
        or c.get("originalImageUrl")
        or c.get("hiResUrl")
    )
    if hd_url == "":
        hd_url = None
    hq_status = str(c.get("hqPhotoStatus") or "")
    is_hd = bool(
        hq_status == "Completed"
        or c.get("isHd")
        or c.get("hasHd")
        or c.get("isHdDownloaded")
        or c.get("isHiRes")
        or hd_url
    )
    return is_hd, hd_url


def extract_video_info(c: Dict[str, Any]) -> Dict[str, Any]:
    """Extract video / AnimatedThumbnails metadata, frame URLs, and HQ MP4 URL if available."""
    if not isinstance(c, dict):
        return {
            "is_video": False,
            "media_type": "Photo",
            "frame_count": 1,
            "frame_urls": [],
            "thumb_frame_urls": [],
            "video_url": None,
        }
    cap_type = str(c.get("type") or "CameraPhoto")
    full_fn = str(c.get("fullFilename") or c.get("filename") or "")
    ext = str(c.get("fileExtension") or "").upper()
    img_urls = list(c.get("imageUrls") or [])
    if not img_urls and c.get("imageUrl"):
        img_urls = [c["imageUrl"]]
    thumb_urls = list(c.get("thumbnailUrls") or [])
    if not thumb_urls and c.get("thumbnailUrl"):
        thumb_urls = [c["thumbnailUrl"]]

    hq_urls = c.get("hqImageUrls") or []
    hq_url = c.get("hqImageUrl") or (hq_urls[0] if isinstance(hq_urls, list) and hq_urls else None)
    if hq_url == "":
        hq_url = None

    video_url = (
        c.get("videoUrl")
        or c.get("hqVideoUrl")
        or (hq_url if (hq_url and ".mp4" in str(hq_url).lower()) else None)
    )

    is_video = bool(
        cap_type.lower() in ("animatedthumbnails", "cameravideo", "video")
        or c.get("isVideo")
        or full_fn.lower().endswith((".mp4", ".mov", ".avi"))
        or full_fn.upper().endswith("_V.JPG")
        or ext in ("MP4", "MOV", "AVI")
        or len(img_urls) > 1
        or video_url
    )
    if not video_url and is_video and hq_url:
        video_url = hq_url

    return {
        "is_video": is_video,
        "media_type": cap_type if is_video else "CameraPhoto",
        "frame_count": max(len(img_urls), 1),
        "frame_urls": img_urls,
        "thumb_frame_urls": thumb_urls,
        "video_url": video_url,
    }


class TrailCameraClient:
    """Client for interacting with the camera service."""

    def __init__(
        self,
        email: str,
        password: str,
        timeout: int = 20,
    ):
        """Initialize the trail camera client."""
        self.email = email
        self.password = password
        self.base_url = BASE_URL_US
        self.timeout = timeout
        self.access_token: Optional[str] = None
        self.token_expiry_unix: Optional[int] = None
        self.user_id: Optional[int] = None
        self.capture_page = []
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update({
            "User-Agent": DEFAULT_USER_AGENT,
            "Content-Type": "application/json",
        })

    def login(self) -> Dict[str, Any]:
        """Authenticate and retrieve bearer token."""
        url = f"{self.base_url}/api/v1/login"
        payload = {
            "email": self.email,
            "password": self.password,
            "useAuthCookie": False,
        }
        try:
            res = self.session.post(url, json=payload, timeout=self.timeout, allow_redirects=False)
            if res.status_code in (401, 403):
                raise TrailCameraAuthError("Camera login rejected")
            if res.status_code != 200:
                raise TrailCameraAPIError(f"Login unavailable (HTTP {res.status_code})")
            data = res.json()
            if not isinstance(data, dict):
                raise TrailCameraAPIError("Invalid camera login response")
            self.access_token = data.get("accessToken")
            self.token_expiry_unix = data.get("expiredUnixTime")
            self.user_id = data.get("userId")
            if not isinstance(self.access_token, str) or not self.access_token:
                self.access_token = None
                raise TrailCameraAPIError("No accessToken returned in login response")

            self.session.headers.update({
                "Authorization": f"Bearer {self.access_token}"
            })
            return data
        except requests.RequestException:
            raise TrailCameraAPIError("Network error during login") from None

    def ensure_auth(self) -> None:
        """Ensure token is valid or re-login if expired."""
        now_unix = int(time.time())
        if (
            not self.access_token
            or (self.token_expiry_unix and now_unix >= (self.token_expiry_unix - 60))
        ):
            self.login()

    def get_devices(self) -> List[Dict[str, Any]]:
        """Retrieve list of registered camera devices."""
        self.ensure_auth()
        url = f"{self.base_url}/api/v1/device-management/devices"
        try:
            res = self.session.get(url, timeout=self.timeout, allow_redirects=False)
            if res.status_code in (401, 403):
                # Reauthenticate on the next poll. Only a rejected *login* means
                # that the user needs to update their saved password.
                self.access_token = None
                self.session.headers.pop("Authorization", None)
            if res.status_code != 200:
                raise TrailCameraAPIError(
                    f"Failed to fetch devices (HTTP {res.status_code})"
                )
            return res.json()
        except requests.RequestException:
            raise TrailCameraAPIError("Network error fetching devices") from None

    def get_device_statuses(
        self, physical_device_identifiers: List[str]
    ) -> List[Dict[str, Any]]:
        """Retrieve real-time status (battery, signal, SD space) for given camera PDIs."""
        if not physical_device_identifiers:
            return []
        self.ensure_auth()
        query_str = "&".join(
            [f"physicalDeviceIdentifier[]={pdi}" for pdi in physical_device_identifiers]
        )
        url = f"{self.base_url}/api/v4/device-management/devices/status?{query_str}"
        try:
            res = self.session.get(url, timeout=self.timeout, allow_redirects=False)
            if res.status_code != 200:
                raise TrailCameraAPIError(
                    f"Failed to fetch device statuses (HTTP {res.status_code})"
                )
            data = res.json()
            return data.get("cameraStatuses", [])
        except requests.RequestException:
            raise TrailCameraAPIError("Network error fetching statuses") from None

    def get_latest_images(self) -> List[Dict[str, Any]]:
        """Retrieve latest captured photos with environmental data for all cameras."""
        self.ensure_auth()
        url = f"{self.base_url}/api/v3/file-manager/images/latest"
        try:
            res = self.session.get(url, timeout=self.timeout, allow_redirects=False)
            if res.status_code != 200:
                raise TrailCameraAPIError(
                    f"Failed to fetch latest images (HTTP {res.status_code})"
                )
            data = res.json()
            return data if isinstance(data, list) else []
        except requests.RequestException:
            raise TrailCameraAPIError("Network error fetching latest images") from None

    def get_recent_captures(self, limit: int = 600, *, offset: int = 0) -> List[Dict[str, Any]]:
        """Fetch historical batch of photo captures across all cameras for statistical modeling."""
        self.ensure_auth()
        url = f"{self.base_url}/api/v6/file-manager/images"
        payload = {"takeCount": limit, "skipCount": offset}
        try:
            res = self.session.post(url, json=payload, timeout=self.timeout, allow_redirects=False)
            if res.status_code == 200:
                data = res.json()
                return data.get("images", [])
            raise TrailCameraAPIError(f"Failed to fetch recent images (HTTP {res.status_code})")
        except requests.RequestException:
            raise TrailCameraAPIError("Unable to fetch recent images") from None

    def history_page(self, offset, limit):
        """History outages should not prevent checking already known orders."""
        try:
            return self.get_recent_captures(limit=limit, offset=offset)
        except TrailCameraAPIError:
            _LOGGER.warning("Older capture metadata unavailable")
            return None

    def fetch_cloud_tags(self) -> Dict[str, List[str]]:
        """Collect every matching cloud tag in service order, keyed by image GUID."""
        self.ensure_auth()
        self.tag_lookup = "unavailable"
        self.available_tags = []
        tag_map: Dict[str, List[str]] = {}
        try:
            url = f"{self.base_url}/api/v1/file-manager/tags"
            res = self.session.get(url, timeout=self.timeout, allow_redirects=False)
            if res.status_code != 200:
                return tag_map
            tags = res.json()
            if not isinstance(tags, list):
                return tag_map

            def _fetch_single_tag(tag_name: str):
                try:
                    p = {"takeCount": 600, "skipCount": 0, "tags": [tag_name]}
                    r = self.session.post(
                        f"{self.base_url}/api/v6/file-manager/images",
                        json=p,
                        timeout=self.timeout,
                        allow_redirects=False,
                    )
                    if r.status_code == 200:
                        payload = r.json()
                        return tag_name, payload.get("images") if isinstance(payload, dict) else None
                except requests.RequestException:
                    _LOGGER.debug("Tag query unavailable")
                return tag_name, None

            with ThreadPoolExecutor(max_workers=8) as executor:
                names = dict.fromkeys(t for t in tags if isinstance(t, str) and t.strip())
                self.available_tags = list(names)
                results = executor.map(_fetch_single_tag, names)
                self.tag_lookup = "ok" if len(names) == len(tags) else "partial"
                for tag_name, images in results:
                    if not isinstance(images, list):
                        self.tag_lookup = "partial"
                        continue
                    if len(images) >= 600:
                        self.tag_lookup = "partial"
                    for img in images:
                        if not isinstance(img, dict):
                            self.tag_lookup = "partial"
                            continue
                        guid = img.get("imageGuid") or img.get("guid")
                        if isinstance(guid, str) and guid:
                            matches = tag_map.setdefault(guid, [])
                            if tag_name not in matches:
                                matches.append(tag_name)
        except requests.RequestException:
            _LOGGER.warning("Cloud tags unavailable")
        return tag_map

    def get_full_camera_data(self) -> Dict[str, Dict[str, Any]]:
        """Fetch unified dictionary of all cameras with status, latest photo, weather, GPS, and stats."""
        devices = self.get_devices()
        pdis = [d["physicalDeviceIdentifier"] for d in devices if "physicalDeviceIdentifier" in d]
        statuses = self.get_device_statuses(pdis)
        latest_images = self.get_latest_images()
        recent_captures = self.get_recent_captures(limit=600)
        self.capture_page = recent_captures
        cloud_tags = self.fetch_cloud_tags()
        self.cloud_tags = cloud_tags

        status_map = {s["physicalDeviceIdentifier"]: s for s in statuses}
        name_counts = Counter(dev.get("name") for dev in devices)
        images_by_id = {img["deviceId"]: img for img in latest_images if img.get("deviceId") is not None}
        images_by_name = {
            img["deviceName"]: img for img in latest_images
            if img.get("deviceName") and img.get("deviceId") is None
        }

        # Index captures by deviceId
        captures_by_dev: Dict[int, List[Dict[str, Any]]] = {}
        for cap in recent_captures:
            dev_id = cap.get("deviceId")
            if dev_id is not None:
                captures_by_dev.setdefault(dev_id, []).append(cap)

        active_tags = cloud_tags
        result = {}
        for dev in devices:
            pdi = dev.get("physicalDeviceIdentifier")
            name = dev.get("name", "Unknown")
            dev_id = dev.get("deviceId")
            status = status_map.get(pdi, {})
            if not pdi or pdi in result:
                raise TrailCameraAPIError("Missing or duplicate physical camera identifier")
            latest_img = images_by_id.get(dev_id, {})
            if not latest_img and name_counts[name] == 1:
                latest_img = images_by_name.get(name, {})
            dev_captures = captures_by_dev.get(dev_id, [])

            # Summarize available captures for this device
            now_utc = datetime.datetime.now(datetime.timezone.utc)
            total_hits = len(dev_captures)
            buck_hits_count = 0
            doe_hits_count = 0
            raw_buck_photos_count = 0
            raw_doe_photos_count = 0
            video_captures_count = 0
            video_24h_count = 0
            morning_hits = 0
            evening_hits = 0
            midday_hits = 0
            night_hits = 0

            captures_24h_count = 0
            buck_hits_24h = 0
            doe_hits_24h = 0
            morning_24h = 0
            evening_24h = 0
            midday_24h = 0
            night_24h = 0

            latest_capture_time = latest_img.get("createdDateTime") or latest_img.get("uploadedTime")
            if dev_captures:
                latest_capture_time = dev_captures[0].get("createdDateTime") or dev_captures[0].get("uploadedTime") or latest_capture_time

            latest_guid = latest_img.get("imageGuid") or latest_img.get("guid")
            capture_feed = {}
            prev_tag: Optional[str] = None
            for c in dev_captures:
                v_info = extract_video_info(c)
                guid = c.get("imageGuid") or c.get("guid")
                if isinstance(guid, str) and guid:
                    latest = latest_img if guid == latest_guid else {}
                    capture_feed[guid] = {
                        "tags": tag_values(c, latest, cloud=cloud_tags.get(guid, [])),
                        "recognition_status": latest.get("recognitionStatus", c.get("recognitionStatus")),
                        "guid": guid,
                        "created_at": c.get("createdDateTime") or c.get("uploadedTime"),
                        "is_video": v_info["is_video"],
                        "vendor_tags": cloud_tags.get(guid, []),
                    }
                if v_info["is_video"]:
                    video_captures_count += 1
                tag = extract_species_tag(c, active_tags)
                is_buck = (tag == "buck")
                is_doe = (tag == "doe")
                is_new_consecutive_run = (tag != prev_tag)
                prev_tag = tag

                if is_buck:
                    raw_buck_photos_count += 1
                    if is_new_consecutive_run:
                        buck_hits_count += 1
                elif is_doe:
                    raw_doe_photos_count += 1
                    if is_new_consecutive_run:
                        doe_hits_count += 1

                cdt = c.get("createdDateTime") or c.get("uploadedTime")
                dt_obj = None
                if cdt:
                    try:
                        dt_obj = datetime.datetime.fromisoformat(cdt)
                        if dt_obj.tzinfo is None:
                            dt_obj = dt_obj.replace(tzinfo=datetime.timezone.utc)
                    except Exception:
                        dt_obj = None

                is_within_24h = False
                if dt_obj:
                    diff_sec = (now_utc - dt_obj).total_seconds()
                    if 0 <= diff_sec <= 86400:
                        is_within_24h = True

                hour = dt_obj.hour if dt_obj else None
                if hour is None and cdt and "T" in str(cdt):
                    try:
                        hour = int(str(cdt).split("T")[1].split(":")[0])
                    except Exception:
                        hour = None

                if hour is not None:
                    if 5 <= hour < 9:
                        morning_hits += 1
                        if is_within_24h:
                            morning_24h += 1
                    elif 9 <= hour < 17:
                        midday_hits += 1
                        if is_within_24h:
                            midday_24h += 1
                    elif 17 <= hour < 21:
                        evening_hits += 1
                        if is_within_24h:
                            evening_24h += 1
                    else:
                        night_hits += 1
                        if is_within_24h:
                            night_24h += 1

                if is_within_24h:
                    captures_24h_count += 1
                    if v_info["is_video"]:
                        video_24h_count += 1
                    if is_buck and is_new_consecutive_run:
                        buck_hits_24h += 1
                    elif is_doe and is_new_consecutive_run:
                        doe_hits_24h += 1

            peak_window = "Variable"
            if total_hits > 0:
                windows = [
                    ("Dawn (5–9 AM)", morning_hits),
                    ("Midday (9 AM–5 PM)", midday_hits),
                    ("Evening (5–9 PM)", evening_hits),
                    ("Night (9 PM–5 AM)", night_hits),
                ]
                max_w = max(windows, key=lambda x: x[1])
                if max_w[1] > 0:
                    peak_window = f"{max_w[0]} ({round((max_w[1] / total_hits) * 100)}%)"

            peak_window_24h = "Variable"
            if captures_24h_count > 0:
                windows_24h = [
                    ("Dawn (5–9 AM)", morning_24h),
                    ("Midday (9 AM–5 PM)", midday_24h),
                    ("Evening (5–9 PM)", evening_24h),
                    ("Night (9 PM–5 AM)", night_24h),
                ]
                max_w24 = max(windows_24h, key=lambda x: x[1])
                if max_w24[1] > 0:
                    peak_window_24h = f"{max_w24[0]} ({round((max_w24[1] / captures_24h_count) * 100)}%)"

            recent_photos = []
            buck_photos = []
            doe_photos = []
            for c in dev_captures[:36]:
                img_urls = c.get("imageUrls") or []
                thumb_urls = c.get("thumbnailUrls") or []
                cdt = c.get("createdDateTime") or c.get("uploadedTime")
                guid = c.get("imageGuid") or c.get("guid")
                tag = extract_species_tag(c, active_tags)
                is_buck = (tag == "buck")
                is_doe = (tag == "doe")
                buck_score = extract_buck_score(c)
                is_hd, hd_url = extract_hd_info(c)
                v_info = extract_video_info(c)

                time_str = "Recent"
                hour = 0
                if cdt:
                    try:
                        dt_obj = datetime.datetime.fromisoformat(cdt)
                        time_str = dt_obj.strftime("%b %-d, %-I:%M %p")
                        hour = dt_obj.hour
                    except Exception:
                        time_str = str(cdt)[:16]
                p_data = {
                    "image_url": hd_url if (is_hd and hd_url and not v_info["is_video"]) else (img_urls[0] if img_urls else c.get("imageUrl")),
                    "thumb_url": thumb_urls[0] if thumb_urls else c.get("thumbnailUrl"),
                    "time_str": time_str,
                    "created_at": cdt,
                    "device_id": dev_id,
                    "hq_video_status": c.get("hqVideoStatus"),
                    "standard_url": img_urls[0] if img_urls else c.get("imageUrl"),
                    "hq_photo_status": c.get("hqPhotoStatus"),
                    "vendor_tags": cloud_tags.get(guid, []),
                    "tag": tag,
                    "is_buck": is_buck,
                    "is_doe": is_doe,
                    "buck_score": buck_score,
                    "is_hd": is_hd,
                    "hd_image_url": hd_url,
                    "is_video": v_info["is_video"],
                    "media_type": v_info["media_type"],
                    "frame_count": v_info["frame_count"],
                    "frame_urls": v_info["frame_urls"],
                    "thumb_frame_urls": v_info["thumb_frame_urls"],
                    "video_url": v_info["video_url"],
                    "guid": guid,
                    "hour": hour,
                }
                recent_photos.append(p_data)
                if is_buck:
                    buck_photos.append(p_data)
                elif is_doe:
                    doe_photos.append(p_data)

            rotate_angle = dev.get("rotateAngle")
            heading_cardinal = degrees_to_cardinal(rotate_angle) if rotate_angle is not None else "N/A"
            latest_is_hd, latest_hd_url = extract_hd_info(latest_img)
            latest_v_info = extract_video_info(latest_img)
            latest_buck_score = extract_buck_score(latest_img)
            standard_url = latest_img.get("imageUrl") or next(iter(latest_v_info["frame_urls"]), None)

            result[pdi] = {
                "capture_feed": capture_feed,
                "available_tags": self.available_tags,
                "tag_lookup": self.tag_lookup,
                "vendor_device": vendor_record(dev),
                "vendor_status": vendor_record(status),
                "vendor_capture": vendor_record(latest_img),
                "vendor_tags": cloud_tags.get(latest_guid, []),
                # Keep source records out of the repeated photo summaries.
                "vendor_captures": vendor_record(dev_captures[:36]),
                "id": dev_id,
                "name": name,
                "pdi": pdi,
                "model": dev.get("deviceType", {}).get("deviceTypeName", dev.get("deviceModel")),
                "manufacturer": dev.get("manufacturer"),
                "carrier": dev.get("carrier"),
                # Camera position
                "latitude": dev.get("latitude"),
                "longitude": dev.get("longitude"),
                "rotate_angle": rotate_angle,
                "heading": f"{heading_cardinal} ({rotate_angle}°)" if rotate_angle is not None else "Unknown",
                "is_active": dev.get("isActive"),
                # Hardware Telemetry
                "battery_level": status.get("batteryLevel"),
                "battery_volt": status.get("batteryVolt"),
                "signal_strength": status.get("signalStrength"),
                "rssi": status.get("rssi"),
                "sd_card_free_space": status.get("sdCardFreeSpace"),
                "last_sync_unix": status.get("lastSyncDateUnixTime"),
                "firmware_version": status.get("firmwareVersion", "Unknown"),
                # Photo, Video & Environmental Telemetry
                "latest_image_url": latest_hd_url if (latest_is_hd and latest_hd_url and not latest_v_info["is_video"]) else standard_url,
                "latest_thumb_url": next(iter(latest_v_info["thumb_frame_urls"]), None),
                "latest_standard_url": standard_url,
                "latest_hq_video_status": latest_img.get("hqVideoStatus"),
                "latest_hq_photo_status": latest_img.get("hqPhotoStatus"),
                "latest_image_guid": latest_guid,
                "latest_buck_score": latest_buck_score,
                "latest_is_hd": latest_is_hd,
                "latest_hd_image_url": latest_hd_url,
                "latest_is_video": latest_v_info["is_video"],
                "latest_media_type": latest_v_info["media_type"],
                "latest_frame_count": latest_v_info["frame_count"],
                "latest_frame_urls": latest_v_info["frame_urls"],
                "latest_video_url": latest_v_info["video_url"],
                "temperature": latest_img.get("temperature"),
                "pressure": latest_img.get("pressure"),
                "pressure_tendency": latest_img.get("pressureTendency"),
                "wind_speed": latest_img.get("wind"),
                "wind_direction": latest_img.get("windDirection"),
                "moon_phase": latest_img.get("moonPhase"),
                # Capture statistics for the available history and the past 24 hours
                "last_positive_hit": latest_capture_time,
                "total_analyzed_captures": total_hits,
                "buck_hits_count": buck_hits_count,
                "doe_hits_count": doe_hits_count,
                "video_captures_count": video_captures_count,
                "video_24h_count": video_24h_count,
                "raw_buck_photos_count": raw_buck_photos_count,
                "raw_doe_photos_count": raw_doe_photos_count,
                "morning_hits": morning_hits,
                "evening_hits": evening_hits,
                "night_hits": night_hits,
                "midday_hits": midday_hits,
                "peak_window": peak_window,
                "captures_24h_count": captures_24h_count,
                "buck_hits_24h": buck_hits_24h,
                "doe_hits_24h": doe_hits_24h,
                "morning_24h": morning_24h,
                "evening_24h": evening_24h,
                "night_24h": night_24h,
                "midday_24h": midday_24h,
                "peak_window_24h": peak_window_24h,
                "recent_photos": recent_photos,
                "buck_photos": buck_photos,
                "doe_photos": doe_photos,
            }
            apply_tags(result[pdi])
        return result
