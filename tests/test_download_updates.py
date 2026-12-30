import asyncio
import json
import os
import tempfile
import unittest

import helpers
from test_download import FakeClient

from lmp.config import Settings
from lmp.db import Database
from lmp.library import Library
from lmp.tasks import TaskManager
from lmp.thumbs import Thumbs
from lmp.updates import MODELS_PER_REQUEST, Updates
from lmp.util import LmpError


def version(id, day, base_model="SDXL 1.0", published=True):
    return {"id": id, "name": f"v{id}", "baseModel": base_model, "files": [], "images": [],
            "publishedAt": f"2026-01-{day:02}T00:00:00.000Z" if published else None}


class UpdatesCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)  # unittest turns it on, and it makes every step slow
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.env = helpers.FakeEnv(temp.name)
        settings = Settings(self.env.data_dir)
        self.db = Database(os.path.join(self.env.data_dir, "lmp.db"))
        await self.db.open()
        self.addAsyncCleanup(self.db.close)
        thumbs = Thumbs(os.path.join(self.env.data_dir, "thumbs"))
        self.addCleanup(thumbs.close)
        self.tasks = TaskManager()
        self.library = Library(self.env, self.db, settings, thumbs, self.tasks, lambda: self.env.data_dir)
        await self.library.start()
        self.addAsyncCleanup(self.library.close)
        self.addAsyncCleanup(self.tasks.close)
        self.client = FakeClient(settings, "http://127.0.0.1:1", "http://127.0.0.1:1")
        self.updates = Updates(self.db, self.client, self.library, self.tasks)
        await self.updates.start()

    async def installed(self, model_id, version_id, folder="", base_model="SDXL 1.0"):
        path = helpers.make_model(os.path.join(self.env.roots("loras")[0], folder, f"{version_id}.safetensors"))
        with open(os.path.splitext(path)[0] + ".json", "w", encoding="utf-8") as f:
            json.dump({"model_id": model_id, "version_id": version_id, "base_model": base_model}, f)
        return await self.library.register_file("loras", path)

    async def check(self, **scope):
        task = self.updates.check(**scope)
        await task.wait()
        return task

    async def test_newest_version_with_the_same_base_model(self):
        self.client.add(1, [version(14, 9, "Flux.1 D"), version(15, 8, published=False), version(13, 7),
                            version(12, 6), version(11, 1)])
        self.client.add(2, [version(22, 2, "Flux.1 D"), version(21, 1)])
        for model_id, version_id in ((1, 11), (2, 21)):
            await self.installed(model_id, version_id)
        task = await self.check(category="loras")
        self.assertEqual((task.status, task.total, task.done, task.result), ("done", 2, 2, {"updates": 1}))
        self.assertEqual(self.updates.for_version(11), {"version_id": 13, "version_name": "v13"})
        self.assertIsNone(self.updates.for_version(21))
        self.assertEqual([call[0] for call in self.client.asked].count("models"), 1)

        again = Updates(self.db, self.client, self.library, self.tasks)
        await again.start()
        self.assertEqual(again.for_version(11), {"version_id": 13, "version_name": "v13"})
        # The newest one is installed by now: nothing is counted, and the page asks by_version for the rest.
        await self.installed(1, 13)
        self.assertEqual((await self.check(category="loras")).result, {"updates": 0})
        self.assertIsNone(self.updates.for_version(13))

    async def test_an_update_that_was_withdrawn(self):
        entry = await self.installed(1, 11)
        self.client.add(1, [version(12, 2), version(11, 1)])
        await self.check(ids=[entry.id])
        self.assertIsNotNone(self.updates.for_version(11))
        self.client.add(1, [version(11, 1)])
        await self.check(ids=[entry.id])
        self.assertIsNone(self.updates.for_version(11))
        again = Updates(self.db, self.client, self.library, self.tasks)
        await again.start()
        self.assertIsNone(again.for_version(11))

    async def test_models_that_the_list_does_not_show(self):
        self.client.add(1, [version(12, 2), version(11, 1)])
        self.client.models[1]["minor"] = True   # only its own page has it
        await self.installed(1, 11)
        await self.installed(2, 21)             # deleted from CivitAI
        task = await self.check(category="loras")
        self.assertEqual((task.status, task.done), ("done", 2))
        self.assertEqual(self.updates.for_version(11)["version_id"], 12)

    async def test_many_models_in_few_requests(self):
        for i in range(1, MODELS_PER_REQUEST + 2):
            self.client.add(i, [version(1000 + i, 2), version(i, 1)])
            await self.installed(i, i, folder="x" if i == 1 else "")
        task = await self.check(category="loras")
        self.assertEqual(task.result, {"updates": MODELS_PER_REQUEST + 1})
        self.assertEqual([len(call[1]) for call in self.client.asked if call[0] == "models"], [MODELS_PER_REQUEST, 1])
        self.assertEqual((await self.check(category="loras", folder="x")).total, 1)

    async def test_errors_end_the_task(self):
        await self.installed(1, 11)

        async def offline(ids):
            raise LmpError("offline")

        self.client.models_by_ids = offline
        task = await self.check(category="loras")
        self.assertEqual((task.status, task.errors[0]["code"]), ("error", "offline"))
        with self.assertRaises(LmpError):
            self.updates.check(ids=["gone"])


if __name__ == "__main__":
    unittest.main()
