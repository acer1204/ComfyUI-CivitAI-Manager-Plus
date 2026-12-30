"""The rows of the downloads page: model downloads, repair runs, saved example images."""

import json
import secrets
import time

from .util import json_text

# Numbers of a running row. The page gets them through "active"; they neither change `rev` nor the database.
LIVE = frozenset({"phase", "received", "total", "speed", "eta", "attempt", "examples",
                  "count", "done", "ok", "failed", "not_found"})
KEEP_DONE = 100


def new_row(kind, **fields):
    """A complete row. Keys that start with "_" are private: stored, but never sent to the page."""
    row = {
        "id": secrets.token_hex(4), "kind": kind, "status": "queued", "phase": None,
        "model_id": None, "version_id": None, "file_id": None, "name": "", "version_name": "",
        "base_model": None, "type": None, "file_name": None, "category": None, "root_index": None,
        "folder": None, "thumb_url": None, "nsfw_level": 0,
        "received": 0, "total": 0, "speed": 0, "eta": None, "error": None, "warning": None,
        "attempt": 1, "added_at": time.time(), "finished_at": None, "installed_id": None, "examples": None,
    }
    if kind == "repair":
        row.update(count=0, done=0, ok=0, failed=0, not_found=0)
    row.update(fields)
    return row


class Activity:
    """All rows in memory, in the order they were added; every state change is stored at once."""

    def __init__(self, db):
        self._db = db
        self._rows = {}
        self._seq = 0
        # Larger than any rev of an earlier run, so a page that stayed open notices a restart.
        self.rev = int(time.time() * 1000)
        self.owners = {}  # kind → object with retry(id) and cancel(id)

    async def start(self):
        for (text,) in await self._db.run(_load):
            row = json.loads(text)
            self._rows[row["id"]] = row
            self._seq = row["_seq"]
        self.rev += 1

    def put(self, row):
        known = self._rows.get(row["id"])
        if known is None:
            self._seq += 1
        row["_seq"] = known["_seq"] if known else self._seq
        self._rows[row["id"]] = row
        self.rev += 1
        self._save(row)

    def patch(self, id, **fields):
        """Change some fields. A row that was removed in the meantime is ignored."""
        row = self._rows.get(id)
        if row is None:
            return
        changed = {key for key, value in fields.items() if row.get(key) != value}
        if "status" in changed:
            fields["finished_at"] = time.time() if fields["status"] == "done" else None
        row.update(fields)
        changed -= LIVE
        if not changed:
            return
        self._save(row)
        if any(not key.startswith("_") for key in changed):
            self.rev += 1
        if "status" in changed and row["status"] == "done":
            self._drop_old()

    def remove(self, id):
        if self._rows.pop(id, None) is not None:
            self.rev += 1
            self._db.run_nowait(_delete, id)

    def get(self, id):
        return self._rows.get(id)

    def rows(self):
        return list(self._rows.values())

    def snapshot(self, rev=None):
        rows = self.rows()
        return {
            "rev": self.rev,
            "totals": {
                "unfinished": sum(row["status"] != "done" for row in rows),
                "attention": sum(row["status"] == "attention" for row in rows),
                "speed": sum(row["speed"] for row in rows),
            },
            "active": [_numbers(row) for row in rows if row["status"] == "running"],
            "rows": None if rev == self.rev else [_public(row) for row in reversed(rows)],
        }

    def _drop_old(self):
        done = sorted((row for row in self._rows.values() if row["status"] == "done"),
                      key=lambda row: row["finished_at"])
        for row in done[:-KEEP_DONE]:
            self.remove(row["id"])

    def _save(self, row):
        self._db.run_nowait(_store, row["id"], row["_seq"], row["status"], json_text(row))


def _public(row):
    return {key: value for key, value in row.items() if not key.startswith("_")}


def _numbers(row):
    """What moves in a running row, without the parts that say nothing in its phase."""
    if row["kind"] == "repair":
        keys = ("done", "count", "examples") if row["examples"] else ("done", "count")
    elif row["phase"] == "examples":
        keys = ("examples",)
    else:
        keys = ("received", "total", "speed", "eta")
    return {key: row[key] for key in ("id", "status", "phase", *keys)}


# ---------------------------------------------------------------- in the database thread

def _load(conn):
    return conn.execute("SELECT data FROM activity ORDER BY seq").fetchall()


def _store(conn, id, seq, status, data):
    conn.execute("INSERT OR REPLACE INTO activity(id, seq, status, data) VALUES(?,?,?,?)", (id, seq, status, data))


def _delete(conn, id):
    conn.execute("DELETE FROM activity WHERE id = ?", (id,))
