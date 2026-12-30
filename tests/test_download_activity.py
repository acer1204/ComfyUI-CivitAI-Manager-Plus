import json
import os
import tempfile
import unittest

import helpers  # noqa: F401  (puts the project on sys.path)

from lmp.activity import KEEP_DONE, Activity, new_row
from lmp.db import Database


class ActivityRows(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.db = Database(os.path.join(temp.name, "lmp.db"))
        await self.db.open()
        self.addAsyncCleanup(self.db.close)
        self.activity = Activity(self.db)
        await self.activity.start()

    async def stored(self):
        return await self.db.run(lambda conn: [json.loads(row[0]) for row in conn.execute(
            "SELECT data FROM activity ORDER BY seq")])

    async def test_rev_changes_with_states_not_with_numbers(self):
        activity = self.activity
        row = new_row("download", name="a", _path="secret place")
        activity.put(row)
        rev = activity.rev
        activity.patch(row["id"], received=5, total=10, speed=3, eta=1, examples={"saved": 1}, phase="download")
        activity.patch(row["id"], _etag="x")
        activity.patch(row["id"], status="queued")  # as it was
        self.assertEqual(activity.rev, rev)
        self.assertEqual((await self.stored())[0]["_etag"], "x")
        for change in ({"status": "running"}, {"error": {"code": "x", "params": {}}}, {"installed_id": "e"}):
            activity.patch(row["id"], **change)
            self.assertGreater(activity.rev, rev)
            rev = activity.rev
        activity.patch("gone", status="done")
        activity.remove("gone")
        self.assertEqual(activity.rev, rev)
        shown, = activity.snapshot()["rows"]
        self.assertFalse([key for key in shown if key.startswith("_")])
        activity.remove(row["id"])
        self.assertGreater(activity.rev, rev)
        self.assertEqual(await self.stored(), [])

    async def test_half_an_emoji_in_a_name(self):
        self.activity.put(new_row("repair", name="水彩 \ud83d", status="attention"))
        row, = await self.stored()
        self.assertEqual((row["name"], row["status"]), ("水彩 \ud83d", "attention"))

    async def test_rows_survive_and_rev_does_not_repeat(self):
        rows = [new_row("download", name=str(i)) for i in range(3)]
        for row in rows:
            self.activity.put(row)
        self.activity.patch(rows[1]["id"], status="attention", error={"code": "offline", "params": {}})
        again = Activity(self.db)
        await again.start()
        self.assertEqual([row["name"] for row in again.rows()], ["0", "1", "2"])
        self.assertEqual(again.get(rows[1]["id"]), rows[1])
        self.assertNotEqual(again.rev, self.activity.rev)
        again.put(new_row("save", name="3"))
        self.assertEqual([row["name"] for row in again.snapshot(self.activity.rev)["rows"]], ["3", "2", "1", "0"])

    async def test_only_the_newest_finished_rows_stay(self):
        waiting = new_row("download")
        self.activity.put(waiting)
        rows = [new_row("download") for _ in range(KEEP_DONE + 5)]
        for i, row in enumerate(rows):
            self.activity.put(row)
            self.activity.patch(row["id"], status="done")
            row["finished_at"] = i  # the clock is too coarse for this loop
        self.assertEqual(len(self.activity.rows()), KEEP_DONE + 1)
        self.assertIsNotNone(self.activity.get(waiting["id"]))
        self.assertIsNone(self.activity.get(rows[4]["id"]))
        self.assertEqual(len(await self.stored()), KEEP_DONE + 1)

    async def test_small_answer_with_five_active_rows(self):
        examples = {"state": "running", "expected": 200, "saved": 104, "removed": 10, "failed": 10, "error": None}
        for i in range(5):
            self.activity.put(new_row("download", status="running", phase="examples" if i % 2 else "download",
                                      received=6 * 10**9, total=7 * 10**9, speed=10**8, eta=1000, examples=examples))
        self.activity.put(new_row("save"))
        text = json.dumps(self.activity.snapshot(self.activity.rev))
        self.assertLessEqual(len(text), 1024)
        data = json.loads(text)
        self.assertEqual(data["totals"], {"unfinished": 6, "attention": 0, "speed": 5 * 10**8})
        self.assertIsNone(data["rows"])


if __name__ == "__main__":
    unittest.main()
