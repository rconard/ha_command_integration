"""Executor-only archive validation and in-memory Gemini request assembly."""

import base64
import hashlib
import json
import os
import re
import stat
import uuid
from io import BytesIO

from PIL import Image

from ..archive import MAX_PIXELS, _save_json
from ..archive import _room as check_storage
from ..media import MAX_PHOTO_BYTES
from .ledger import source
from .observation import MODEL, PROMPT_VERSION, parameters


def folder_for(root, relative, guid):
    # Reuse the archive path restrictions without creating missing directories.
    if (
        root.is_symlink()
        or root.parent.is_symlink()
        or not re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)+", relative)
    ):
        raise ValueError("Unsafe archive root or folder")
    folder = root
    for part in relative.split("/"):
        folder = folder / part
        if folder.is_symlink() or not folder.is_dir():
            raise ValueError("Unsafe capture directory")
    if not folder.name.endswith("_" + guid):
        raise ValueError("Capture identity mismatch")
    return folder


def read_file(path, limit):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Missing or unsafe file")
    with os.fdopen(
        os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)), "rb"
    ) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
            raise ValueError("Invalid archive file")
        data = stream.read(limit + 1)
        if len(data) != info.st_size:
            raise ValueError("Changed during read")
        return data


def clean_jpeg(data):
    """Allow baseline JPEG scan and coding tables only. Verify every decoded pixel."""
    with Image.open(BytesIO(data), formats=["JPEG"]) as im:
        if im.width * im.height > MAX_PIXELS or im.getexif().get(274, 1) != 1:
            raise ValueError("Unsupported dimensions or orientation")
        rgb = im.convert("RGB")
    pos = 2
    out = bytearray(data[:2])
    while pos + 4 <= len(data) and data[pos] == 255:
        marker = data[pos + 1]
        length = int.from_bytes(data[pos + 2 : pos + 4], "big")
        end = pos + length + 2
        if length < 2 or end > len(data):
            break
        if marker == 218:
            scan = end
            while True:
                scan = data.index(b"\xff", scan)
                code = data[scan + 1]
                if code == 217:
                    out.extend(data[pos : scan + 2])
                    with Image.open(BytesIO(out), formats=["JPEG"]) as check:
                        if (
                            check.size != rgb.size
                            or check.convert("RGB").tobytes() != rgb.tobytes()
                        ):
                            raise ValueError("Pixels changed")
                    small = rgb.resize((32, 18))
                    color = sum(
                        max(p) - min(p)
                        for p in (small.getpixel((x, y)) for x in range(32) for y in range(18))
                    )
                    return bytes(out), rgb.size, "color" if color >= 1728 else "monochrome"
                if code != 0 and not 208 <= code <= 215:
                    raise ValueError("Unsupported scan")
                scan += 2
        if marker in (192, 196, 219, 221):
            out.extend(data[pos:end])
        elif marker != 254 and not 224 <= marker <= 239:
            break
        pos = end
    raise ValueError("Unsupported JPEG")


def archived(folder):
    return any(os.path.lexists(folder / name) for name in ("gemini.json", "analysis.json"))


def prepare(root, job, options, camera, media_alias="local"):
    """Return transient wire bytes separately from the credential-free archive record."""
    folder = folder_for(root, job["folder"], job["guid"])
    if archived(folder):
        return None
    check_storage(root)
    doc = json.loads(read_file(folder / "metadata.json", 4 * 1024 * 1024))
    info = source(doc, (job["device"], job["guid"]))
    if not info or info[0].isoformat() != job["local_time"] or len(info[1]) != job["frames"]:
        raise ValueError("Capture changed")
    modes, files, images = set(), [], []
    for name in info[1]:
        blob = read_file(folder / name, MAX_PHOTO_BYTES)
        try:
            data, size, mode = clean_jpeg(blob)
        except (OSError, Image.DecompressionBombError, SyntaxError) as err:
            raise ValueError("Invalid JPEG") from err
        modes.add(mode)
        files.append(
            {
                "file": name,
                "bytes": len(data),
                "width": size[0],
                "height": size[1],
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
        images.append(
            {
                "inlineData": {
                    "mimeType": "image/jpeg",
                    "data": base64.b64encode(data).decode("ascii"),
                }
            }
        )
        del blob, data
    mode = modes.pop() if len(modes) == 1 else "mixed"
    region = options["regions"].get(job["device"], options["region"])
    params = parameters(job["local_time"], region, mode, len(images))
    content = params["contents"][0]
    payload = {**params, "contents": [{**content, "parts": [*content["parts"], *images]}]}
    body = BytesIO()
    for chunk in json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).iterencode(payload):
        body.write(chunk.encode("utf-8"))
    relative = folder.relative_to(root.parent.parent).as_posix()
    media = f"media-source://media_source/{media_alias}/{relative}"
    preview = "preview.gif" if "preview.gif" in doc["files"] else info[1][0]
    return body.getvalue(), {
        "version": 2,
        "request_id": uuid.uuid4().hex,
        "capture": {
            "camera": camera,
            "camera_id": job["device"],
            "capture_id": job["guid"],
            "captured_at": job["local_time"],
            "first_seen": doc["first_seen"],
            "frames": job["frames"],
            "preview": media + "/" + preview,
            # Home Assistant serves images/videos through Media Source, never JSON.
            "record": relative + "/analysis.json",
        },
        "request": {
            "model": MODEL,
            "prompt_version": PROMPT_VERSION,
            "service": "generateContent",
            "api_version": "v1beta",
            "parameters": params,
            "attachments": files,
        },
    }


def publish(root, relative, record):
    folder = folder_for(root, relative, record["capture"]["capture_id"])
    path = folder / "analysis.json"
    if archived(folder):
        if (
            not os.path.lexists(folder / "gemini.json")
            and json.loads(read_file(path, 4 * 1024 * 1024)) == record
        ):
            return False
        raise ValueError("Existing observation conflicts with pending save")
    check_storage(root)
    _save_json(path, record)
    return True
