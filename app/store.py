import json
import logging
import os
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Literal

INTERRUPTED_LINE = "Interrupted – the dashboard restarted"
SELF_UPDATED_LINE = "Dashboard restarted – self-update applied"
KEEP_CHECKS = 100


@dataclass
class Job:
    id: int
    kind: str
    target: str
    user: str
    status: str
    started_at: datetime | None
    finished_at: datetime | None
    log: str


@dataclass
class AuditEntry:
    id: int
    at: datetime
    user: str
    kind: str
    summary: str


def _migration_1(db: sqlite3.Connection) -> None:
    # The 0.1 schema; IF NOT EXISTS so an existing 0.1 database is adopted as is.
    db.execute(
        "CREATE TABLE IF NOT EXISTS check_results ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "checked_at TEXT NOT NULL, payload TEXT NOT NULL)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS jobs ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, "
        "target TEXT NOT NULL, user TEXT NOT NULL, status TEXT NOT NULL, "
        "started_at TEXT, finished_at TEXT, log TEXT NOT NULL DEFAULT '')"
    )


def _migration_2(db: sqlite3.Connection) -> None:
    db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    db.execute("CREATE TABLE settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
    db.execute(
        "CREATE TABLE sessions (token_hash TEXT PRIMARY KEY, data TEXT NOT NULL, "
        "created_at TEXT NOT NULL, last_seen TEXT NOT NULL)"
    )
    db.execute(
        "CREATE TABLE audit (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, "
        "user TEXT NOT NULL, kind TEXT NOT NULL, summary TEXT NOT NULL)"
    )


def _migration_3(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "kind TEXT NOT NULL CHECK(kind IN ('local','entra')), "
        "email TEXT NOT NULL, name TEXT NOT NULL, password_hash TEXT, totp_secret TEXT, "
        "totp_enabled INTEGER NOT NULL DEFAULT 0, totp_last_step INTEGER, "
        "recovery_codes TEXT NOT NULL DEFAULT '[]', role TEXT NOT NULL, "
        "role_pinned INTEGER NOT NULL DEFAULT 0, disabled INTEGER NOT NULL DEFAULT 0, "
        "must_change_password INTEGER NOT NULL DEFAULT 0, entra_tid TEXT, entra_oid TEXT, "
        "created_at TEXT NOT NULL, last_sign_in TEXT)"
    )
    db.execute("CREATE UNIQUE INDEX users_kind_email ON users (kind, lower(email))")
    db.execute(
        "CREATE UNIQUE INDEX users_entra ON users (entra_tid, entra_oid) "
        "WHERE entra_oid IS NOT NULL"
    )
    db.execute(
        "CREATE TABLE invites (token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, "
        "expires_at TEXT NOT NULL)"
    )
    db.execute(
        "CREATE TABLE auth_failures (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "scope TEXT NOT NULL, key TEXT NOT NULL, at TEXT NOT NULL)"
    )
    db.execute("CREATE INDEX auth_failures_lookup ON auth_failures (scope, key, at)")
    db.execute("ALTER TABLE sessions ADD COLUMN user_id INTEGER")
    db.execute("CREATE INDEX sessions_user ON sessions (user_id)")


def _migration_4(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE TABLE skips (id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL, "
        "kind TEXT NOT NULL CHECK(kind IN ('build','minor','major','mailcow')), "
        "value TEXT, until TEXT, user TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', "
        "created_at TEXT NOT NULL)"
    )
    db.execute("CREATE INDEX skips_key ON skips (key, kind)")


def _migration_5(db: sqlite3.Connection) -> None:
    # Profile photos (Microsoft or Gravatar), fetched and served by the dashboard itself.
    have = {row[1] for row in db.execute("PRAGMA table_info(users)")}
    for column in ("photo_etag", "photo_source", "photo_checked_at"):
        if column not in have:
            db.execute(f"ALTER TABLE users ADD COLUMN {column} TEXT")
    db.execute(
        "CREATE TABLE IF NOT EXISTS user_photos (user_id INTEGER PRIMARY KEY, "
        "content_type TEXT NOT NULL, data BLOB NOT NULL)"
    )


def _migration_6(db: sqlite3.Connection) -> None:
    # Each user's light/dark choice; NULL follows the system setting.
    if "theme" not in {row[1] for row in db.execute("PRAGMA table_info(users)")}:
        db.execute("ALTER TABLE users ADD COLUMN theme TEXT")


def _migration_7(db: sqlite3.Connection) -> None:
    # When each unused image was first seen; "before" marks those present at the first scan.
    db.execute(
        "CREATE TABLE IF NOT EXISTS image_unused (image_id TEXT PRIMARY KEY, "
        "first_seen TEXT NOT NULL, before INTEGER NOT NULL DEFAULT 0)"
    )


def _migration_8(db: sqlite3.Connection) -> None:
    # What each image was last run as, to name it once an update leaves it untagged.
    db.execute("CREATE TABLE IF NOT EXISTS image_names (image_id TEXT PRIMARY KEY, ref TEXT NOT NULL)")


MIGRATIONS: list[Callable[[sqlite3.Connection], None]] = [
    _migration_1, _migration_2, _migration_3, _migration_4, _migration_5, _migration_6,
    _migration_7, _migration_8]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _to_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _from_iso(value: str | None) -> datetime | None:
    if value is None:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


log = logging.getLogger(__name__)


class Store:
    def ping(self) -> bool:
        """True if the database answers a trivial query."""
        try:
            with self._lock:
                self._db.execute("SELECT 1").fetchone()
            return True
        except Exception as exc:
            log.warning("Health check: the database didn't answer (%s)", type(exc).__name__)
            return False

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def __init__(self, path: str) -> None:
        self.path = path
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        with self._lock:
            self._migrate()

    def _table_exists(self, name: str) -> bool:
        return self._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone() is not None

    def _migrate(self) -> None:
        # Judged before migration 1, which would create the 0.1 tables on a fresh database.
        upgraded = not self._table_exists("schema_version") and self._table_exists("jobs")
        # One transaction for creating schema_version and every pending migration, so a
        # failure part-way leaves nothing behind and the next start judges "upgraded" again.
        self._db.execute("BEGIN")
        try:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
            row = self._db.execute("SELECT version FROM schema_version").fetchone()
            current = row[0] if row else 0
            for number, migration in enumerate(MIGRATIONS, start=1):
                if number <= current:
                    continue
                if number == 3 and (current >= 2 or upgraded):
                    # Accounts arrive on a database that predates them: the first-run
                    # setup page must not open on an install that already has data.
                    self._db.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES ('existing_install', '1')"
                    )
                migration(self._db)
                if number == len(MIGRATIONS) and upgraded:
                    self._db.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES ('upgraded_from_0_1', '1')"
                    )
                self._db.execute("DELETE FROM schema_version")
                self._db.execute("INSERT INTO schema_version (version) VALUES (?)", (number,))
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    @contextmanager
    def write_tx(self):
        """Hold the lock and run one BEGIN IMMEDIATE transaction (write lock taken up
        front, so check-then-write is atomic across threads and processes)."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def sync_unused_images(self, ids: set[str], now: datetime) -> dict[str, tuple[datetime, bool]]:
        """Record which images are unused. New ids get first_seen=now; ids seen during the
        very first scan are flagged "before". Ids no longer in `ids` are dropped."""
        with self.write_tx() as db:
            known = {row[0]: (_from_iso(row[1]), bool(row[2])) for row in
                     db.execute("SELECT image_id, first_seen, before FROM image_unused")}
            first_scan = not known and db.execute(
                "SELECT 1 FROM meta WHERE key = 'images_scanned'").fetchone() is None
            for image_id in ids - known.keys():
                db.execute("INSERT INTO image_unused (image_id, first_seen, before) VALUES (?, ?, ?)",
                           (image_id, _to_iso(now), int(first_scan)))
                known[image_id] = (now, first_scan)
            for image_id in known.keys() - ids:
                db.execute("DELETE FROM image_unused WHERE image_id = ?", (image_id,))
            db.execute(
                "INSERT INTO meta (key, value) VALUES ('images_scanned', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (_to_iso(now),))
        return {image_id: known[image_id] for image_id in ids}

    def sync_image_names(self, seen: dict[str, str], present: set[str]) -> dict[str, str]:
        """Remember the ref each image in `seen` is run as, forget images no longer on the
        server, and return what's remembered for the images in `present`."""
        with self.write_tx() as db:
            db.executemany(
                "INSERT INTO image_names (image_id, ref) VALUES (?, ?) "
                "ON CONFLICT(image_id) DO UPDATE SET ref = excluded.ref",
                [(i, ref) for i, ref in seen.items() if i in present])
            rows = db.execute("SELECT image_id, ref FROM image_names").fetchall()
            gone = [(i,) for i, _ in rows if i not in present]
            db.executemany("DELETE FROM image_names WHERE image_id = ?", gone)
        return {i: ref for i, ref in rows if i in present}

    def image_names(self) -> dict[str, str]:
        with self._lock:
            return dict(self._db.execute("SELECT image_id, ref FROM image_names").fetchall())

    def forget_unused_images(self, ids: set[str]) -> None:
        if not ids:
            return
        with self.write_tx() as db:
            db.executemany("DELETE FROM image_unused WHERE image_id = ?", [(i,) for i in ids])

    def load_settings(self) -> dict[str, object]:
        with self._lock:
            rows = self._db.execute("SELECT name, value FROM settings").fetchall()
        return {name: json.loads(value) for name, value in rows}

    def save_settings(self, values: dict[str, object]) -> None:
        with self._lock, self._db:
            self._db.executemany(
                "INSERT INTO settings (name, value) VALUES (?, ?) "
                "ON CONFLICT(name) DO UPDATE SET value = excluded.value",
                [(name, json.dumps(value)) for name, value in values.items()],
            )

    def delete_setting(self, name: str) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM settings WHERE name = ?", (name,))

    def add_audit(self, user: str, kind: str, summary: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO audit (at, user, kind, summary) VALUES (?, ?, ?, ?)",
                (_now(), user, kind, summary),
            )

    def list_audit(self, limit: int = 100, kind: str | None = None) -> list[AuditEntry]:
        where, args = ("WHERE kind = ? ", (kind,)) if kind else ("", ())
        with self._lock:
            rows = self._db.execute(
                f"SELECT id, at, user, kind, summary FROM audit {where}ORDER BY id DESC LIMIT ?",
                (*args, limit),
            ).fetchall()
        return [AuditEntry(r[0], _from_iso(r[1]), r[2], r[3], r[4]) for r in rows]

    def session_get(self, token_hash: str) -> tuple[dict, datetime, datetime] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT data, created_at, last_seen FROM sessions WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
        if row is None:
            return None
        return json.loads(row[0]), _from_iso(row[1]), _from_iso(row[2])

    def session_put(self, token_hash: str, data: dict,
                    created_at: datetime, last_seen: datetime,
                    user_id: int | None = None) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO sessions (token_hash, data, created_at, last_seen, user_id) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(token_hash) DO UPDATE SET "
                "data = excluded.data, created_at = excluded.created_at, "
                "last_seen = excluded.last_seen, user_id = excluded.user_id",
                (token_hash, json.dumps(data), _to_iso(created_at), _to_iso(last_seen),
                 user_id),
            )

    def session_touch(self, token_hash: str, last_seen: datetime) -> bool:
        """Update last_seen only; never creates a row. False if the row is gone."""
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE sessions SET last_seen = ? WHERE token_hash = ?",
                (_to_iso(last_seen), token_hash),
            )
            return cur.rowcount > 0

    def session_update(self, token_hash: str, data: dict, last_seen: datetime,
                       user_id: int | None = None) -> bool:
        """Rewrite data and last_seen of an existing row; False if the row is gone.
        user_id, when given, is rewritten too; None leaves it unchanged."""
        with self._lock, self._db:
            if user_id is None:
                cur = self._db.execute(
                    "UPDATE sessions SET data = ?, last_seen = ? WHERE token_hash = ?",
                    (json.dumps(data), _to_iso(last_seen), token_hash),
                )
            else:
                cur = self._db.execute(
                    "UPDATE sessions SET data = ?, last_seen = ?, user_id = ? "
                    "WHERE token_hash = ?",
                    (json.dumps(data), _to_iso(last_seen), user_id, token_hash),
                )
            return cur.rowcount > 0

    def session_delete_for_user(self, user_id: int, keep_hash: str | None = None) -> int:
        with self._lock, self._db:
            cur = self._db.execute(
                "DELETE FROM sessions WHERE user_id = ? AND token_hash IS NOT ?",
                (user_id, keep_hash))
            return cur.rowcount

    def session_delete(self, token_hash: str) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))

    def session_purge(self, idle_before: datetime, created_before: datetime) -> int:
        # ISO strings in UTC compare correctly as text.
        with self._lock, self._db:
            cur = self._db.execute(
                "DELETE FROM sessions WHERE last_seen < ? OR created_at < ?",
                (_to_iso(idle_before), _to_iso(created_before)),
            )
            return cur.rowcount

    def save_check(self, payload: dict, checked_at: datetime) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO check_results (checked_at, payload) VALUES (?, ?)",
                (_to_iso(checked_at), json.dumps(payload)),
            )
            self._db.execute(
                "DELETE FROM check_results WHERE id NOT IN ("
                "SELECT id FROM check_results ORDER BY checked_at DESC, id DESC LIMIT ?)",
                (KEEP_CHECKS,),
            )

    def latest_check(self) -> tuple[datetime, dict] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT checked_at, payload FROM check_results "
                "ORDER BY checked_at DESC, id DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        return _from_iso(row[0]), json.loads(row[1])

    def create_job(self, kind: str, target: str, user: str) -> int:
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT INTO jobs (kind, target, user, status, started_at) "
                "VALUES (?, ?, ?, 'running', ?)",
                (kind, target, user, _now()),
            )
            return cur.lastrowid

    def append_log(self, job_id: int, text: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE jobs SET log = log || ? WHERE id = ?", (text, job_id)
            )

    def finish_job(self, job_id: int, status: Literal["succeeded", "failed"]) -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE jobs SET status = ?, finished_at = ? WHERE id = ?",
                (status, _now(), job_id),
            )

    _COLS = "id, kind, target, user, status, started_at, finished_at, log"

    @staticmethod
    def _job(row) -> Job:
        return Job(row[0], row[1], row[2], row[3], row[4],
                   _from_iso(row[5]), _from_iso(row[6]), row[7])

    def get_job(self, job_id: int) -> Job | None:
        with self._lock:
            row = self._db.execute(
                f"SELECT {self._COLS} FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
        return self._job(row) if row else None

    def list_jobs(self, limit: int = 50) -> list[Job]:
        with self._lock:
            rows = self._db.execute(
                f"SELECT {self._COLS} FROM jobs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._job(r) for r in rows]

    def running_jobs(self, kinds: tuple[str, ...]) -> list[Job]:
        """Rows still marked running whose kind is one of `kinds`, oldest first."""
        if not kinds:
            return []
        marks = ", ".join("?" * len(kinds))
        with self._lock:
            rows = self._db.execute(
                f"SELECT {self._COLS} FROM jobs WHERE status = 'running' "
                f"AND kind IN ({marks}) ORDER BY id",
                kinds,
            ).fetchall()
        return [self._job(r) for r in rows]

    def mark_interrupted_jobs(self, keep_kinds: tuple[str, ...] = ()) -> int:
        """Close the jobs a restart cut short. Returns how many were self-updates.

        Rows whose kind is in `keep_kinds` stay running: their work carries on outside
        the dashboard, and start-up picks them back up.
        """
        keep = f" AND kind NOT IN ({', '.join('?' * len(keep_kinds))})" if keep_kinds else ""
        with self._lock, self._db:
            # A dashboard self-update always ends with the process restarting.
            updated = self._db.execute(
                "UPDATE jobs SET status = 'succeeded', finished_at = ?, "
                "log = CASE WHEN log = '' OR substr(log, -1) = char(10) "
                "THEN log ELSE log || char(10) END || ? "
                "WHERE status = 'running' AND kind = 'self'",
                (_now(), SELF_UPDATED_LINE + "\n"),
            ).rowcount
            self._db.execute(
                "UPDATE jobs SET status = 'failed', finished_at = ?, "
                "log = CASE WHEN log = '' OR substr(log, -1) = char(10) "
                "THEN log ELSE log || char(10) END || ? "
                "WHERE status = 'running'" + keep,
                (_now(), INTERRUPTED_LINE + "\n", *keep_kinds),
            )
        return updated
