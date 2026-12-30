"""File hashes: CivitAI's short AutoV1 and the full SHA256 with a cache in lmp.db."""

import asyncio
import hashlib
import os
import threading
import time

from .util import LmpError, path_key

BLOCK = 8 * 1024 * 1024
_AUTOV1_OFFSET = 1024 * 1024
_AUTOV1_LENGTH = 65536


def autov1(path):
    """First 8 hex digits of the SHA256 over 64 KB at offset 1 MB. None when the file is too small."""
    with open(path, "rb") as f:
        f.seek(_AUTOV1_OFFSET)
        data = f.read(_AUTOV1_LENGTH)
    return hashlib.sha256(data).hexdigest()[:8] if len(data) == _AUTOV1_LENGTH else None


class Hasher:
    """Hashes one file at a time in the whole program, so the disk stays usable.

    A cached hash counts only while size and mtime of the file are the same as when it was computed.
    """

    def __init__(self, db, env):
        self._db = db
        self._env = env
        self._turn = asyncio.Lock()

    async def sha256(self, path, progress=None, cancelled=None):
        """Lower-case hex digest, from the cache when it is still valid.

        progress(done, total) runs in the event loop. cancelled() is asked in the hashing thread after
        every block; True ends the call with LmpError("cancelled"). OSError passes through.
        """
        known = await self.cached(path)
        if known:
            return known
        async with self._turn:
            known = await self.cached(path)  # another caller may have waited for the same file
            if known:
                return known
            stop = threading.Event()
            loop = asyncio.get_running_loop()

            def report(done, total):
                if progress:
                    loop.call_soon_threadsafe(progress, done, total)

            try:
                digest, info = await asyncio.to_thread(self._hash, path, report, cancelled, stop, loop)
            finally:
                stop.set()
            await self._db.run(_put, path_key(path), *info, digest)
            return digest

    async def cached(self, path):
        """The SHA256 that was computed for exactly this state of the file, else None."""
        return (await self.cached_many([path])).get(path)

    async def cached_many(self, paths):
        """{path: sha256} for the paths with a valid cached hash."""
        paths = list(paths)
        rows = await self._db.run(_rows, [path_key(p) for p in paths])
        return await asyncio.to_thread(_valid, [(p, row) for p, row in zip(paths, rows) if row])

    async def remember(self, path, sha256):
        """Keep a SHA256 that the caller computed from this very file."""
        info = await asyncio.to_thread(signature, path)
        await self._db.run(_put, path_key(path), *info, sha256.lower())

    async def forget(self, paths):
        await self._db.run(_delete, [path_key(p) for p in paths])

    async def moved(self, old, new, before=None):
        """A file got another path. What was found out about its content goes along: the hash, and that CivitAI
        does not know it. Both still count only for the same size and mtime.

        before: signature of a file that was copied. Its new drive may keep times less exactly, like exFAT.
        """
        after = await asyncio.to_thread(signature, new) if before else None
        await self._db.run(_move, path_key(old), path_key(new), before, after)

    async def twins(self, path):
        """Path keys of the other files that had the same content when they were hashed. Not checked again."""
        return await self._db.run(_twins, path_key(path))

    def _hash(self, path, report, cancelled, stop, loop):
        digest, done = hashlib.sha256(), 0
        before = signature(path)
        with open(path, "rb") as f:
            while True:
                started = time.monotonic()
                block = f.read(BLOCK)
                if not block:
                    break
                digest.update(block)
                done += len(block)
                report(done, before[0])
                if self._env.is_generating():
                    stop.wait(3 * (time.monotonic() - started))
                # Without a running loop ComfyUI is ending, and Python waits for this thread.
                if stop.is_set() or not loop.is_running() or (cancelled and cancelled()):
                    raise LmpError("cancelled", status=409)
        if signature(path) != before:
            raise LmpError("file_changed", status=409, params={"name": os.path.basename(path)})
        return digest.hexdigest(), before


def signature(path):
    """(size, mtime_ns): what is known about the content of a file counts while they stay the same."""
    info = os.stat(path)
    return info.st_size, info.st_mtime_ns


def _valid(pairs):
    found = {}
    for path, (size, mtime_ns, sha256) in pairs:
        try:
            if signature(path) == (size, mtime_ns):
                found[path] = sha256
        except OSError:
            pass
    return found


# ---------------------------------------------------------------- in the database thread

def _rows(conn, keys):
    query = "SELECT size, mtime_ns, sha256 FROM hashes WHERE path_key=?"
    return [conn.execute(query, (key,)).fetchone() for key in keys]


def _put(conn, key, size, mtime_ns, sha256):
    conn.execute("INSERT OR REPLACE INTO hashes VALUES(?,?,?,?)", (key, size, mtime_ns, sha256))


def _delete(conn, keys):
    conn.executemany("DELETE FROM hashes WHERE path_key=?", [(key,) for key in keys])


def _move(conn, old, new, before, after):
    for table in ("hashes", "lookups"):
        conn.execute(f"UPDATE OR REPLACE {table} SET path_key=? WHERE path_key=?", (new, old))
        if before != after:
            conn.execute(f"UPDATE {table} SET size=?, mtime_ns=? WHERE path_key=? AND size=? AND mtime_ns=?",
                         (*after, new, *before))


def _twins(conn, key):
    query = ("SELECT other.path_key FROM hashes one JOIN hashes other ON other.sha256 = one.sha256 "
             "WHERE one.path_key=? AND other.path_key<>one.path_key")
    return [row[0] for row in conn.execute(query, (key,))]
