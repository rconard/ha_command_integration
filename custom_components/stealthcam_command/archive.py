"""Incremental media archive. Called only from the coordinator's executor."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import time
from urllib.parse import urlsplit

from PIL import Image
import requests

from .camera_api.client import apply_tags, vendor_record
from .media import MEDIA_HOST, S3_BUCKET, S3_HOST, _bucket_path, _download, MAX_PHOTO_BYTES
from .videos import APP, PAGE, _identity, _timestamp, _video, sync_videos

RESERVE = 512 * 1024 * 1024
FRAME_MS = 1500
MAX_PIXELS = 12_000_000
MAX_GIF = 48 * 1024 * 1024
VIDEO_FILES = frozenset({"video.mp4", "video.avi"})


def _clean(value):
    """Never retain temporary signatures, tokens or query credentials on disk."""
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    if isinstance(value, str) and ("?" in value or "#" in value):
        path = value.partition("?")[0].partition("#")[0]
        if (
            path.lstrip().lower().startswith(("https://", "http://", "/"))
            or ("/" in path and not re.search(r"\s", path))
            or re.search(r"[?&#](?:x-amz-[a-z0-9-]+|signature|token|access_token|api_?key)=", value, re.I)
        ):
            return path
    return value


def _room(root):
    if shutil.disk_usage(root).free < RESERVE + MAX_GIF:
        raise OSError("Archive paused: low disk space")


def _directory(root, relative):
    path = root
    for component in Path(relative).parts:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", component):
            raise ValueError("Invalid archive folder")
        path = path / component
        if path.is_symlink():
            raise OSError("Refusing symlink in archive")
        path.mkdir(exist_ok=True)
    return path


def _write(path, data):
    if path.is_symlink():
        raise OSError("Refusing archive symlink")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temporary = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _save_json(path, data):
    content = (json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
    if path.is_symlink():
        raise OSError("Refusing archive symlink")
    if not path.exists() or path.read_bytes() != content:
        _write(path, content)


def _existing(path):
    return not path.is_symlink() and path.is_file() and path.stat().st_size > 0


def _preview(folder):
    """Use source pixels, one independently optimized palette per frame."""
    target = folder / "preview.gif"
    if _existing(target):
        return True
    frames = []
    try:
        for i in (1, 2, 3):
            path = folder / f"frame_{i}.jpg"
            if not _existing(path):
                return False
            with Image.open(path, formats=["JPEG"]) as image:
                if image.width * image.height > MAX_PIXELS or (frames and image.size != frames[0].size):
                    return False
                frames.append(image.convert("RGB").quantize(colors=256, method=Image.Quantize.FASTOCTREE))
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as tmp:
            temp = Path(tmp.name)
            try:
                frames[0].save(tmp, format="GIF", save_all=True, append_images=frames[1:],
                               loop=0, duration=FRAME_MS, optimize=False, disposal=2)
                if tmp.tell() > MAX_GIF or target.is_symlink():
                    return False
                tmp.close()
                temp.replace(target)
            finally:
                temp.unlink(missing_ok=True)
        return True
    except (OSError, ValueError, Image.DecompressionBombError):
        return False
    finally:
        for frame in frames:
            frame.close()


def _detail(client, key):
    device, guid = key
    client.ensure_auth()
    try:
        with client.session.get(f"{APP}/api/v3/file-manager/images/{guid}/{device}",
                                timeout=(5, 10), allow_redirects=False) as response:
            if response.status_code == 200:
                record = response.json()
                if isinstance(record, dict) and _identity(record) == key:
                    return record
    except (requests.RequestException, ValueError):
        pass
    return None


VARIANTS = {
    "image": "photo", "thumbnail": "thumbnail", "hqImage": "hd",
    "hdImage": "hd", "colorizedImage": "colorized",
    "enhancedColorizedImage": "enhanced_colorized", "originalImage": "original",
    "highResImage": "high_res", "hiRes": "high_res",
}


def _assets(key, records):
    """Use only existing static links. Never create a URL or invoke a conversion."""
    device, guid = key
    files = {}
    unsupported = set()
    supported = set()
    relative = set()
    static_paths = set()
    video = any(_video(r) for r in records)
    seen = set()
    for record in records:
        for field, label in VARIANTS.items():
            urls = record.get(field + "Urls")
            candidates = list(urls) if isinstance(urls, list) else []
            candidates.append(record.get(field + "Url"))
            for url in candidates:
                if not isinstance(url, str) or not url:
                    continue
                try:
                    parts = urlsplit(url)
                except ValueError:
                    unsupported.add(field)
                    continue
                if parts.path.lower().endswith((".mp4", ".avi")):
                    continue  # Video orders go through the separate completion gate.
                # Detail responses can repeat an object from signed history as
                # a relative key. It is evidence only, never a download target.
                if url == parts.path and url.startswith((f"{device}/", f"/{device}/")):
                    relative.add((field, url.lstrip("/")))
                    continue
                match = re.fullmatch(re.escape(guid) + r"(?:_([0-9]{1,3}|hd|hq))?(?:_thumb)?\.(jpe?g|png)",
                                     parts.path.split("/")[-1], re.I)
                valid = ((parts.hostname == S3_HOST and _bucket_path(parts, device, guid))
                         or (parts.netloc.lower() == MEDIA_HOST and parts.scheme == "https"
                             and parts.path.startswith(f"/{device}/") and ".." not in parts.path))
                if not valid or not match:
                    unsupported.add(field)
                    continue
                supported.add(field)
                path = parts.path.removeprefix(S3_BUCKET) if parts.hostname == S3_HOST else parts.path
                static_paths.add(path.lstrip("/"))
                if parts.path in seen:
                    continue
                seen.add(parts.path)
                suffix = match[1]
                number = int(suffix) if suffix and suffix.isdigit() else None
                name = "frame" if video and label == "photo" and number else label
                if number:
                    name += f"_{number}"
                ext = "png" if match[2].lower() == "png" else "jpg"
                filename = f"{name}.{ext}"
                if filename in files:
                    filename = f"{name}_{hashlib.sha256(parts.path.encode()).hexdigest()[:10]}.{ext}"
                files[filename] = url
    # The detail response may also supply a viewer route for the same field.
    # Never fetch that route. Count the field as covered by its static objects.
    unmatched = {field for field, path in relative if path not in static_paths}
    return files, sorted((unsupported - supported) | unmatched)


def _actual_name(folder, name):
    if name.endswith(".png"):
        jpg = Path(name).with_suffix(".jpg").name
        if _existing(folder / jpg):
            return jpg
    return name


def _store_image(root, folder, filename, url, legacy_key):
    path = folder / filename
    if _existing(path):
        return True
    _room(root)
    legacy_name = filename.replace("frame_", "frame").replace("thumbnail.", "thumb.")
    legacy = root / f"{legacy_key}-{legacy_name}"
    if _existing(legacy) and legacy.stat().st_size <= MAX_PHOTO_BYTES:
        data = legacy.read_bytes()
    else:
        data = _download(url, frozenset(), path.suffix[1:])
    if not data:
        return False
    if path.suffix == ".png" and data.startswith(b"\xff\xd8\xff"):
        path = path.with_suffix(".jpg")
    _write(path, data)
    return True


def _new_folder(camera, key, record):
    stamp = _timestamp(record)
    date = stamp.strftime("%Y/%m/%d/%H-%M-%S") if stamp else "undated"
    name = re.sub("[^A-Za-z0-9_-]+", "_", camera["name"]).strip("_")[:48] or "Camera"
    return f"{name}_{key[0]}/{date}_{key[1]}"


def _read(folder):
    path = folder / "metadata.json"
    if path.is_symlink():
        raise OSError("Refusing metadata symlink")
    return json.loads(path.read_text(encoding="utf8")) if path.exists() else {}


def _files(folder):
    return sorted((p for p in folder.iterdir() if (p.suffix in (".jpg", ".png", ".gif") or p.name in VIDEO_FILES)
                   and _existing(p)), key=lambda p: (p.name != "preview.gif", p.stem != "hd",
                                                      p.stem != "photo", not p.stem.startswith("frame_"), p.name))


class Archive:
    """The index maps stable cloud identities to immutable relative paths."""

    def __init__(self, root, db, client, cameras, workers, analysis=None):
        self.analysis = analysis
        self.workers = workers
        self.root = root
        self.db = db
        self.client = client
        self.devices = {str(c["id"]): (pdi, c) for pdi, c in cameras.items()}
        self.sources = {}
        self.paths = {}
        self.older = []
        self.older_offset = None
        self.video_retry = False
        self.history_status = "complete"
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS captures(
                device TEXT, guid TEXT, folder TEXT NOT NULL, pending INTEGER DEFAULT 1,
                attempted REAL DEFAULT 0, images INTEGER DEFAULT 0, gifs INTEGER DEFAULT 0,
                clips INTEGER DEFAULT 0, details INTEGER DEFAULT 0,
                PRIMARY KEY(device,guid));
            CREATE INDEX IF NOT EXISTS work ON captures(pending,attempted);
            CREATE TABLE IF NOT EXISTS progress(id INTEGER PRIMARY KEY, offset INTEGER, resume REAL);
            CREATE TEMP TABLE IF NOT EXISTS live_history(
                device TEXT, guid TEXT, PRIMARY KEY(device,guid));
        """)
        self._migrate()

    def _migrate(self):
        """Revisit old link failures only when the signed history page is available."""
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version >= 2:
            return
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if version == 0:
                self.db.execute("ALTER TABLE captures ADD COLUMN unsupported INTEGER DEFAULT 0")
                self.db.execute("ALTER TABLE captures ADD COLUMN missing INTEGER DEFAULT 0")
            self.db.execute("ALTER TABLE captures ADD COLUMN wait_for_history INTEGER DEFAULT 0")
            self.db.execute("""UPDATE captures SET pending=1,attempted=0,wait_for_history=1
                               WHERE pending=1 OR unsupported=1""")
            self.db.execute("DELETE FROM progress WHERE id=1")
            self.db.execute("PRAGMA user_version=2")

    def folder(self, key, record=None):
        if key not in self.paths:
            row = self.db.execute("SELECT folder FROM captures WHERE device=? AND guid=?", key).fetchone()
            if not row:
                relative = _new_folder(self.devices[key[0]][1], key, record or {})
                self.db.execute("INSERT INTO captures(device,guid,folder) VALUES(?,?,?)", (*key, relative))
            else:
                relative = row[0]
            self.paths[key] = _directory(self.root, relative)
        return self.paths[key]

    def video_path(self, key, record, extension="mp4"):
        if extension not in ("mp4", "avi"):
            raise ValueError("Unknown video format")
        path = self.folder(key, record) / f"video.{extension}"
        if extension == "avi":
            return path
        old = self.root / "videos" / f"{key[0]}-{key[1]}.mp4"
        if not path.exists() and not old.parent.is_symlink() and _existing(old):
            _room(self.root)
            if not path.is_symlink():
                path.hardlink_to(old)
        return path

    def catalog(self):
        offset, resume = self.db.execute(
            "SELECT offset,resume FROM progress WHERE id=1").fetchone() or (0, 0)
        first = self.client.capture_page
        # Probe past even a short first page. Some accounts have a lower page cap.
        if first and time.time() >= resume:
            offset = max(1, len(first)) if not offset else offset
            page = self.client.history_page(offset, PAGE)
            if page is not None:
                self.older = page
                if page and _identity(page[0]) != _identity(first[0]):
                    self.older_offset = offset
                    self.history_status = "scanning"
                    # Keep this page's signed URLs available until each new item
                    # has had a transfer attempt. Never serialize signed URLs.
                    unseen = any(
                        not self.db.execute(
                            "SELECT 1 FROM captures WHERE device=? AND guid=? AND attempted>0", key
                        ).fetchone()
                        for row in page if (key := _identity(row)) and key[0] in self.devices
                    )
                    if not unseen:
                        offset += len(page)
                    resume = 0
                else:
                    offset, resume = 0, time.time() + 86400
                self.db.execute("INSERT OR REPLACE INTO progress VALUES(1,?,?)", (offset, resume))
            else:
                self.history_status = "retry"
        for source, rows in (("latest", [c["vendor_capture"] for _, c in self.devices.values()]),
                             ("history", first), ("history", self.older)):
            for record in rows:
                key = _identity(record)
                if key and key[0] in self.devices:
                    self.sources.setdefault(key, {})[source] = record
        for key, sources in self.sources.items():
            self._catalog_capture(key, sources)
        self.db.commit()

    def offer_history(self, rows):
        """Use fresh pages already read by the order watcher to repair missing files."""
        for record in rows:
            key = _identity(record)
            if not key or key[0] not in self.devices or "history" in self.sources.get(key, {}):
                continue
            if self.db.execute(
                "SELECT 1 FROM captures WHERE device=? AND guid=? AND pending=1", key
            ).fetchone():
                sources = self.sources.setdefault(key, {})
                sources["history"] = record
                self._catalog_capture(key, sources)
        self.db.commit()

    def _catalog_capture(self, key, sources):
        folder = self.folder(key, next(iter(sources.values())))
        before = _read(folder)
        doc = _clean(before)
        doc.update({name: _clean(vendor_record(record)) for name, record in sources.items()})
        camera = self.devices[key[0]][1]
        source_guid = next(iter(sources.values())).get("imageGuid") or key[1]
        tags = self.client.cloud_tags.get(source_guid, [])
        if tags or "vendor_tags" not in doc:
            doc["vendor_tags"] = tags
        doc.setdefault("first_seen", datetime.now(timezone.utc).isoformat())
        # Distinguish current telemetry at discovery from conditions at capture.
        if "observed_status" not in doc and camera.get("vendor_status"):
            doc["observed_status"] = _clean(vendor_record(camera["vendor_status"]))
        doc.setdefault("camera_name", camera["name"])
        doc["device_id"], doc["guid"] = key
        processing = str(doc.get("detail", {}).get("recognitionStatus", "")).lower()
        if processing in ("pending", "processing", "queued", "requested", "inprogress"):
            doc["refresh_detail"] = True
        if doc != before or not doc.get("files") or any(
            not _existing(folder / path.name) for path in map(Path, doc.get("files", []))
        ):
            if before and doc != before:
                doc["refresh_detail"] = True
            _save_json(folder / "metadata.json", doc)
            self.db.execute(
                "UPDATE captures SET pending=1,attempted=CASE WHEN ? THEN 0 ELSE attempted END "
                "WHERE device=? AND guid=?", (doc != before, *key)
            )

    def _retain_video_page(self):
        """Give a busy page another polling budget without blocking history forever."""
        if self.older_offset is None:
            return
        # The second cursor stores the page and when ordinary scanning resumes.
        if not self.video_retry:
            self.db.execute("DELETE FROM progress WHERE id=2")
            return
        marker = self.db.execute("SELECT offset,resume FROM progress WHERE id=2").fetchone()
        now = time.time()
        if not marker or marker[0] != self.older_offset:
            self.db.execute("INSERT OR REPLACE INTO progress VALUES(2,?,?)",
                            (self.older_offset, now + 3600))
        elif now >= marker[1]:
            self.db.execute("DELETE FROM progress WHERE id=2")
            return
        self.db.execute("UPDATE progress SET offset=?,resume=0 WHERE id=1", (self.older_offset,))

    def _mark_ready(self, key, doc):
        if not self.analysis:
            return
        from .analysis.ledger import ready
        self.db.execute("SAVEPOINT optional_analysis")
        try:
            ready(self.db, self.analysis, key, self.devices[key[0]][0], doc)
        except (sqlite3.Error, KeyError, TypeError, AttributeError, ValueError, OverflowError):
            self.db.execute("ROLLBACK TO optional_analysis")
            logging.getLogger(__name__).warning("Could not index capture for optional analysis")
        finally:
            self.db.execute("RELEASE optional_analysis")

    def process(self, key, deadline):
        folder = self.folder(key)
        doc = _read(folder)
        pdi, _ = self.devices[key[0]]
        fresh = self.sources.get(key, {})
        sources = list(fresh.values())
        # A completed clip may be found outside the current photo history page.
        # Reconcile local files without replacing previously verified coverage
        # with the relative-only links from a detail response.
        awaiting_history = bool(doc.get("history")) and "history" not in fresh
        if not awaiting_history and (
            not doc.get("detail") or not sources or doc.get("missing")
            or doc.get("refresh_detail") or doc.get("unsupported_fields")
        ):
            detail = _detail(self.client, key)
            if detail:
                doc["detail"] = _clean(vendor_record(detail))
                doc.pop("refresh_detail", None)
                sources.append(detail)
        if awaiting_history:
            assets, unsupported = {}, doc.get("unsupported_fields", [])
        else:
            assets, unsupported = _assets(key, sources)
        expected = set(doc.get("expected", [])) | set(assets)
        legacy_key = hashlib.sha256(f"{pdi}:{key[1]}".encode()).hexdigest()
        transfers = []
        for name, url in assets.items():
            if time.monotonic() >= deadline:
                break
            if not _existing(folder / _actual_name(folder, name)):
                transfers.append(self.workers.submit(
                    _store_image, self.root, folder, name, url, legacy_key
                ))
        for transfer in transfers:
            transfer.result()
        expected = {_actual_name(folder, name) for name in expected}
        if all(f"frame_{i}.jpg" in expected for i in (1, 2, 3)):
            expected.add("preview.gif")
            if time.monotonic() < deadline:
                _room(self.root)
                _preview(folder)
        files = _files(folder)
        clips = VIDEO_FILES.intersection(p.name for p in files)
        expected.update(clips)
        doc["expected"] = sorted(expected)
        doc["files"] = [p.name for p in files]
        doc["missing"] = sorted(expected.difference(doc["files"]))
        doc["unsupported_fields"] = unsupported
        if not doc.get("detail"):
            doc["detail_status"] = "unavailable"
        else:
            doc["detail_status"] = "saved"
        _save_json(folder / "metadata.json", doc)
        images = sum(p.suffix in (".jpg", ".png") for p in files)
        # Unsupported routes stay visible. Do not poll paid or unknown endpoints.
        pending = bool(doc["missing"] or doc.get("refresh_detail") or not images or not doc.get("detail"))
        wait = pending and (bool(doc.get("history")) or not fresh)
        self.db.execute("""UPDATE captures SET pending=?,attempted=?,images=?,gifs=?,clips=?,details=?,
                           unsupported=?,missing=?,wait_for_history=? WHERE device=? AND guid=?""",
                        (pending, time.time(), images, "preview.gif" in doc["files"],
                         len(clips), bool(doc.get("detail")),
                         bool(unsupported), len(doc["missing"]), wait, *key))
        self._mark_ready(key, doc)
        self.db.commit()

    def run(self, deadline):
        if not self.devices:
            return
        self._retain_video_page()
        # Signed links exist only in this refresh. Keep the set of eligible
        # identities in a temporary table, never the URLs themselves.
        self.db.execute("DELETE FROM live_history")
        self.db.executemany(
            "INSERT INTO live_history VALUES(?,?)",
            (key for key, source in self.sources.items() if "history" in source),
        )
        for _, camera in self.devices.values():
            for clip in camera.get("saved_videos", []):
                key = str(camera["id"]), clip["guid"]
                if key in self.sources:
                    # The video watcher can find a signed record outside either
                    # photo page. Merge that record through the same sanitizer.
                    self._catalog_capture(key, self.sources[key])
                self.db.execute("UPDATE captures SET pending=1,attempted=0,wait_for_history=0 "
                                "WHERE device=? AND guid=?",
                                key)
        self.db.commit()
        # Leave missing cameras' work intact without letting it consume this poll.
        placeholders = ",".join("?" for _ in self.devices)
        queued = self.db.execute(
            f"""SELECT device,guid FROM captures
                WHERE pending=1 AND device IN ({placeholders})
                  AND (wait_for_history=0 OR (device,guid) IN live_history)
                ORDER BY attempted, missing=0, rowid LIMIT 60""",
            tuple(self.devices),
        ).fetchall()
        if not queued:
            return
        # Look up new feed captures independently of the bounded history queue.
        # Failed transfers get their next turn in attempted order like any retry.
        current = []
        for row in self.client.capture_page:
            key = _identity(row)
            if key and key[0] in self.devices and key in self.paths and self.db.execute(
                "SELECT 1 FROM captures WHERE device=? AND guid=? AND pending=1 AND attempted=0",
                key,
            ).fetchone():
                current.append(key)
                if len(current) == 10:
                    break
        for key in list(dict.fromkeys([*current, *queued]))[:60]:
            if time.monotonic() >= deadline:
                break
            self.process(key, deadline)

    def publish(self):
        for device, (_, camera) in self.devices.items():
            counts = self.db.execute("""SELECT count(*),sum(pending),sum(images),sum(gifs),
                                        sum(clips),sum(details),sum(unsupported),sum(missing) FROM captures WHERE device=?""",
                                     (device,)).fetchone()
            camera["archive"] = dict(zip(("captures", "pending", "images", "gifs", "videos", "details",
                                          "unsupported_records", "missing_files"),
                                         (n or 0 for n in counts), strict=True))
            camera["archive"]["history"] = self.history_status
            camera["cache_status"] = "partial" if counts[1] or counts[6] else ("ready" if counts[0] else "empty")
            camera["cached_stills"] = 0
            camera["cache_expected"] = camera["cache_unsupported"] = 0
            camera["archive_details"] = {}
            feed_details = {}
            for guid in camera.get("capture_feed", {}):
                path = self.paths.get((device, guid.lower()))
                if path:
                    feed_details[guid] = _read(path).get("detail", {})
            if camera.get("capture_feed"):
                apply_tags(camera, feed_details)
            for record in [*camera["recent_photos"], camera]:
                latest = record is camera
                guid = record.get("latest_image_guid" if latest else "guid")
                key = (device, str(guid).lower())
                if key not in self.paths:
                    continue
                folder = self.paths[key]
                files = [str(p) for p in _files(folder)]
                prefix = "latest_" if latest else ""
                record[prefix + "local_files"] = files
                record[prefix + "metadata_file"] = str(folder / "metadata.json")
                record[prefix + "preferred_file"] = next((f for f in files if f.endswith((".gif", ".jpg", ".png"))), None)
                if not latest:
                    doc = _read(folder)
                    record["archive_missing"] = doc.get("missing", [])
                    record["archive_unsupported"] = doc.get("unsupported_fields", [])
                    camera["archive_details"][guid] = doc.get("detail", {})
                    camera["cached_stills"] += sum(f.endswith((".jpg", ".png")) for f in files)
                    camera["cache_expected"] += sum(f.endswith((".jpg", ".png")) for f in doc.get("expected", []))
                    camera["cache_unsupported"] += bool(doc.get("unsupported_fields"))
                    event = camera.get("capture_feed", {}).get(guid)
                    if event is not None:
                        event["metadata_file"] = record["metadata_file"]
                        event["preferred_file"] = record["preferred_file"]


def sync_archive(client, cameras, root, state_file, analysis=None):
    root = Path(root)
    if root.is_symlink() or root.parent.is_symlink():
        raise OSError("Invalid archive directory")
    root.mkdir(parents=True, exist_ok=True)
    _room(root)
    index = Path(state_file).with_suffix(".sqlite3")
    if any(Path(str(index) + suffix).is_symlink() for suffix in ("", "-journal", "-shm", "-wal")):
        raise OSError("Invalid archive index")
    with closing(sqlite3.connect(index)) as db, ThreadPoolExecutor(max_workers=4) as workers:
        archive = Archive(root, db, client, cameras, workers, analysis)
        archive.catalog()
        sync_videos(client, cameras, root, state_file, archive=archive)
        archive.run(time.monotonic() + 35)
        archive.publish()
