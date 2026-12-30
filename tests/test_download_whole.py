"""Everything together: downloads and repair runs with the real example images, against the mock CivitAI."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import helpers
from mock_civitai import MockCivitai
from test_download import content, until

from lmp import downloader, examples as examples_module
from lmp.activity import Activity
from lmp.civitai import CivitaiClient
from lmp.config import Settings
from lmp.db import Database
from lmp.downloader import Downloads
from lmp.examples import GB, Examples
from lmp.fileops import FileOps
from lmp.favorites import Favorites
from lmp.hashing import Hasher
from lmp.library import Library
from lmp.repair import Repair
from lmp.tasks import TaskManager
from lmp.thumbs import Thumbs


class Whole(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)  # unittest turns it on, and it makes every step slow
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.free = 100 * GB
        for module, name, value in (
                (downloader, "WAITS", (0.05,) * 4), (downloader, "BLOCK", 64 * 1024), (downloader, "RESERVE", 0),
                (examples_module, "RETRY_WAIT", 0.01), (examples_module, "DISK_WAIT", 0.05),
                (examples_module, "NOTIFY_WAIT", 0.02), (examples_module, "free_space", lambda folder: self.free)):
            patcher = mock.patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.env = helpers.FakeEnv(os.path.join(temp.name, "資料 #1"))
        self.mock = await MockCivitai().start()
        self.addAsyncCleanup(self.mock.stop)
        await self.open()
        self.addAsyncCleanup(self.close)

    async def open(self):
        """The order in which the program starts its parts."""
        env, self.settings = self.env, Settings(self.env.data_dir)
        self.db = Database(os.path.join(env.data_dir, "lmp.db"))
        await self.db.open()
        self.client = CivitaiClient(self.settings, self.mock.url, self.mock.media_hosts)
        self.client.backoff = 0.01
        self.thumbs = Thumbs(os.path.join(env.data_dir, "thumbs"))
        self.tasks = TaskManager()
        self.hasher = Hasher(self.db, env)
        self.examples = Examples(env, self.db, self.client, self.settings, self.thumbs, self.examples_changed)
        self.library = Library(env, self.db, self.settings, self.thumbs, self.tasks, self.examples.dir)
        self.library.favorites = Favorites(env.data_dir)
        fileops = FileOps(env, self.library, self.hasher, self.library.favorites, self.tasks, self.settings,
                          self.thumbs)
        self.activity = Activity(self.db)
        self.downloads = Downloads(env, self.db, self.client, self.settings, self.library, self.examples,
                                   self.activity, self.hasher)
        self.repair = Repair(env, self.db, self.client, self.settings, self.library, self.examples, self.activity,
                             self.hasher, fileops)
        await self.activity.start()
        await self.library.start()
        await self.examples.start()
        await self.downloads.start()
        await self.repair.resume()

    def examples_changed(self, version_id):
        self.downloads.examples_changed(version_id)
        self.repair.examples_changed(version_id)

    async def close(self):
        await self.downloads.close()
        await self.repair.close()
        await self.examples.close()
        await self.client.close()
        await self.tasks.close()
        await self.library.close()
        self.thumbs.close()
        await self.db.close()

    def publish(self, model_id=100, version_id=1001, images=3, seed=1):
        self.mock.add_model(model_id, "水彩 LoRA")
        self.mock.add_version(model_id, version_id)
        self.mock.add_file(version_id, "水彩.safetensors", data=content(seed))
        return self.mock.add_images(version_id, images)

    async def download(self, model_id=100, version_id=1001):
        result = await self.downloads.add([{"model_id": model_id, "version_id": version_id}])
        return self.activity.get(result["added"][0]["id"])

    def saved(self, model_id=100, version_id=1001):
        folder = Path(self.examples.dir(), str(model_id), str(version_id))
        return sorted(path.name for path in folder.glob("*.*")) if folder.exists() else []

    async def test_download_with_all_images(self):
        self.publish(images=5)
        self.mock.cut_after(500_000)
        row = await self.download()
        seen = []
        while row["status"] != "done":
            self.assertNotEqual(row["status"], "attention", row["error"])
            seen.append((row["phase"], len(self.saved())))
            await asyncio.sleep(0.005)
        self.assertEqual(len(self.saved()), 5)
        self.assertIn("examples", [phase for phase, _ in seen])
        self.assertEqual((row["examples"]["expected"], row["examples"]["saved"]), (5, 5))
        self.assertEqual(Path(row["_path"]).read_bytes(), content(1))
        self.assertEqual(self.mock.count("^/signed/"), 2)
        info = json.loads(Path(self.examples.dir(), "100", "info.json").read_text("utf-8"))
        self.assertEqual(info["saved_by"], "download")
        self.assertEqual(self.library.get(row["installed_id"]).meta["model_name"], "水彩 LoRA")

        # Everything is there: a repair run needs no network.
        before = len(self.mock.requests)
        repair = self.activity.get(await self.repair.start(category="loras"))
        await until(lambda: repair["status"] == "done")
        self.assertEqual((repair["count"], len(self.mock.requests)), (0, before))

        # Somebody has deleted a picture: only that one is fetched.
        Path(self.examples.dir(), "100", "1001", self.saved()[2]).unlink()
        self.assertEqual((await self.repair.estimate(category="loras"))["models"], 1)
        repair = self.activity.get(await self.repair.start(category="loras"))
        await until(lambda: repair["status"] == "done")
        self.assertEqual((repair["count"], repair["ok"], len(self.saved())), (1, 1, 5))
        self.assertEqual(sum("/original" in str(request) for request in self.mock.requests[before:]), 1)

        # The whole drive is away: that is no reason to fetch everything again.
        with mock.patch.object(self.examples, "dir", lambda: str(Path(self.env.data_dir, "away", "examples"))):
            self.assertEqual((await self.repair.estimate(category="loras"))["models"], 0)

    async def test_restart_in_the_middle(self):
        images = self.publish(images=6)
        self.mock.speed = 1_000_000
        row = await self.download()
        await until(lambda: row["received"] > 200_000)
        await self.close()
        self.mock.speed = 0
        # The second start is stopped while the images arrive.
        self.mock.fail(images[-1].uuid + "/original", 503, times=None)
        await self.open()
        row = self.activity.get(row["id"])
        await until(lambda: len(self.saved()) >= 2)
        self.assertEqual(self.mock.requests[-1].server, "cdn")
        await self.close()
        self.mock.clear_faults()
        await self.open()
        row = self.activity.get(row["id"])
        await until(lambda: row["status"] == "done")
        self.assertEqual(len(self.saved()), 6)
        self.assertEqual(Path(row["_path"]).read_bytes(), content(1))
        self.assertEqual([request.headers.get("Range") is not None for request in self.mock.requests
                          if request.path.startswith("/signed/")], [False, True])

    async def test_missing_image_and_retry(self):
        images = self.publish(images=3)
        self.mock.fail(images[1].uuid + "/original", 400, times=None)
        row = await self.download()
        await until(lambda: row["status"] == "attention" and row["id"] not in self.downloads._tasks)
        self.assertEqual((row["error"]["code"], row["error"]["params"]["missing"]), ("examples_missing", 1))
        self.assertTrue(os.path.exists(row["_path"]))
        self.mock.clear_faults()
        await self.downloads.retry(row["id"])
        await until(lambda: row["status"] == "done")
        self.assertEqual(len(self.saved()), 3)

    async def test_full_drive_goes_on_by_itself(self):
        self.publish()
        self.free = GB
        row = await self.download()
        await until(lambda: row["status"] == "attention")
        self.assertEqual(row["error"], {"code": "disk_full", "params": {"needed": 10 * GB, "free": GB}})
        self.free = 100 * GB
        await until(lambda: row["status"] == "done")
        self.assertEqual((row["error"], len(self.saved())), (None, 3))

    async def test_model_deleted_while_images_arrive(self):
        images = self.publish()
        self.mock.fail(images[0].uuid + "/original", 429, times=None, headers={"Retry-After": "30"})
        row = await self.download()
        await until(lambda: row["installed_id"] and row["examples"])
        await self.examples.pause_for_delete(1001)
        self.assertIsNone(self.activity.get(row["id"]))

    async def test_key_needed(self):
        self.publish()
        self.mock.login_required.add(1001)
        self.mock.api_key = "test"
        row = await self.download()
        await until(lambda: row["status"] == "attention" and row["id"] not in self.downloads._tasks)
        self.assertEqual(row["error"]["code"], "key_needed")
        self.assertFalse(os.path.exists(os.path.dirname(row["_path"])))  # no empty folder for a refused download
        self.settings.update({"civitai_api_key": "test"})
        await self.downloads.retry(row["id"])
        await until(lambda: row["status"] == "done")

    async def test_save_without_a_model(self):
        self.publish(images=2)
        self.mock.add_version(100, 1002, published_at="2026-03-01T00:00:00.000Z")
        self.mock.add_images(1002, 1)
        row = self.activity.get(await self.downloads.save(100, "all"))
        await until(lambda: row["status"] == "done")
        self.assertEqual((len(self.saved()), len(self.saved(version_id=1002))), (2, 1))
        self.assertEqual((row["examples"]["expected"], row["examples"]["saved"]), (3, 3))
        self.assertEqual((await self.examples.load_info(100))["saved_by"], "user")
        self.assertEqual(self.mock.count("/download/"), 0)

    async def test_saving_twice_at_once_gives_one_row(self):
        self.publish(images=1)
        ids = await asyncio.gather(self.downloads.save(100, "all"), self.downloads.save(100, "all"))
        self.assertEqual((ids[0], len(self.activity.rows())), (ids[1], 1))
        await until(lambda: self.activity.get(ids[0])["status"] == "done")

    async def test_a_saved_row_is_not_done_before_all_its_versions_are(self):
        self.publish(images=1)
        self.mock.add_version(100, 1002, published_at="2026-03-01T00:00:00.000Z")
        self.mock.add_images(1002, 1)
        enqueue, seen = self.examples.enqueue, []

        async def slow(*args):
            await enqueue(*args)
            await until(lambda: self.examples.state(args[1])["state"] == "done")
            seen.append(self.activity.rows()[0]["status"])

        with mock.patch.object(self.examples, "enqueue", slow):
            row = self.activity.get(await self.downloads.save(100, "all"))
            await until(lambda: row["status"] == "done")
        self.assertEqual(seen, ["running", "running"])

    async def test_images_that_the_author_adds_later(self):
        self.publish(images=2)
        row = await self.download()
        await until(lambda: row["status"] == "done")
        ways = (lambda: self.repair.start(ids=[row["installed_id"]]), lambda: self.downloads.save(100, [1001]),
                lambda: self.repair.start(ids=[row["installed_id"]], full=True))
        for number, again in enumerate(ways, 3):
            self.mock.add_images(1001, 1)
            other = self.activity.get(await again())
            await until(lambda: other["status"] == "done")
            self.assertEqual(len(self.saved()), number)

    async def test_a_download_row_goes_and_a_repair_run_still_gets_its_images(self):
        images = self.publish()
        with mock.patch.object(examples_module, "RETRY_WAIT", 60):
            self.mock.fail(images[0].uuid + "/original", 500, times=1)
            row = await self.download()
            await until(lambda: row["installed_id"] and row["examples"])
            repair = self.activity.get(await self.repair.start(ids=[row["installed_id"]]))
            await until(lambda: repair["phase"] == "examples")
            await self.downloads.cancel(row["id"])
        self.assertEqual(repair["status"], "running")
        self.assertIn(self.examples.state(1001)["state"], ("waiting", "running"))
        await self.examples.cancel(1001)
        await self.examples.retry(1001)

    async def test_repair_of_a_bare_file(self):
        self.publish(images=4)
        path = os.path.join(self.env.roots("loras")[0], "renamed by me.safetensors")
        Path(path).write_bytes(content(1))
        entry = await self.library.register_file("loras", path)
        row = self.activity.get(await self.repair.start(category="loras"))
        await until(lambda: row["status"] == "done")
        self.assertEqual((row["count"], row["ok"], len(self.saved())), (1, 1, 4))
        entry = self.library.get(entry.id)
        self.assertEqual((entry.meta["version_id"], bool(entry.preview)), (1001, True))
        self.assertEqual((await self.repair.estimate(category="loras"))["models"], 0)


if __name__ == "__main__":
    unittest.main()
