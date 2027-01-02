"""SQLite persistence. Jobs and personal settings are scoped to the current admin (OWNER)."""
import json
import sqlite3
import time
from pathlib import Path

from models import OWNER, Job

PER_OWNER = frozenset({
    "ch_source", "ch_main", "ch_mega", "approval", "photo_count", "photos_as_file", "footer",
    "resolvers", "resolver", "last_number", "gap", "next_slot", "paused"})
MINE = "(? IS NULL OR json_extract(data,'$.owner') = ?)"


class Storage:
    def __init__(self, path: Path) -> None:
        """Open the database and create tables."""
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE, data TEXT);
            CREATE TABLE IF NOT EXISTS hashes(hash TEXT PRIMARY KEY, job INTEGER);
            CREATE TABLE IF NOT EXISTS settings(name TEXT PRIMARY KEY, value TEXT);""")

    def migrate(self, primary: int) -> None:
        """Give data from the single-admin version to the primary owner (safe to repeat)."""
        with self.db:
            self.db.execute(
                "UPDATE jobs SET data=json_set(data,'$.owner',?), key=? || ':' || key "
                "WHERE json_extract(data,'$.owner') IS NULL", (primary, primary))
            self.db.execute("UPDATE hashes SET hash=? || ':' || hash WHERE instr(hash, ':')=0", (primary,))
            for name in PER_OWNER:
                self.db.execute("UPDATE OR IGNORE settings SET name=? WHERE name=?",
                                (f"{name}:{primary}", name))

    def _mine(self) -> tuple[int | None, int | None]:
        return OWNER.get(), OWNER.get()

    def add(self, key: str, job: Job) -> Job | None:
        """Insert a job; None means this admin already has the key."""
        job.owner = job.owner or OWNER.get() or 0
        key = f"{job.owner}:{key}"
        with self.db:
            row = self.db.execute("SELECT data FROM jobs WHERE key=?", (key,)).fetchone()
            old = Job(**json.loads(row[0])) if row else None
            if old and (old.status == "skipped" or old.cleared):
                job.repeat_of = (old.number or old.post_number) if old.cleared else old.repeat_of
                self.db.execute("DELETE FROM jobs WHERE key=?", (key,))
            cur = self.db.execute("INSERT OR IGNORE INTO jobs(key, data) VALUES(?, '{}')", (key,))
            if not cur.rowcount:
                return None
            job.post_number = cur.lastrowid
            self.save(job)
        return job

    def save(self, job: Job) -> None:
        """Persist a job."""
        with self.db:
            self.db.execute("UPDATE jobs SET data=? WHERE id=?",
                            (json.dumps(job.to_dict()), job.post_number))

    def get(self, number: int) -> Job | None:
        """Load a job; another admin's job is invisible."""
        row = self.db.execute(f"SELECT data FROM jobs WHERE id=? AND {MINE}",
                              (number, *self._mine())).fetchone()
        return Job(**json.loads(row[0])) if row else None

    def next_due(self) -> Job | None:
        """Oldest runnable job, honouring each owner's pause and post gap."""
        now = time.time()
        rows = self.db.execute(
            "SELECT data FROM jobs WHERE json_extract(data,'$.status') IN ('new','approved') "
            "AND json_extract(data,'$.next_try') <= ? ORDER BY id", (now,)).fetchall()
        for row in rows:
            job = Job(**json.loads(row[0]))
            if int(self._raw(f"paused:{job.owner}", "0")):
                continue
            if job.status == "approved" and now < int(self._raw(f"next_slot:{job.owner}", "0")):
                continue
            return job
        return None

    def counts(self) -> dict[str, int]:
        """Jobs per status."""
        return dict(self.db.execute(
            f"SELECT json_extract(data,'$.status'), COUNT(*) FROM jobs WHERE {MINE} GROUP BY 1",
            self._mine()))

    def open_jobs(self, limit: int, offset: int) -> list[Job]:
        """Posts that are waiting for the admin."""
        rows = self.db.execute(
            "SELECT data FROM jobs WHERE json_extract(data,'$.status') IN "
            f"('awaiting_approval','pending','failed') AND {MINE} ORDER BY id LIMIT ? OFFSET ?",
            (*self._mine(), limit, offset))
        return [Job(**json.loads(r[0])) for r in rows]

    def url_seen(self, url: str, before: int) -> bool:
        """True if an earlier job of this admin used the link."""
        return self.db.execute(
            "SELECT 1 FROM jobs WHERE id<? AND json_extract(data,'$.resolved_url')=? "
            f"AND json_extract(data,'$.status')!='skipped' AND COALESCE(json_extract(data,'$.cleared'),0)=0 AND {MINE}",
            (before, url, *self._mine())).fetchone() is not None

    def hash_owner(self, digest: str) -> int | None:
        """Job that already uploaded this file for this admin."""
        row = self.db.execute("SELECT job FROM hashes WHERE hash=?", (f"{OWNER.get()}:{digest}",)).fetchone()
        return row[0] if row else None

    def add_hash(self, digest: str, job: int) -> None:
        """Remember an uploaded file."""
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO hashes VALUES(?, ?)", (f"{OWNER.get()}:{digest}", job))

    def _raw(self, name: str, default: str = "") -> str:
        row = self.db.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()
        return row[0] if row else default

    def _name(self, name: str) -> str:
        owner = OWNER.get()
        return f"{name}:{owner}" if owner and name in PER_OWNER else name

    def get_text(self, name: str, default: str = "") -> str:
        """Read a text setting."""
        return self._raw(self._name(name), default)

    def setting(self, name: str, default: int) -> int:
        """Read a number setting."""
        return int(self._raw(self._name(name), str(default)))

    def set_setting(self, name: str, value: int | str) -> None:
        """Write a setting."""
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES(?, ?)", (self._name(name), str(value)))

    def channels(self, role: str) -> list[tuple[int, str]]:
        """(chat_id, title) pairs for source, main or mega."""
        return [(c, t) for c, t in json.loads(self.get_text(f"ch_{role}", "[]"))]

    def add_channel(self, role: str, chat: int, title: str) -> None:
        items = [x for x in self.channels(role) if x[0] != chat] + [(chat, title)]
        self.set_setting(f"ch_{role}", json.dumps(items))

    def remove_channel(self, role: str, chat: int) -> None:
        self.set_setting(f"ch_{role}", json.dumps([x for x in self.channels(role) if x[0] != chat]))

    def source_owners(self, chat: int) -> list[int]:
        """Admins who follow this source channel."""
        rows = self.db.execute("SELECT name, value FROM settings WHERE name LIKE 'ch_source:%'").fetchall()
        return [int(n.split(":")[1]) for n, v in rows if any(c == chat for c, _ in json.loads(v))]

    def last_number(self) -> int:
        """Last public post number this admin used."""
        value = self.get_text("last_number")
        if value:
            return int(value)
        row = self.db.execute(
            f"SELECT MAX(id) FROM jobs WHERE json_extract(data,'$.status')='published' AND {MINE}",
            self._mine())
        return row.fetchone()[0] or 0

    def resolvers(self, default: str) -> list[str]:
        """Bypass targets, each "target [command]"."""
        raw = self.get_text("resolvers")
        if raw:
            return json.loads(raw)
        old = self.get_text("resolver", default)
        return [old] if old else []

    def wipe_queue(self) -> list[int]:
        """Delete this admin's unpublished jobs and return their IDs."""
        where = f"json_extract(data,'$.status')!='published' AND {MINE}"
        ids = [r[0] for r in self.db.execute(f"SELECT id FROM jobs WHERE {where}", self._mine())]
        with self.db:
            # a waiting repeat goes back to "cleared history", so it stays flagged
            self.db.execute(
                "UPDATE jobs SET data=json_set(data,'$.status','published','$.cleared',json('true'),"
                "'$.number',json_extract(data,'$.repeat_of')) "
                f"WHERE json_extract(data,'$.repeat_of')>0 AND {where}", self._mine())
            self.db.execute(f"DELETE FROM jobs WHERE {where}", self._mine())
        return ids

    def wipe_settings(self, keep_number: bool) -> None:
        """Delete this admin's channels and settings."""
        number = self.last_number() if keep_number else 0
        with self.db:
            for name in PER_OWNER:
                self.db.execute("DELETE FROM settings WHERE name=?", (self._name(name),))
        self.set_setting("last_number", number)

    def wipe_all(self, keep_numbers: bool) -> None:
        """Delete every job, hash and setting."""
        numbers = {}
        if keep_numbers:
            rows = self.db.execute("SELECT DISTINCT json_extract(data,'$.owner') FROM jobs").fetchall()
            for (owner,) in rows:
                token = OWNER.set(owner)
                numbers[owner] = self.last_number()
                OWNER.reset(token)
            for name, value in self.db.execute(
                    "SELECT name, value FROM settings WHERE name LIKE 'last_number:%'"):
                numbers[int(name.split(":")[1])] = int(value)
        with self.db:
            self.db.execute("DELETE FROM jobs")
            self.db.execute("DELETE FROM hashes")
            self.db.execute("DELETE FROM settings WHERE name!='seeded'")
        for owner, number in numbers.items():
            self.set_setting(f"last_number:{owner}", number)

    def restore(self, path: Path) -> None:
        """Replace all data with a backup file."""
        source = sqlite3.connect(path)
        try:
            tables = {r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"jobs", "hashes", "settings"} <= tables:
                raise ValueError("not a backup")
            source.backup(self.db)
        finally:
            source.close()

    def find(self, key: str) -> Job | None:
        """This admin's job for a link."""
        row = self.db.execute("SELECT data FROM jobs WHERE key=?", (f"{OWNER.get()}:{key}",)).fetchone()
        return Job(**json.loads(row[0])) if row else None

    def published(self, limit: int = -1, number: int | None = None) -> list[Job]:
        """Newest published jobs still in history."""
        rows = self.db.execute(
            "SELECT data FROM jobs WHERE json_extract(data,'$.status')='published' "
            "AND COALESCE(json_extract(data,'$.cleared'),0)=0 AND "
            "(? IS NULL OR COALESCE(NULLIF(json_extract(data,'$.number'),0), id)=?) "
            f"AND {MINE} ORDER BY id DESC LIMIT ?", (number, number, *self._mine(), limit))
        return [Job(**json.loads(r[0])) for r in rows]

    def clear_history(self, ids: list[int]) -> int:
        """Forget files and links of published jobs; they stay flagged as repeats."""
        self.set_setting("last_number", self.last_number())
        count = 0
        for job_id in ids:
            job = self.get(job_id)
            if job and job.status == "published" and not job.cleared:
                job.cleared = True
                self.save(job)
                with self.db:
                    self.db.execute("DELETE FROM hashes WHERE job=?", (job_id,))
                count += 1
        return count
