"""lmp.db: library index, local hashes, updates, download rows, example-image jobs, sessions."""

import asyncio
import logging
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor

log = logging.getLogger("lora_manager_plus")

MEMORY = ":memory:"  # a path for a database that nobody else sees and that ends with the program

SCHEMA = """
CREATE TABLE IF NOT EXISTS files(
    id TEXT PRIMARY KEY, category TEXT NOT NULL, root TEXT NOT NULL, rel TEXT NOT NULL,
    size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, dev TEXT, ino TEXT, side_sig TEXT, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS files_category ON files(category);
CREATE TABLE IF NOT EXISTS hashes(
    path_key TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, sha256 TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS lookups(
    path_key TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, result TEXT NOT NULL, checked_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS updates(
    version_id INTEGER PRIMARY KEY, new_version_id INTEGER, new_version_name TEXT, checked_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS activity(
    id TEXT PRIMARY KEY, seq INTEGER NOT NULL, status TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS example_jobs(
    model_id INTEGER NOT NULL, version_id INTEGER PRIMARY KEY, state TEXT NOT NULL,
    expected INTEGER NOT NULL DEFAULT 0, saved INTEGER NOT NULL DEFAULT 0, removed INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0, error TEXT, source TEXT NOT NULL, added_at REAL NOT NULL,
    more INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class Database:
    """One connection in one dedicated thread. Every call is one transaction."""

    def __init__(self, path):
        self.path = os.fspath(path)
        self._pool = ThreadPoolExecutor(1, thread_name_prefix="lmp-db")
        self._conn = None

    async def open(self):
        await asyncio.get_running_loop().run_in_executor(self._pool, self._open)

    async def run(self, fn, *args):
        """Run fn(conn, *args) in the database thread and return its result."""
        return await asyncio.get_running_loop().run_in_executor(self._pool, self._call, fn, args)

    def run_nowait(self, fn, *args):
        """Queue a write whose result nobody waits for. Order with later run() calls is kept."""
        def job():
            try:
                self._call(fn, args)
            except Exception:
                log.exception("database write failed")
        self._pool.submit(job)

    async def close(self):
        if self._conn is not None:
            await asyncio.get_running_loop().run_in_executor(self._pool, self._close)
        self._pool.shutdown(wait=False)

    # -- in the database thread

    def _open(self):
        if self.path != MEMORY:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
        try:
            self._conn = self._connect()
        except sqlite3.OperationalError:
            raise
        except sqlite3.DatabaseError:
            log.warning("%s is damaged; it is set aside and rebuilt", self.path)
            stamp = int(time.time())
            for suffix in ("", "-wal", "-shm"):
                if os.path.exists(self.path + suffix):
                    os.replace(self.path + suffix, f"{self.path}.corrupt-{stamp}{suffix}")
            self._conn = self._connect()

    def _connect(self):
        conn = sqlite3.connect(self.path, isolation_level=None, timeout=10)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            if conn.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError("quick_check failed")
            conn.executescript(SCHEMA)
            if "more" not in {column[1] for column in conn.execute("PRAGMA table_info(example_jobs)")}:
                conn.execute("ALTER TABLE example_jobs ADD COLUMN more INTEGER NOT NULL DEFAULT 0")  # since 0.2.1
        except BaseException:
            conn.close()
            raise
        return conn

    def _call(self, fn, args):
        conn = self._conn
        conn.execute("BEGIN")
        try:
            result = fn(conn, *args)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
        return result

    def _close(self):
        self._conn.close()
        self._conn = None
