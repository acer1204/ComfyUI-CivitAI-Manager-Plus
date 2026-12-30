"""Repair runs and links, against the mock CivitAI. The example images are a fake that the test drives."""

import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import helpers
from mock_civitai import MockCivitai
from test_download import FakeExamples, until

from lmp.activity import Activity
from lmp.civitai import CivitaiClient
from lmp.config import Settings
from lmp.db import Database
from lmp.favorites import Favorites
from lmp.fileops import FileOps
from lmp.hashing import Hasher
from lmp.library import Library
from lmp.repair import TYPICAL_BYTES, Repair
from lmp.tasks import TaskManager
from lmp.thumbs import Thumbs
from lmp.util import LmpError

BIG = 1_200_000  # large enough for an AutoV1


class RepairCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)  # unittest turns it on, and it makes every step slow
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.base = temp.name
        recycle = mock.patch("lmp.fileops.recycle", lambda paths: [os.unlink(path) for path in paths])
        recycle.start()
        self.addCleanup(recycle.stop)
        self.mock = await MockCivitai().start()
        self.addAsyncCleanup(self.mock.stop)
        self.env = helpers.FakeEnv(self.base)
        await self.open()
        self.addAsyncCleanup(self.close)

    async def open(self):
        self.settings = Settings(self.env.data_dir)
        self.db = Database(os.path.join(self.env.data_dir, "lmp.db"))
        await self.db.open()
        self.thumbs = Thumbs(os.path.join(self.env.data_dir, "thumbs"))
        self.tasks = TaskManager()
        self.library = Library(self.env, self.db, self.settings, self.thumbs, self.tasks,
                               lambda: os.path.join(self.env.models_dir, "lmp_examples"))
        self.library.favorites = Favorites(self.env.data_dir)
        await self.library.start()
        self.hasher = Hasher(self.db, self.env)
        self.client = CivitaiClient(self.settings, self.mock.url, self.mock.media_hosts)
        self.client.backoff = 0.01
        self.fileops = FileOps(self.env, self.library, self.hasher, self.library.favorites, self.tasks,
                               self.settings, self.thumbs)
        self.activity = Activity(self.db)
        await self.activity.start()
        self.examples = FakeExamples()
        self.repair = Repair(self.env, self.db, self.client, self.settings, self.library, self.examples,
                             self.activity, self.hasher, self.fileops)
        self.examples.on_change = self.repair.examples_changed

    async def close(self):
        await self.repair.close()
        await self.client.close()
        await self.tasks.close()
        await self.library.close()
        self.thumbs.close()
        await self.db.close()

    async def model(self, name, seed=0, size=BIG, category="loras", sidecar=None, cover=False):
        """A model file on the disk, known to the library."""
        path = helpers.make_model(os.path.join(self.env.roots(category)[0], name), size=size, seed=seed)
        stem = os.path.splitext(path)[0]
        if sidecar:
            Path(stem + ".json").write_text(json.dumps(sidecar), encoding="utf-8")
        if cover:
            helpers.make_png(stem + ".preview.png")
        return await self.library.register_file(category, path)

    def online(self, model_id, version_id, entry=None, name="Online", images=1, **file):
        """The same file on CivitAI."""
        if not any(id == model_id for id in self.mock._models):
            self.mock.add_model(model_id, name)
        self.mock.add_version(model_id, version_id, f"v{version_id}", trained_words=["word"])
        data = Path(entry.path).read_bytes() if entry else b"something else"
        self.mock.add_file(version_id, "original name.safetensors", data=data, **file)
        return self.mock.add_images(version_id, images)

    async def run_all(self, **scope):
        scope = scope or {"category": "loras"}
        row = self.activity.get(await self.repair.start(**scope))
        await until(lambda: row["status"] in ("done", "attention"))
        return row

    def numbers(self, row):
        return tuple(row[key] for key in ("count", "done", "ok", "failed", "not_found"))

    def again(self, entry):
        return self.library.get(entry.id)


class Identify(RepairCase):
    async def test_by_quick_hash(self):
        entry = await self.model("子資料夾/我的 #1.safetensors", seed=1)
        self.online(100, 1001, entry, "水彩")
        self.online(100, 1002, name="newer")
        row = await self.run_all()
        self.assertEqual((row["status"], self.numbers(row)), ("done", (1, 1, 1, 0, 0)))
        entry = self.again(entry)
        meta = entry.meta
        self.assertEqual((meta["model_id"], meta["version_id"], meta["model_name"]), (100, 1001, "水彩"))
        self.assertEqual((meta["file_id"], meta["trained_words"]), (self.mock.version(1001).files[0].id, ["word"]))
        self.assertIsNone(meta["download_date"])
        self.assertTrue(entry.preview)
        self.assertEqual(self.examples.calls, [("info", 100, "download"), ("enqueue", 100, 1001, "repair", "refresh")])
        self.assertEqual(await self.hasher.cached(entry.path), None)  # nobody read the whole file

    async def test_same_quick_hash_other_size(self):
        entry = await self.model("a.safetensors", seed=1)
        with open(entry.path, "ab") as f:
            f.write(b"more")
        self.online(100, 1001, entry)
        with open(entry.path, "ab") as f:
            f.write(b"and more")
        await self.library.scan("loras")
        row = await self.run_all()
        self.assertEqual(self.numbers(row), (1, 1, 0, 0, 1))
        self.assertIsNone(self.again(entry).meta["version_id"])

    async def test_two_files_with_the_same_quick_hash(self):
        entry = await self.model("a.safetensors", seed=1)
        self.online(100, 1001, entry)
        data = bytearray(Path(entry.path).read_bytes())
        data[500] ^= 1  # outside of the part that AutoV1 looks at
        self.mock.add_version(100, 1002, "v2", published_at="2026-02-01T00:00:00.000Z")
        self.mock.add_file(1002, "twin.safetensors", data=bytes(data))
        row = await self.run_all()
        self.assertEqual(self.numbers(row), (1, 1, 1, 0, 0))
        self.assertEqual(self.again(entry).meta["version_id"], 1001)

    async def test_small_file_by_sha256(self):
        entry = await self.model("a.safetensors", seed=1, size=5000)
        self.online(100, 1001, entry)
        row = await self.run_all()
        self.assertEqual(self.numbers(row), (1, 1, 1, 0, 0))
        self.assertEqual(self.again(entry).meta["version_id"], 1001)

    async def test_ids_in_the_sidecar(self):
        # The file was changed after the download, so no hash fits. What the sidecar says is enough.
        entry = await self.model("a.safetensors", sidecar={"version_id": 1001, "note": "mine"})
        self.online(100, 1001)
        row = await self.run_all()
        self.assertEqual(self.numbers(row), (1, 1, 1, 0, 0))
        meta = self.again(entry).meta
        self.assertEqual((meta["model_id"], meta["version_id"], meta["file_id"]), (100, 1001, None))
        self.assertEqual(json.loads(Path(entry.path).with_suffix(".json").read_text("utf-8"))["note"], "mine")
        self.assertEqual(self.mock.count("by-hash"), 0)

    async def test_full_trusts_only_the_content(self):
        entry = await self.model("a.safetensors", seed=1, sidecar={"model_id": 200, "version_id": 2001}, cover=True)
        self.online(100, 1001, entry)
        self.online(200, 2001)
        row = await self.run_all(category="loras", full=True)
        self.assertEqual(self.numbers(row), (1, 1, 1, 0, 0))
        self.assertEqual(self.again(entry).meta["version_id"], 1001)

    async def test_unknown_files_are_not_asked_about_again(self):
        entry = await self.model("a.safetensors", seed=1)
        self.assertEqual(await self.repair.unmatched("loras"), 1)
        self.assertEqual(self.numbers(await self.run_all()), (1, 1, 0, 0, 1))
        self.assertEqual(self.mock.count("by-hash"), 1)
        self.assertEqual(await self.repair.unmatched("loras"), 0)
        self.assertEqual((await self.repair.estimate(category="loras"))["models"], 0)
        await self.run_all()
        self.assertEqual(self.mock.count("by-hash"), 1)
        # Not when the owner asks about this very model, not after a week, not when the file is another one.
        await self.run_all(ids=[entry.id])
        self.assertEqual(self.mock.count("by-hash"), 2)
        await self.db.run(lambda conn: conn.execute("UPDATE lookups SET checked_at = ?", (time.time() - 8 * 86400,)))
        await self.run_all()
        self.assertEqual(self.mock.count("by-hash"), 3)
        await self.model("a.safetensors", seed=2)
        await self.run_all()
        self.assertEqual(self.mock.count("by-hash"), 4)


    async def test_only_the_files_that_nobody_asked_about(self):
        await self.model("a.safetensors", seed=1, sidecar={"model_id": 200, "version_id": 2001})
        await self.run_all(ids=[(await self.model("b.safetensors", seed=2)).id])
        await self.model("c.safetensors", seed=3)
        self.mock.requests.clear()
        self.assertEqual(self.numbers(await self.run_all(category="loras", unmatched=True)), (1, 1, 0, 0, 1))
        self.assertEqual(self.mock.count("by-hash"), 1)
        self.assertEqual(await self.repair.unmatched("loras"), 0)
        self.assertEqual(self.numbers(await self.run_all(category="loras", unmatched=True)), (0, 0, 0, 0, 0))

    async def test_a_run_over_unknown_files_that_goes_on_after_a_restart(self):
        for i in range(3):
            self.online(100 + i, 1000 + i, await self.model(f"{i}.safetensors", seed=i))
        await self.model("other.safetensors", seed=9, sidecar={"model_id": 200, "version_id": 2001})
        self.examples.first = "waiting"
        row = await self.repair.start(category="loras", unmatched=True)
        await until(lambda: self.activity.get(row)["phase"] == "examples")
        self.examples.set(1000, "done")
        jobs = self.examples.jobs
        await self.close()
        await self.open()
        self.examples.jobs = jobs  # they are in the database
        await self.repair.resume()
        row = self.activity.get(row)
        await until(lambda: row["phase"] == "examples")
        self.assertEqual((row["status"], self.numbers(row)), ("running", (2, 0, 0, 0, 0)))
        self.examples.set(1001, "done")
        self.examples.set(1002, "paused", error={"code": "disk_full", "params": {}})
        self.assertEqual(row["status"], "attention")
        await self.repair.close()
        await self.repair.resume()
        await until(lambda: row["phase"] == "examples")
        self.assertEqual(row["count"], 1)

    async def test_one_unknown_file_whose_images_are_incomplete(self):
        self.online(100, 1001, await self.model("a.safetensors", seed=1))
        self.examples.first = "partial"
        row = await self.run_all(category="loras", unmatched=True)
        self.assertEqual((row["status"], row["error"]["code"]), ("attention", "examples_missing"))
        self.examples.first = "done"
        await self.repair.retry(row["id"])
        await until(lambda: row["status"] == "done")
        self.assertEqual(self.numbers(row), (1, 1, 1, 0, 0))


class Runs(RepairCase):
    async def complete(self, name, seed, model_id, version_id):
        entry = await self.model(name, seed=seed, cover=True, sidecar={
            "model_id": model_id, "version_id": version_id, "model_name": "x", "content_type": "LORA"})
        self.examples.set(version_id, "done")
        return entry

    async def test_complete_models_cost_no_request(self):
        await self.complete("a.safetensors", 1, 100, 1001)
        self.assertEqual((await self.repair.estimate(category="loras"))["models"], 0)
        row = await self.run_all()
        self.assertEqual((row["status"], self.numbers(row)), ("done", (0, 0, 0, 0, 0)))
        self.assertEqual((self.mock.requests, self.examples.calls), ([], []))

    async def test_only_what_is_not_complete(self):
        """One click for a whole category: new files and gaps are filled, the rest costs nothing."""
        for i, state in enumerate(("done", "none", "waiting", "partial", "paused", None, "done")):
            await self.complete(f"{i}.safetensors", i, 100 + i, 1000 + i)
            if state:
                self.examples.set(1000 + i, state)
            else:
                del self.examples.jobs[1000 + i]
        self.examples.damaged = {1006}
        new = await self.model("new.safetensors", seed=20)
        self.online(200, 2001, new)
        self.assertEqual((await self.repair.estimate(category="loras"))["models"], 5)
        self.assertEqual(self.numbers(await self.run_all()), (5, 5, 5, 0, 0))
        self.assertEqual({call[2] for call in self.examples.calls if call[0] == "enqueue"}, {1003, 1004, 1005, 1006, 2001})
        self.examples.damaged = set()
        self.assertEqual((await self.repair.estimate(category="loras"))["models"], 0)

    async def reopen(self):
        """The program is restarted. What Examples knows is in the database."""
        jobs, files = self.examples.jobs, self.examples.files
        await self.close()
        await self.open()
        self.examples.jobs, self.examples.files = jobs, files
        await self.repair.resume()

    async def test_goes_on_after_a_restart_with_the_models_it_had(self):
        """The user may have declined those that came later. The page asks again about them."""
        for i in range(3):
            self.online(100 + i, 1000 + i, await self.model(f"{i}.safetensors", seed=i))
        unknown = await self.model("unknown.safetensors", seed=30)
        self.examples.first = "waiting"
        wide = await self.repair.start(category="loras")
        await until(lambda: self.activity.get(wide)["phase"] == "examples")
        self.online(200, 2001, await self.model("beside.safetensors", seed=20))
        beside = await self.repair.start(ids=[self.library.entries("loras")[-1].id, unknown.id])
        await until(lambda: self.activity.get(beside)["phase"] == "examples")
        self.online(300, 3001, await self.model("later.safetensors", seed=21))
        self.mock.requests.clear()
        await self.reopen()
        await until(lambda: all(row["phase"] == "examples" for row in self.activity.rows()))
        self.assertEqual([self.activity.get(id)["count"] for id in (wide, beside)], [3, 2])
        self.assertEqual(self.mock.count("by-hash"), 0)  # the unknown file was asked about before the restart
        self.assertEqual((await self.repair.estimate(category="loras"))["models"], 1)

    async def test_goes_on_after_a_restart_with_models_that_got_another_name(self):
        for i in range(3):
            self.online(100 + i, 1000 + i, await self.model(f"S/{i}.safetensors", seed=i))
        with mock.patch.object(self.client, "version_by_hash", side_effect=LmpError("offline")):
            row = await self.run_all(category="loras")
        await self.fileops.rename_folder("loras", "S", "T")
        await self.fileops.rename(self.library.entries("loras")[0], "other name")
        await self.reopen()
        await self.library.scan("loras")
        row = self.activity.get(row["id"])
        await self.repair.retry(row["id"])
        await until(lambda: row["status"] == "done")
        self.assertEqual(self.numbers(row), (3, 3, 3, 0, 0))

    async def test_chosen_models_that_another_run_has_completed(self):
        entries = [await self.model(f"{i}.safetensors", seed=i) for i in range(4)]
        for i, entry in enumerate(entries):
            self.online(100 + i, 1000 + i, entry)
        with mock.patch.object(self.client, "version_by_hash", side_effect=LmpError("offline")):
            chosen = await self.run_all(ids=[entry.id for entry in entries[:3]])
        await self.run_all(ids=[entries[0].id])
        self.assertEqual(set(chosen["_scope"]["ids"]), {entry.id for entry in entries[1:3]})
        row = await self.run_all(category="loras")
        self.assertEqual(self.numbers(row), (3, 3, 3, 0, 0))
        self.assertIsNone(self.activity.get(chosen["id"]))

    async def test_retry_of_a_row_that_a_wider_run_replaces_meanwhile(self):
        for i in range(3):
            self.online(100 + i, 1000 + i, await self.model(f"S/{i}.safetensors", seed=i))
        with mock.patch.object(self.client, "version_by_hash", side_effect=LmpError("offline")):
            stopped = await self.run_all(category="loras", folder="S")
        look = self.examples.incomplete
        looks = iter((0.2, 0))  # the first one, for the row, takes longer

        async def slow(versions):
            await asyncio.sleep(next(looks, 0))
            return await look(versions)

        with mock.patch.object(self.examples, "incomplete", slow):
            _, id = await asyncio.gather(self.repair.retry(stopped["id"]), self.repair.start(category="loras"))
        await until(lambda: self.activity.get(id)["status"] == "done")
        self.assertEqual((self.repair._runs, len(self.activity.rows())), ({}, 1))

    async def test_retry_takes_the_models_it_had_and_a_new_start_takes_all(self):
        for i in range(2):
            self.online(100 + i, 1000 + i, await self.model(f"{i}.safetensors", seed=i))
        with mock.patch.object(self.client, "version_by_hash", side_effect=LmpError("offline")):
            row = await self.run_all()
            self.online(300, 3001, await self.model("later.safetensors", seed=21))
            await self.repair.retry(row["id"])
            await until(lambda: row["status"] == "attention")
            self.assertEqual(row["count"], 2)
        self.assertEqual(await self.repair.start(category="loras"), row["id"])
        await until(lambda: row["status"] == "done")
        self.assertEqual(self.numbers(row), (3, 3, 3, 0, 0))

    async def test_model_without_images_is_complete_without_a_cover(self):
        self.online(100, 1001, await self.model("a.safetensors", seed=1), images=0)
        for image in self.online(200, 2001, await self.model("b.safetensors", seed=2)):
            image.missing = True
        self.examples.set(1001, "none")
        self.examples.set(2001, "done")
        self.examples.jobs[2001]["saved"] = 0  # none of them can be fetched
        self.assertEqual(self.numbers(await self.run_all()), (2, 2, 2, 0, 0))
        self.assertEqual((await self.repair.estimate(category="loras"))["models"], 0)

    async def test_an_example_image_becomes_the_cover_that_cannot_be_fetched(self):
        a, b, c = [await self.model(f"{name}.safetensors", seed=seed) for seed, name in enumerate("abc")]
        for i, entry in enumerate((a, b, c)):
            self.online(100 + i, 1000 + i, entry)[0].missing = True
        folder = Path(self.env.data_dir)
        good = [helpers.make_png(str(folder / f"{n}.png"), 60, 60, (n, 0, 0)) for n in range(2)]
        broken = folder / "broken.png"
        broken.write_bytes(b"no picture")
        self.examples.files = {1000: [({"nsfw_level": 2}, str(broken)), ({"nsfw_level": 1}, good[0])],
                               1001: [({"nsfw_level": 16}, good[0]), ({"nsfw_level": 2}, good[1])],
                               1002: [({"nsfw_level": 1}, str(broken))]}
        row = await self.run_all()
        self.assertEqual((self.numbers(row), row["warning"]), ((3, 3, 3, 0, 0), "cover_failed"))
        shown = [(bool(self.again(entry).preview), self.again(entry).meta["nsfw_level"]) for entry in (a, b)]
        self.assertEqual(shown, [(True, 1), (True, 2 if self.settings.get("nsfw_mode") == "hide" else 16)])
        self.assertIs(self.again(a).meta["user"]["own_cover"], False)
        self.assertIsNone(self.again(c).preview)
        self.assertEqual((await self.repair.estimate(category="loras"))["models"], 0)
        os.unlink(self.again(a).preview)
        await self.library.scan("loras", force=True)
        row = await self.run_all()
        self.assertEqual((self.numbers(row), row["warning"], bool(self.again(a).preview)), ((1, 1, 1, 0, 0), None, True))

    async def test_a_cover_of_the_user_that_the_library_does_not_know_yet(self):
        entry = await self.model("a.safetensors", seed=1)
        self.online(100, 1001, entry)[0].missing = True
        self.examples.first = "running"
        row = self.activity.get(await self.repair.start(category="loras"))
        await until(lambda: row["phase"] == "examples")
        mine = Path(helpers.make_png(os.path.splitext(entry.path)[0] + ".preview.png", 30, 30))
        picture = mine.read_bytes()
        self.examples.files[1001] = [({"nsfw_level": 1}, helpers.make_png(os.path.join(self.env.data_dir, "x.png"), 60, 60))]
        self.examples.set(1001, "done")
        await until(lambda: row["status"] == "done")
        self.assertEqual((self.again(entry).preview, mine.read_bytes()), (str(mine), picture))

    async def test_model_whose_cover_waits_for_its_images(self):
        for i in range(2):
            self.online(100 + i, 1000 + i, await self.model(f"{i}.safetensors", seed=i))[0].missing = True
        self.examples.first = "running"
        row = self.activity.get(await self.repair.start(category="loras"))
        await until(lambda: row["phase"] == "examples")
        found = await self.repair.estimate(category="loras")
        self.assertEqual((found["models"], found["in_work"]), (0, 2))
        await self.repair.cancel(row["id"])
        for version_id in (1000, 1001):
            self.examples.set(version_id, "running")
        self.assertEqual((await self.repair.estimate(category="loras"))["models"], 2)

    async def test_images_of_a_model_that_is_gone(self):
        """CivitAI is asked about it only once a week, but its images may be saved elsewhere."""
        entry = await self.complete("a.safetensors", 1, 100, 1001)
        os.unlink(entry.preview)
        await self.library.scan("loras", force=True)
        broken = Path(self.env.data_dir, "broken.png")
        broken.write_bytes(b"no picture")
        self.examples.files[1001] = [({"nsfw_level": 1}, str(broken))]
        for _ in range(2):
            del self.examples.jobs[1001]
            self.assertEqual((await self.repair.estimate(category="loras"))["models"], 1)
            self.assertEqual(self.numbers(await self.run_all()), (1, 1, 1, 0, 0))
            self.assertEqual((await self.repair.estimate(category="loras"))["models"], 0)

    async def test_model_that_has_failed_need_not_wait_for_the_others(self):
        for i in range(3):
            self.online(100 + i, 1000 + i, await self.model(f"{i}.safetensors", seed=i))
        self.examples.first = "running"
        wide = self.activity.get(await self.repair.start(category="loras"))
        await until(lambda: wide["phase"] == "examples")
        self.examples.set(1000, "partial", saved=1, failed=3)
        self.examples.set(1001, "done")
        problem = next(row for row in self.activity.rows() if row is not wide)
        found = await self.repair.estimate(category="loras")
        self.assertEqual((found["models"], found["in_work"]), (1, 0))
        self.examples.first = "done"
        self.assertEqual(await self.repair.start(category="loras"), problem["id"])
        await until(lambda: problem["status"] == "done")
        self.assertEqual((wide["status"], self.numbers(wide)), ("running", (3, 2, 1, 1, 0)))
        self.examples.damaged = {1001}  # somebody has deleted files of one that was complete
        self.assertEqual((await self.repair.estimate(category="loras"))["models"], 1)

    async def test_renamed_models_stay_with_their_run(self):
        for i in range(3):
            self.online(100 + i, 1000 + i, await self.model(f"S/{i}.safetensors", seed=i))
        identify, go_on = self.repair._identify, asyncio.Event()

        async def slow(entry, full):
            await go_on.wait()
            return await identify(entry, full)

        with mock.patch.object(self.repair, "_identify", slow):
            row = self.activity.get(await self.repair.start(category="loras"))
            await self.fileops.rename_folder("loras", "S", "T")
            found = await self.repair.estimate(category="loras")
            self.assertEqual((found["models"], found["in_work"]), (0, 3))
            self.assertEqual(await self.repair.start(category="loras"), row["id"])
            go_on.set()
            await until(lambda: row["status"] == "done")
        self.assertEqual((self.numbers(row), len(self.activity.rows())), ((3, 3, 3, 0, 0), 1))

    async def test_a_full_drive_is_named(self):
        for i in range(2):
            self.online(100 + i, 1000 + i, await self.model(f"{i}.safetensors", seed=i))
        self.examples.first = "waiting"
        row = self.activity.get(await self.repair.start(category="loras"))
        await until(lambda: row["phase"] == "examples")
        self.examples.set(1000, "paused", error={"code": "disk_full", "params": {}})
        found = await self.repair.estimate(category="loras")
        self.assertEqual((found["models"], found["in_work"], found["waits_for"]["code"]), (0, 1, "disk_full"))

    async def test_a_wider_run_takes_the_place_of_those_that_have_stopped(self):
        async def stopped(**scope):
            with mock.patch.object(self.client, "version_by_hash", side_effect=LmpError("civitai_down")):
                row = await self.run_all(**scope)
            self.assertEqual((row["status"], row["error"]["code"]), ("attention", "civitai_down"))
            return row

        for i in range(5):
            self.online(100 + i, 1000 + i, await self.model(f"S/{i}.safetensors", seed=i))
        await stopped(category="loras", unmatched=True)
        await stopped(category="loras", folder="S")
        self.online(200, 2001, await self.model("c.safetensors", seed=20, category="checkpoints"))
        self.online(201, 2002, await self.model("d.safetensors", seed=21, category="checkpoints"))
        other = await stopped(category="checkpoints")
        row = await self.run_all(category="loras")
        self.assertEqual(self.numbers(row), (5, 5, 5, 0, 0))
        self.assertEqual({r["id"] for r in self.activity.rows()}, {other["id"], row["id"]})

        # Also one with the same choice, when its models go on beside a long run.
        for i in range(2):
            self.online(300 + i, 3000 + i, await self.model(f"new {i}.safetensors", seed=30 + i))
        with mock.patch.object(self.client, "version_by_hash", side_effect=LmpError("offline")):
            again = await self.run_all(category="loras")
        self.assertEqual(again["status"], "attention")
        self.examples.first = "running"
        wide = await self.repair.start(category="checkpoints")
        beside = await self.repair.start(category="loras")
        self.assertNotIn(beside, (wide, again["id"]))
        self.assertIsNone(self.activity.get(again["id"]))

    async def test_new_images_are_looked_for_when_somebody_asks_for_this_model(self):
        one = await self.complete("a.safetensors", 1, 100, 1001)
        two = await self.complete("b.safetensors", 2, 200, 2001)
        self.online(100, 1001, one)
        self.online(200, 2001, two)
        for scope, models, refreshed in (({"ids": [one.id]}, 1, {1001}), ({"ids": [one.id, two.id]}, 0, set()),
                                         ({"category": "loras"}, 0, set()),
                                         ({"category": "loras", "full": True}, 2, {1001, 2001})):
            self.assertEqual((await self.repair.estimate(**scope))["models"], models, scope)
            self.examples.calls.clear()
            await self.run_all(**scope)
            self.assertEqual({call[2] for call in self.examples.calls if call[-1] == "refresh"}, refreshed, scope)

    async def test_follows_models_that_move(self):
        entries = [await self.model(f"{i}.safetensors", seed=i) for i in range(8)]
        for i, entry in enumerate(entries):
            self.online(100 + i, 1000 + i, entry)
        identify, started, moved = self.repair._identify, [], {}

        async def while_it_runs(entry, full):
            started.append(entry.stem)
            if len(started) == 1:
                os.unlink(entries[0].path)
                await self.library.forget(entries[0].id)
                for i in range(1, 8):  # those that are asked about at this moment, and those that wait
                    moved[i] = await self.fileops.rename(entries[i], f"x{i}")
                await self.fileops.rename(moved[1], "y1")
            return await identify(entry, full)

        with mock.patch.object(self.repair, "_identify", while_it_runs):
            row = await self.run_all()
        self.assertEqual((row["status"], self.numbers(row)), ("done", (8, 8, 7, 0, 0)))
        self.assertEqual({entry.stem: entry.meta["version_id"] for entry in self.library.entries("loras")},
                         {"y1": 1001, **{f"x{i}": 1000 + i for i in range(2, 8)}})
        self.assertGreater(len(started), 7)  # some were in the middle and had to begin again
        self.assertEqual(len(self.activity.rows()), 1)

    async def test_goes_on_after_its_folder_got_another_name(self):
        entry = await self.model("S/deep/a.safetensors", seed=1)
        self.online(100, 1001, entry)
        self.online(200, 2001, await self.model("S/deep/b.safetensors", seed=2))
        for folder in ("S", "S/deep"):
            with mock.patch.object(self.client, "version_by_hash", side_effect=LmpError("offline")):
                self.assertEqual((await self.run_all(category="loras", folder=folder))["status"], "attention")
        rows = self.activity.rows()
        await self.fileops.rename_folder("loras", "S", "T")
        self.assertEqual([row["_scope"]["folder"] for row in rows], ["T", "T/deep"])
        self.assertEqual(await self.repair.start(category="loras", folder="T"), rows[0]["id"])
        self.assertEqual(self.activity.rows(), [rows[0]])  # its models are among those of the other one
        await until(lambda: rows[0]["status"] == "done")
        self.assertEqual(self.numbers(rows[0]), (2, 2, 2, 0, 0))
        self.assertEqual(self.library.find(entry.id).meta["version_id"], 1001)

    async def test_the_problem_of_a_model_that_moved(self):
        entry = await self.model("a.safetensors", seed=1)
        await self.model("b.safetensors", seed=2)
        self.online(100, 1001, entry)
        self.examples.first = "partial"
        await self.run_all()
        problem = self.activity.rows()[1]
        renamed = await self.fileops.rename(self.again(entry), "c")
        self.assertEqual(await self.repair.start(ids=[renamed.id]), problem["id"])  # not a second row
        await until(lambda: problem["status"] == "attention" and problem["id"] not in self.repair._runs)
        await self.close()
        await self.open()
        self.examples.first = "done"
        problem = self.activity.get(problem["id"])
        await self.repair.retry(problem["id"])
        await until(lambda: problem["status"] == "done")
        self.assertEqual((problem["ok"], self.examples.calls[-1][:3]), (1, ("enqueue", 100, 1001)))

    async def test_one_model_without_an_answer_does_not_stop_the_others(self):
        for i in range(9):
            self.online(100 + i, 1000 + i, await self.model(f"{i}.safetensors", seed=i))
        self.mock.fail("^/api/v1/models/104", 500, times=None)
        row = await self.run_all()
        self.assertEqual((row["status"], self.numbers(row)), ("done", (9, 9, 8, 1, 0)))
        problem = self.activity.rows()[1]
        self.assertEqual((problem["name"], problem["error"]["code"]), ("4", "civitai_down"))
        await self.repair.retry(problem["id"])
        await until(lambda: problem["status"] == "attention")
        self.assertEqual(problem["error"]["code"], "civitai_down")

    async def test_the_only_models_with_a_question_get_no_answer(self):
        for i in range(3):
            await self.complete(f"{i}.safetensors", i, 100 + i, 1000 + i)
            self.examples.damaged.add(1000 + i)
        for i in range(3, 6):
            self.online(100 + i, 1000 + i, await self.model(f"{i}.safetensors", seed=i))
            self.mock.fail(f"^/api/v1/models/{100 + i}", 500, times=None)
        for _ in range(2):
            row = await self.run_all()
            self.assertEqual((row["status"], self.numbers(row)), ("done", (6, 6, 3, 3, 0)))
            self.assertEqual(sorted((problem["name"], problem["error"]["code"]) for problem in self.activity.rows()
                                    if problem["status"] == "attention"), [(str(i), "civitai_down") for i in range(3, 6)])

    async def test_a_surprise_with_one_model_does_not_stop_the_others(self):
        for i in range(3):
            self.online(100 + i, 1000 + i, await self.model(f"{i}.safetensors", seed=i))
        store = self.repair._store

        async def surprise(entry, *args, **options):
            if entry.stem == "1":
                raise KeyError("odd")
            return await store(entry, *args, **options)

        with mock.patch.object(self.repair, "_store", surprise), self.assertLogs("lora_manager_plus", "ERROR"):
            row = await self.run_all()
        self.assertEqual((row["status"], self.numbers(row)), ("done", (3, 3, 2, 1, 0)))
        problem = self.activity.rows()[1]
        self.assertEqual((problem["name"], problem["error"]["code"]), ("1", "internal"))

    async def test_many_small_runs_share_the_places(self):
        entries = [await self.model(f"{i}.safetensors", seed=i) for i in range(12)]
        identify, now, peak = self.repair._identify, 0, 0

        async def count(entry, full):
            nonlocal now, peak
            now += 1
            peak = max(peak, now)
            try:
                return await identify(entry, full)
            finally:
                now -= 1

        with mock.patch.object(self.repair, "_identify", count):
            for entry in entries:
                await self.repair.start(ids=[entry.id])
            await until(lambda: all(row["status"] == "done" for row in self.activity.rows()))
        self.assertEqual((peak, sum(row["not_found"] for row in self.activity.rows())), (4, 12))

    async def test_one_model_does_not_wait_until_a_wide_run_has_read_its_files(self):
        one = await self.complete("one.safetensors", 0, 100, 1001)
        for i in range(1, 6):
            await self.model(f"{i}.safetensors", seed=i)
        reading = asyncio.Event()

        async def read_for_minutes(path):
            reading.set()
            await asyncio.Event().wait()

        with mock.patch.object(self.hasher, "sha256", read_for_minutes):
            await self.repair.start(category="loras", full=True)
            await reading.wait()
            await asyncio.sleep(0.05)  # all workers of the run are waiting
            self.assertEqual((await self.run_all(ids=[one.id]))["status"], "done")

    async def test_missing_images_that_go_on_after_a_restart(self):
        entry = await self.model("a.safetensors", seed=1)
        self.online(100, 1001, entry)
        self.examples.first = "partial"
        row = await self.run_all()
        self.assertEqual((row["status"], row["error"]["code"]), ("attention", "examples_missing"))
        await self.close()
        await self.open()
        self.examples.first = "running"
        await self.repair.resume()
        row = self.activity.get(row["id"])
        await until(lambda: 1001 in self.examples.jobs)
        self.assertEqual(row["status"], "running")
        self.examples.set(1001, "done")
        self.assertEqual((row["status"], row["error"]), ("done", None))

    async def test_only_what_is_missing(self):
        entry = await self.model("a.safetensors", seed=1, cover=True)
        cover = Path(self.again(entry).preview).read_bytes()
        self.online(100, 1001, entry)
        await self.run_all()
        self.assertEqual(Path(self.again(entry).preview).read_bytes(), cover)
        self.assertEqual(self.mock.count("width="), 0)

    async def test_waits_for_the_images_of_all_models(self):
        entries = [await self.model(f"{i}.safetensors", seed=i) for i in range(6)]
        for i, entry in enumerate(entries):
            self.online(100 + i, 1000 + i, entry)
        self.examples.first = "waiting"
        row = self.activity.get(await self.repair.start(category="loras"))
        await until(lambda: len(self.examples.jobs) == 6 and row["phase"] == "examples")
        self.assertEqual((row["status"], row["done"]), ("running", 0))
        for i in range(5):
            self.examples.set(1000 + i, "done")
        self.assertEqual((row["status"], self.numbers(row)), ("running", (6, 5, 5, 0, 0)))
        self.assertEqual(self.activity.snapshot()["active"][0]["done"], 5)
        self.examples.set(1005, "partial", saved=1, failed=3)
        self.assertEqual((row["status"], self.numbers(row)), ("done", (6, 6, 5, 1, 0)))

        problem = next(r for r in self.activity.rows() if r is not row)
        self.assertEqual((problem["kind"], problem["status"], problem["installed_id"]),
                         ("repair", "attention", entries[5].id))
        self.assertEqual((problem["error"]["code"], problem["error"]["params"]["missing"]), ("examples_missing", 3))
        self.examples.first = "running"
        await self.repair.retry(problem["id"])
        await until(lambda: problem["examples"] and problem["phase"] == "examples")
        self.assertEqual(self.activity.snapshot()["active"][0]["examples"]["state"], "running")
        self.examples.set(1005, "done")
        self.assertEqual((problem["status"], problem["error"]), ("done", None))

    async def test_a_later_run_that_succeeds_clears_the_problem(self):
        entry = await self.model("a.safetensors", seed=1)
        await self.model("b.safetensors", seed=2)
        self.online(100, 1001, entry)
        self.examples.first = "partial"
        await self.run_all()
        self.assertEqual([r["status"] for r in self.activity.rows()], ["done", "attention"])
        self.examples.first = "done"
        await self.run_all()
        self.assertEqual([r["status"] for r in self.activity.rows()], ["done", "done"])

    async def test_one_broken_model_does_not_stop_the_others(self):
        broken = await self.model("a.safetensors", seed=1)
        good = await self.model("b.safetensors", seed=2)
        self.online(100, 1001, broken)
        self.online(200, 2001, good)
        self.mock.fail(r"/api/v1/models/100", 400, times=None)
        row = await self.run_all()
        self.assertEqual((row["status"], self.numbers(row)), ("done", (2, 2, 1, 1, 0)))
        problem = self.activity.rows()[1]
        self.assertEqual((problem["name"], problem["status"]), ("a", "attention"))
        os.unlink(broken.path)
        await self.library.scan("loras")
        await self.repair.retry(problem["id"])  # the model is gone, and so is the problem
        self.assertIsNone(self.activity.get(problem["id"]))

    async def test_no_connection_stops_the_run(self):
        entry = await self.model("a.safetensors", seed=1)
        for i in range(2, 8):
            await self.model(f"{i}.safetensors", seed=i)
        self.online(100, 1001, entry)
        self.mock.fail("by-hash", 503, times=None)
        row = await self.run_all()
        await asyncio.sleep(0.05)  # the other workers stop
        self.assertEqual((row["status"], row["phase"], row["error"]["code"]), ("attention", None, "civitai_down"))
        self.assertEqual(len(self.activity.rows()), 1)
        self.mock.clear_faults()
        await self.repair.retry(row["id"])
        await until(lambda: row["status"] == "done")
        self.assertEqual(self.numbers(row), (7, 7, 1, 0, 6))

    async def test_new_files_do_not_wait_for_a_long_run(self):
        first = await self.model("a.safetensors", seed=1)
        self.online(100, 1001, first)
        self.examples.first = "running"
        wide = await self.repair.start(category="loras")
        self.assertEqual(await self.repair.start(category="loras"), wide)
        new = await self.model("new.safetensors", seed=2)
        other = await self.model("c.safetensors", seed=3, category="checkpoints")
        self.online(200, 2001, new)
        self.online(300, 3001, other)
        found = await self.repair.estimate(category="loras")
        self.assertEqual((found["models"], found["others"]), (1, 0))
        beside = [await self.repair.start(category=category) for category in ("loras", "checkpoints")]
        self.assertEqual(len({wide, *beside}), 3)
        await until(lambda: {1001, 2001, 3001} <= set(self.examples.jobs))
        self.assertEqual((await self.repair.estimate(category="loras"))["models"], 0)
        await until(lambda: all(row["phase"] == "examples" for row in self.activity.rows()))
        for version_id in (1001, 2001, 3001):
            self.examples.set(version_id, "done")
        self.assertEqual([self.numbers(row) for row in self.activity.rows()], [(1, 1, 1, 0, 0)] * 3)

    async def test_a_second_full_run_waits_and_single_ones_do_not(self):
        entry = await self.model("a.safetensors", seed=1)
        other = await self.model("b.safetensors", seed=2)
        self.online(100, 1001, entry)
        self.online(200, 2001, other)
        self.examples.first = "running"
        wide = await self.repair.start(category="loras")
        with self.assertRaises(LmpError) as caught:
            await self.repair.start(category="checkpoints", full=True)
        self.assertEqual((caught.exception.code, caught.exception.status), ("task_running", 409))
        single = await self.repair.start(ids=[entry.id])
        self.assertNotEqual(single, wide)
        self.assertEqual(await self.repair.start(ids=[entry.id]), single)
        await until(lambda: {1001, 2001} <= set(self.examples.jobs))
        await until(lambda: all(r["phase"] == "examples" for r in self.activity.rows()))
        await self.repair.cancel(wide)
        # 1001 is still wanted by the other run.
        self.assertEqual([call for call in self.examples.calls if call[0] == "cancel"], [("cancel", 2001)])
        self.examples.set(1001, "done")
        self.assertEqual([r["status"] for r in self.activity.rows()], ["done"])

    async def test_full_drive_and_restart(self):
        entry = await self.model("a.safetensors", seed=1)
        await self.model("b.safetensors", seed=2)
        self.online(100, 1001, entry)
        self.examples.first = "running"
        row = self.activity.get(await self.repair.start(category="loras"))
        await until(lambda: row["phase"] == "examples" and row["done"] == 1)
        self.examples.set(1001, "paused", error={"code": "disk_full", "params": {"needed": 2, "free": 1}})
        self.assertEqual((row["status"], row["error"]["code"]), ("attention", "disk_full"))
        await self.close()
        await self.open()
        row = self.activity.get(row["id"])
        await self.repair.resume()
        await until(lambda: row["status"] == "done")
        self.assertEqual(self.numbers(row), (1, 1, 1, 0, 0))  # the other one is unknown, and that is known
        self.assertEqual(self.mock.count("by-hash"), 2)

    async def test_folder_ids_and_nothing(self):
        await self.model("x/a.safetensors", seed=1)
        await self.model("x/y/b.safetensors", seed=2)
        await self.model("z.safetensors", seed=3)
        checkpoint = await self.model("c.safetensors", seed=4, category="checkpoints")
        self.assertEqual((await self.run_all(category="loras", folder="x"))["count"], 2)
        row = await self.run_all(ids=[checkpoint.id])
        self.assertEqual((row["count"], row["category"], row["file_name"]), (1, "checkpoints", "c.safetensors"))
        self.assertEqual(self.numbers(await self.run_all(category="vae")), (0, 0, 0, 0, 0))
        with self.assertRaises(LmpError):
            await self.repair.start(ids=["gone"])

    async def test_estimate(self):
        await self.model("a.safetensors", seed=1)
        await self.complete("b.safetensors", 2, 200, 2001)
        missing = await self.complete("c.safetensors", 3, 300, 3001)
        del self.examples.jobs[3001]
        self.assertEqual(await self.repair.estimate(category="loras"),
                         {"models": 2, "others": 0, "in_work": 0, "waits_for": None, "known_bytes_per_model": 30, "free": 10**12})
        only_new = await self.repair.estimate(category="loras", unmatched=True)
        self.assertEqual((only_new["models"], only_new["others"]), (1, 1))
        only_new = await self.repair.estimate(category="loras", unmatched=True, full=True)
        self.assertEqual((only_new["models"], only_new["others"]), (1, 2))
        self.assertEqual((await self.repair.estimate(ids=[missing.id]))["models"], 1)

        async def nothing(*_):
            return {"bytes": 0, "versions": 0, "free": None, "orphans": []}

        self.examples.usage = nothing
        self.assertEqual((await self.repair.estimate())["known_bytes_per_model"], TYPICAL_BYTES)
        self.assertEqual(self.mock.requests, [])


class Link(RepairCase):
    async def test_link(self):
        entry = await self.model("a.safetensors", seed=1)
        self.library.favorites.set(entry, True)
        await self.run_all()  # CivitAI does not know this file
        self.online(100, 1001, name="Chosen")
        self.online(100, 1002)
        linked = await self.repair.link(entry, "https://civitai.com/models/100/some-name?modelVersionId=1001")
        self.assertEqual((linked.meta["model_id"], linked.meta["version_id"]), (100, 1001))
        self.assertEqual((linked.meta["file_id"], linked.meta["model_name"]), (None, "Chosen"))
        self.assertTrue(linked.preview)
        self.assertTrue(self.library.favorites.is_favorite(100))
        self.assertEqual(self.examples.calls[-1], ("enqueue", 100, 1001, "repair"))
        self.assertEqual(await self.db.run(lambda conn: conn.execute("SELECT * FROM lookups").fetchall()), [])

    async def test_link_without_a_version_finds_the_fitting_one(self):
        entry = await self.model("a.safetensors", seed=1)
        self.online(100, 1001, entry)
        self.mock.add_version(100, 1002, "newest", published_at="2026-05-01T00:00:00.000Z")
        self.mock.add_file(1002, "other.safetensors", data=b"other")
        linked = await self.repair.link(entry, "100")
        self.assertEqual(linked.meta["version_id"], 1001)
        self.assertEqual(linked.meta["file_id"], self.mock.version(1001).files[0].id)

    async def test_link_to_another_model_changes_the_cover(self):
        entry = await self.model("a.safetensors", seed=1, sidecar={"model_id": 200, "version_id": 2001})
        self.online(200, 2001)
        self.online(100, 1001)
        await self.run_all()
        wrong = Path(self.again(entry).preview).read_bytes()
        linked = await self.repair.link(self.again(entry), "https://civitai.com/models/100")
        self.assertEqual(linked.meta["version_id"], 1001)
        self.assertNotEqual(Path(linked.preview).read_bytes(), wrong)
        covers = [name for name in os.listdir(self.env.roots("loras")[0]) if "preview" in name]
        self.assertEqual(len(covers), 1)
        self.assertEqual([name for name in os.listdir(self.env.data_dir) if name.startswith("cover-")], [])

    async def test_link_keeps_the_cover_and_the_mark_of_the_user(self):
        self.online(200, 2001)
        self.online(100, 1001)
        old = {"model_id": 200, "version_id": 2001}
        chosen = await self.model("a.safetensors", seed=1, sidecar=old)
        await self.run_all()
        picture = helpers.make_png(os.path.join(self.base, "mine.png"))
        chosen = await self.fileops.set_cover(self.again(chosen), picture)
        by_hand = await self.model("b.safetensors", seed=2, sidecar=old, cover=True)
        self.library.favorites.set(chosen, True)
        for entry in (chosen, by_hand):
            cover = Path(entry.preview).read_bytes()
            linked = await self.repair.link(entry, "https://civitai.com/models/100")
            self.assertEqual((linked.meta["version_id"], linked.preview), (1001, entry.preview))
            self.assertEqual(Path(linked.preview).read_bytes(), cover)
        self.assertTrue(self.library.favorites.is_favorite(100))

    async def test_bad_address(self):
        entry = await self.model("a.safetensors", seed=1)
        for ref, code in (("hello", "bad_ref"), ("https://civitai.com/models/999", "not_found")):
            with self.assertRaises(LmpError) as caught:
                await self.repair.link(entry, ref)
            self.assertEqual(caught.exception.code, code)


if __name__ == "__main__":
    unittest.main()
