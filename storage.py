"""SQLite persistence: queue, deduplication and runtime settings."""
import json
import sqlite3
import time
from pathlib import Path

from models import Job


class Storage:
    def __init__(self, path: Path) -> None:
        """Set up dependencies."""
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE, data TEXT);
            CREATE TABLE IF NOT EXISTS hashes(hash TEXT PRIMARY KEY, job INTEGER);
            CREATE TABLE IF NOT EXISTS settings(name TEXT PRIMARY KEY, value TEXT);""")

    def add(self, key: str, job: Job) -> Job | None:
        """Insert a job; None means the key was already seen."""
        with self.db:
            self.db.execute("DELETE FROM jobs WHERE key=? AND json_extract(data,'$.status')='skipped'", (key,))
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
        """Load a job by post number."""
        row = self.db.execute("SELECT data FROM jobs WHERE id=?", (number,)).fetchone()
        return Job(**json.loads(row[0])) if row else None

    def next_due(self, publish: bool = True) -> Job | None:
        """Oldest job ready to run."""
        row = self.db.execute(
            "SELECT data FROM jobs WHERE json_extract(data,'$.status') IN ('new', ?) "
            "AND json_extract(data,'$.next_try') <= ? ORDER BY id LIMIT 1", ("approved" if publish else "new", time.time())).fetchone()
        return Job(**json.loads(row[0])) if row else None

    def open_jobs(self, limit: int, offset: int) -> list[Job]:
        """Posts that are waiting for the admin."""
        rows = self.db.execute(
            "SELECT data FROM jobs WHERE json_extract(data,'$.status') IN "
            "('awaiting_approval','pending','failed') ORDER BY id LIMIT ? OFFSET ?", (limit, offset))
        return [Job(**json.loads(r[0])) for r in rows]

    def url_seen(self, url: str, before: int) -> bool:
        """True if an earlier job used this link."""
        return self.db.execute(
            "SELECT 1 FROM jobs WHERE id<? AND json_extract(data,'$.resolved_url')=? "
            "AND json_extract(data,'$.status')!='skipped'", (before, url)).fetchone() is not None

    def counts(self) -> dict[str, int]:
        """Jobs per status."""
        return dict(self.db.execute(
            "SELECT json_extract(data,'$.status'), COUNT(*) FROM jobs GROUP BY 1"))

    def hash_owner(self, digest: str) -> int | None:
        """Post number that uploaded this file."""
        row = self.db.execute("SELECT job FROM hashes WHERE hash=?", (digest,)).fetchone()
        return row[0] if row else None

    def add_hash(self, digest: str, job: int) -> None:
        """Remember an uploaded file."""
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO hashes VALUES(?, ?)", (digest, job))

    def setting(self, name: str, default: int) -> int:
        """Read a runtime setting."""
        row = self.db.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()
        return int(row[0]) if row else default

    def set_setting(self, name: str, value: int) -> None:
        """Write a runtime setting."""
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES(?, ?)", (name, str(value)))

    def get_text(self, name: str, default: str = "") -> str:
        """Read a text setting."""
        row = self.db.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()
        return row[0] if row else default

    def channels(self, role: str) -> list[tuple[int, str]]:
        """(chat_id, title) pairs for source, main or mega."""
        return [(c, t) for c, t in json.loads(self.get_text(f"ch_{role}", "[]"))]

    def add_channel(self, role: str, chat: int, title: str) -> None:
        items = [x for x in self.channels(role) if x[0] != chat] + [(chat, title)]
        self.set_setting(f"ch_{role}", json.dumps(items))

    def remove_channel(self, role: str, chat: int) -> None:
        self.set_setting(f"ch_{role}", json.dumps([x for x in self.channels(role) if x[0] != chat]))

    def last_number(self) -> int:
        """Last public post number that was used."""
        value = self.get_text("last_number")
        if value:
            return int(value)
        row = self.db.execute("SELECT MAX(id) FROM jobs WHERE json_extract(data,'$.status')='published'")
        return row.fetchone()[0] or 0

    def resolvers(self, default: str) -> list[str]:
        """Bypass targets, each "target [command]"."""
        raw = self.get_text("resolvers")
        if raw:
            return json.loads(raw)
        old = self.get_text("resolver", default)
        return [old] if old else []
