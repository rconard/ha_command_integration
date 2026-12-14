"""Durable readiness and one reservation per account/camera/capture.

All methods doing I/O run in an executor. Transactions never span an AI call.
The containing database belongs to one camera account.
"""

import json
import sqlite3
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

DAY = 86400
PAUSE_ERRORS = frozenset({"rate_limited", "invalid_key", "model_unavailable", "request_rejected"})
FRAMES = ("frame_1.jpg", "frame_2.jpg", "frame_3.jpg")
STILL = ("photo.jpg",)


@contextmanager
def connect(path):
    if not path.is_file() or any(
        Path(str(path) + s).is_symlink() for s in ("", "-journal", "-wal", "-shm")
    ):
        raise OSError("Archive index unavailable")
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        with db:
            yield db


def initialize(path, expected=None):
    """Only a confirmed options flow may initialize an analysis ledger."""
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("SELECT device, guid FROM captures LIMIT 0")
        if expected:
            verify(db, expected)
            # Do not recreate a missing table and reset an approved allowance.
            db.execute("SELECT day,request,first_seen,save_after FROM ai_jobs LIMIT 0")
            db.execute("SELECT key_id,reason,retry_after FROM ai_pauses LIMIT 0")
            return expected
        db.execute("""CREATE TABLE IF NOT EXISTS ai_version(
                   id INTEGER PRIMARY KEY, token TEXT NOT NULL, revision INTEGER NOT NULL)""")
        db.execute("INSERT OR IGNORE INTO ai_version VALUES(1,?,0)", (uuid.uuid4().hex,))
        db.execute("""CREATE TABLE IF NOT EXISTS ai_jobs(
            device TEXT, guid TEXT, window TEXT, captured REAL, local_time TEXT,
            frames INTEGER, status TEXT, request TEXT UNIQUE, day TEXT, started REAL,
            completion TEXT, images INTEGER, prompt INTEGER, inputs INTEGER, cached INTEGER,
            thinking INTEGER, output INTEGER, nusd INTEGER,
            person INTEGER, animal INTEGER, first_seen REAL, save_after REAL,
            PRIMARY KEY(device,guid))""")
        # Keep older offline ledger transfers usable. Their existing reservations
        # still count. Queued rows without a discovery timestamp cannot be sent.
        columns = {row[1] for row in db.execute("PRAGMA table_info(ai_jobs)")}
        for column in ("first_seen", "save_after"):
            if column not in columns:
                db.execute(f"ALTER TABLE ai_jobs ADD COLUMN {column} REAL")
        db.execute("""CREATE TABLE IF NOT EXISTS ai_pauses(
            key_id TEXT PRIMARY KEY NOT NULL, reason TEXT NOT NULL, retry_after REAL)""")
        db.execute("CREATE INDEX IF NOT EXISTS ai_ready ON ai_jobs(status,captured)")
        db.execute(
            "CREATE INDEX IF NOT EXISTS ai_recent ON ai_jobs(started) WHERE request IS NOT NULL"
        )
        db.execute("CREATE INDEX IF NOT EXISTS ai_day ON ai_jobs(day)")
        db.execute(
            "CREATE INDEX IF NOT EXISTS ai_unsaved ON ai_jobs(request) WHERE completion IS NOT NULL"
        )
        # A status transition also writes the usage for a completed attempt.
        # Let idle polls check one row instead of summing years of observations.
        for name, event in (
            ("insert", "INSERT"),
            ("status", "UPDATE OF status"),
            ("delete", "DELETE"),
        ):
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS ai_changed_{name} AFTER {event} ON ai_jobs
                BEGIN UPDATE ai_version SET revision=revision+1 WHERE id=1; END""")
        return db.execute("SELECT token FROM ai_version WHERE id=1").fetchone()[0]


def verify(db, token):
    row = db.execute("SELECT token,revision FROM ai_version WHERE id=1").fetchone()
    if not row or row[0] != token:
        raise ValueError("Accounting ledger changed")
    return row[1]


def source(doc, key):
    """Only an identified, time-stamped exposure with unambiguous media is eligible."""
    from ..videos import _identity, _video

    if (str(doc.get("device_id")), doc.get("guid")) != key:
        return None
    records = [doc[k] for k in ("detail", "latest", "history") if doc.get(k)]
    if not records or any(_identity(r) != key for r in records):
        return None
    stamps = [
        datetime.fromisoformat(r["createdDateTime"]) for r in records if r.get("createdDateTime")
    ]
    if not stamps or not stamps[0].tzinfo or any(s != stamps[0] for s in stamps):
        return None
    files = set(doc["files"])
    video = any(_video(r) for r in records)
    if video:
        if {n for n in files.union(doc.get("expected", [])) if n.startswith("frame_")} != set(
            FRAMES
        ):
            return None
        names = FRAMES
    elif any(
        str(r.get("type")).lower() in ("photo", "cameraphoto") or r.get("isVideo") is False
        for r in records
    ) and not any(n.startswith(("frame_", "photo_")) for n in files.union(doc.get("expected", []))):
        names = STILL
    else:
        return None
    if set(names) <= files:
        return stamps[0], names
    return None


def ready(db, options, key, pdi, doc):
    """Called in the archive transaction, including when unrelated details are pending."""
    if options["cameras"].get(str(pdi)) != key[0]:
        return
    verify(db, options["ledger"])
    info = source(doc, key)
    if not info:
        return
    stamp, names = info
    first = datetime.fromisoformat(doc["first_seen"])
    if (
        not first.tzinfo
        or min(stamp.timestamp(), first.timestamp()) < options["since"]
        or abs(stamp.timestamp() - first.timestamp()) >= DAY
        or ("previews" if len(names) == 3 else "photos") not in options["kinds"]
    ):
        return
    db.execute(
        """INSERT OR IGNORE INTO ai_jobs
        (device,guid,window,captured,first_seen,local_time,frames,status)
        VALUES(?,?,?,?,?,?,?,'ready')""",
        (
            *key,
            options["window"],
            stamp.timestamp(),
            first.timestamp(),
            stamp.isoformat(),
            len(names),
        ),
    )


def day_of(now):
    return now.date().isoformat()


def allowed(db, now, limit, key_id=None):
    pause = db.execute(
        """SELECT reason FROM ai_pauses
        WHERE key_id=? AND (retry_after IS NULL OR retry_after>?)""",
        (key_id, now.timestamp()),
    ).fetchone()
    if pause:
        return pause[0]
    last = db.execute("SELECT max(day) FROM ai_jobs").fetchone()[0]
    today = day_of(now)
    if last and last > today:
        return "clock_changed"
    if db.execute("SELECT count(*) FROM ai_jobs WHERE day=?", (today,)).fetchone()[0] >= limit:
        return "daily_limit"
    recent = db.execute("""SELECT status,started FROM ai_jobs WHERE request IS NOT NULL AND started IS NOT NULL
                        ORDER BY started DESC LIMIT 3""").fetchall()
    if (
        len(recent) == 3
        and all(r["status"] in ("unknown", "failed", "reserved") for r in recent)
        and recent[0]["started"] > now.timestamp() - 3600
    ):
        return "failure_backoff"
    return None


def next_job(path, options, now, last_device, devices=None):
    with connect(path) as db:
        verify(db, options["ledger"])
        db.execute(
            "UPDATE ai_jobs SET status='retired' WHERE status='ready' AND window!=?",
            (options["window"],),
        )
        db.execute(
            """UPDATE ai_jobs SET status='expired' WHERE status='ready'
            AND (first_seen IS NULL OR captured IS NULL OR min(captured,first_seen)<=?)""",
            (now.timestamp() - DAY,),
        )
        reason = allowed(db, now, options["limit"], options.get("destination", {}).get("key_id"))
        if reason:
            return None, reason
        # A device can be temporarily missing. Let its jobs age out normally
        # without blocking work for other cameras that are still authorized.
        clause = ""
        if devices is not None:
            if not devices:
                return None, "camera_unavailable"
            clause = " AND a.device IN (" + ",".join("?" for _ in devices) + ")"
        row = db.execute(
            f"""SELECT a.*,c.folder FROM ai_jobs a JOIN captures c USING(device,guid)
            WHERE status='ready' AND max(captured,first_seen)<=? AND window=? {clause}
            ORDER BY CASE WHEN device > ? THEN 0 ELSE 1 END, device, captured, guid LIMIT 1""",
            (now.timestamp(), options["window"], *(devices or ()), last_device or ""),
        ).fetchone()
        return (dict(row) if row else None), None


def skip(path, job, reason):
    with connect(path) as db:
        db.execute(
            "UPDATE ai_jobs SET status=? WHERE device=? AND guid=? AND status='ready'",
            (reason, job["device"], job["guid"]),
        )


def reserve(path, job, options, now, request, recovery=None):
    """Recheck the deadline and cap under the write lock, after staging."""
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        verify(db, options["ledger"])
        if allowed(db, now, options["limit"], options.get("destination", {}).get("key_id")):
            return False
        updated = db.execute(
            """UPDATE ai_jobs SET status='reserved',request=?,day=?,started=?,completion=?
            WHERE device=? AND guid=? AND status='ready' AND window=?
            AND min(captured,first_seen)>? AND max(captured,first_seen)<=?""",
            (
                request,
                day_of(now),
                now.timestamp(),
                json.dumps(recovery) if recovery else None,
                job["device"],
                job["guid"],
                options["window"],
                now.timestamp() - DAY,
                now.timestamp(),
            ),
        )
        return updated.rowcount == 1


def recover(path, token):
    """On cold start, surface interrupted requests without submitting them again."""
    with connect(path) as db:
        verify(db, token)
        db.execute("UPDATE ai_jobs SET status='unknown' WHERE status='reserved'")


def finish(path, record, options=None):
    """Persist the response until sidecar publication succeeds, even after a crash."""
    usage = record["usage"]
    with connect(path) as db:
        obs = record.get("observation", {})
        updated = db.execute(
            """UPDATE ai_jobs SET status=?,completion=?,images=?,prompt=?,inputs=?,cached=?,thinking=?,output=?,nusd=?,person=?,animal=?
            WHERE request=? AND status='reserved'""",
            (
                record["status"],
                json.dumps(record, ensure_ascii=False, allow_nan=False),
                usage["image_tokens"],
                usage["text_tokens"],
                usage["input_tokens"],
                usage["cached_tokens"],
                usage["thinking_tokens"],
                usage["output_tokens"],
                usage["cost_nusd"],
                obs.get("person") == "present",
                obs.get("animal") == "present",
                record["request_id"],
            ),
        )
        if not updated.rowcount:
            raise ValueError("Missing reservation")
        reason = record.get("error")
        if reason in PAUSE_ERRORS:
            # Persist the stop condition and usage atomically. A key rotation
            # creates a new random credential ID and requires fresh consent.
            key_id = options["destination"]["key_id"]
            retry_after = None
            if reason == "rate_limited":
                retry_after = datetime.fromisoformat(record["completed_at"]).timestamp() + 3600
            db.execute(
                "INSERT OR REPLACE INTO ai_pauses(key_id,reason,retry_after) VALUES(?,?,?)",
                (key_id, reason, retry_after),
            )


def pending_save(path, token, now=None):
    with connect(path) as db:
        verify(db, token)
        row = db.execute(
            """SELECT folder,completion FROM ai_jobs JOIN captures USING(device,guid)
            WHERE completion IS NOT NULL AND status!='reserved'
            AND (save_after IS NULL OR save_after<=?) LIMIT 1""",
            ((now or datetime.now(timezone.utc)).timestamp(),),
        ).fetchone()
        if row:
            return row["folder"], json.loads(row["completion"])
    return None


def defer_save(path, request, now):
    """Keep a conflicting result in SQLite. Retry local publication only."""
    with connect(path) as db:
        db.execute(
            "UPDATE ai_jobs SET save_after=? WHERE request=? AND completion IS NOT NULL",
            (now.timestamp() + 3600, request),
        )
        db.execute("UPDATE ai_version SET revision=revision+1 WHERE id=1")


def saved(path, request):
    with connect(path) as db:
        updated = db.execute(
            """UPDATE ai_jobs SET completion=NULL,save_after=NULL
            WHERE request=? AND completion IS NOT NULL""",
            (request,),
        )
        if updated.rowcount:
            db.execute("UPDATE ai_version SET revision=revision+1 WHERE id=1")
        return updated.rowcount == 1


def snapshot(path, options, now, previous=None):
    """Read lifetime counters. Sum only Google-reported usage."""
    with connect(path) as db:
        db.execute("BEGIN")
        revision = verify(db, options["ledger"])
        today = day_of(now)
        stamp = (options["ledger"], revision, today, options["limit"])
        if previous and previous.get("_stamp") == stamp:
            return previous
        values = dict(
            db.execute(
                """SELECT count(request) attempts,
            count(*) FILTER(WHERE day=:today) today,
            count(*) FILTER(WHERE status='ready') queued,
            count(save_after) save_conflicts,
            count(*) FILTER(WHERE status='expired') expired,
            count(*) FILTER(WHERE status IN ('invalid','failed','unknown','reserved')) failed,
            count(request)-count(nusd) unmetered,
            count(nusd) FILTER(WHERE day=:today) metered_today,
            count(request) FILTER(WHERE substr(day,1,7)=:month) attempted_month,
            count(nusd) FILTER(WHERE substr(day,1,7)=:month) metered_month,
            sum(images) image_tokens,
            sum(prompt) text_tokens,
            sum(cached) cached_tokens,
            coalesce(sum(inputs) FILTER(WHERE nusd IS NOT NULL),0) input_tokens,
            coalesce(sum(thinking) FILTER(WHERE nusd IS NOT NULL),0) thinking_tokens,
            coalesce(sum(output),0) output_tokens, coalesce(sum(nusd),0) cost,
            coalesce(sum(nusd) FILTER(WHERE day=:today),0) cost_today,
            coalesce(sum(nusd) FILTER(WHERE substr(day,1,7)=:month),0) cost_month,
            coalesce(sum(inputs+thinking+output) FILTER(WHERE day=:today),0) tokens_today
            FROM ai_jobs""",
                {"today": today, "month": today[:7]},
            ).fetchone()
        )
        values["_stamp"] = stamp
        values["remaining"] = max(0, options["limit"] - values["today"])
        values["tokens"] = (
            values["input_tokens"] + values["output_tokens"] + values["thinking_tokens"]
        )
        for k in ("cost", "cost_today", "cost_month"):
            values[k] /= 1_000_000_000
        values["cameras"] = {}
        for row in db.execute("""SELECT device, count(request) attempts, count(request)-count(nusd) unmetered,
            coalesce(sum(inputs+thinking+output),0) tokens, coalesce(sum(nusd),0) cost,
            max(captured) FILTER(WHERE person) last_person, max(captured) FILTER(WHERE animal) last_animal
            FROM ai_jobs GROUP BY device"""):
            item = dict(row)
            item["cost"] /= 1_000_000_000
            values["cameras"][row["device"]] = item
        return values
