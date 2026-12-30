"""Downloads against a real local file host: transfers, resuming, installing, the life of a row."""

import asyncio
import json
import logging
import os
import random
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import helpers
from mock_files import SECRET, MockFiles

from lmp import downloader
from lmp.activity import Activity
from lmp.civitai import CivitaiClient
from lmp.config import Settings
from lmp.db import Database
from lmp.downloader import Downloads
from lmp.favorites import Favorites
from lmp.fileops import FileOps
from lmp.hashing import Hasher, autov1
from lmp.library import Library
from lmp.sidecar import read_meta
from lmp.tasks import TaskManager
from lmp.thumbs import Thumbs
from lmp.util import LmpError

KEY = "k3y-that-must-not-leak"
SIZE = 1_500_000


def content(seed, size=SIZE):
    return random.Random(seed).randbytes(size)


class FakeExamples:
    """Knows the versions it was given. The test decides how their jobs go on."""

    def __init__(self):
        self.on_change = lambda version_id: None
        self.calls = []
        self.jobs = {}
        self.first = "done"  # the state a new job has at once
        self.damaged = set()  # versions whose files somebody has deleted
        self.files = {}  # version id → [(image, file)]

    def state(self, version_id):
        return self.jobs.get(version_id)

    def set(self, version_id, state, saved=0, failed=0, error=None):
        self.jobs[version_id] = {"state": state, "expected": 4, "saved": 4 if state == "done" else saved,
                                 "removed": 0, "failed": failed, "error": error}
        self.on_change(version_id)

    async def save_info(self, raw_model, saved_by):
        self.calls.append(("info", raw_model["id"], saved_by))

    async def enqueue(self, model_id, version_id, source="download", refresh=False):
        self.calls.append(("enqueue", model_id, version_id, source, *(["refresh"] if refresh else [])))
        if not self.jobs.get(version_id) or self.jobs[version_id]["state"] in ("partial", "paused"):
            self.set(version_id, self.first)

    async def cancel(self, version_id):
        self.calls.append(("cancel", version_id))
        self.set(version_id, "paused", error={"code": "cancelled", "params": {}})

    async def incomplete(self, versions):
        return self.damaged & set(versions)

    async def saved_files(self, model_id, version_id):
        return self.files.get(version_id, [])

    async def usage(self, installed_versions, favorite_models):
        return {"bytes": 60, "versions": 2, "free": 10**12, "orphans": []}


class FakeClient(CivitaiClient):
    """The real transfer code; model data comes from `models` instead of the API."""

    def __init__(self, settings, base_url, file_host):
        super().__init__(settings, base_url, [file_host])
        self.models = {}
        self.asked = []

    def add(self, model_id, versions, name="模型 A", type="LORA", creator="作者", tags=("style",)):
        self.models[model_id] = {
            "id": model_id, "name": name, "type": type, "creator": creator and {"username": creator},
            "tags": list(tags), "modelVersions": versions}

    async def model(self, id, fresh=False):
        self.asked.append(("model", id, fresh))
        if id not in self.models:
            raise LmpError("not_found", status=404)
        return json.loads(json.dumps(self.models[id]))

    async def models_by_ids(self, ids):
        self.asked.append(("models", tuple(ids)))
        return [await self.model(id) for id in ids if id in self.models and not self.models[id].get("minor")]

    async def version(self, id, fresh=False):
        self.asked.append(("version", id))
        for model in self.models.values():
            for version in model["modelVersions"]:
                if version["id"] == id:
                    return {**version, "modelId": model["id"]}
        raise LmpError("not_found", status=404)

    async def version_by_hash(self, h):
        self.asked.append(("hash", h.lower()))
        for model in self.models.values():
            for version in model["modelVersions"]:
                for file in version["files"]:
                    if h.lower() in (file["hashes"].get("AutoV1"), (file["hashes"].get("SHA256") or "").lower()):
                        return await self.version(version["id"])
        return None


class Rig:
    """The real modules around Downloads, on a temp folder. The same folder can be opened again."""

    def __init__(self, base, url, file_host):
        self.env = helpers.FakeEnv(base)
        self.settings = Settings(self.env.data_dir)
        self.settings.update({"civitai_api_key": KEY})
        self.db = Database(os.path.join(self.env.data_dir, "lmp.db"))
        self.thumbs = Thumbs(os.path.join(self.env.data_dir, "thumbs"))
        self.tasks = TaskManager()
        self.library = Library(self.env, self.db, self.settings, self.thumbs, self.tasks,
                               lambda: os.path.join(self.env.models_dir, "lmp_examples"))
        self.hasher = Hasher(self.db, self.env)
        self.client = FakeClient(self.settings, url, file_host)
        self.examples = FakeExamples()
        self.activity = Activity(self.db)
        self.downloads = Downloads(self.env, self.db, self.client, self.settings, self.library, self.examples,
                                   self.activity, self.hasher)
        self.examples.on_change = self.downloads.examples_changed

    async def open(self):
        await self.db.open()
        await self.library.start()
        await self.activity.start()

    async def close(self):
        await self.downloads.close()
        await self.client.close()
        await self.tasks.close()
        await self.library.close()
        self.thumbs.close()
        await self.db.close()

    def path(self, *parts, category="loras"):
        return os.path.join(self.env.models_dir, category, *parts)

    def parts(self):
        return [str(p) for p in Path(self.env.models_dir).rglob("*.lmp-*")]


async def until(condition, seconds=10):
    end = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > end:
            raise AssertionError("waited too long")
        await asyncio.sleep(0.01)


class DownloadCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)  # unittest turns it on, and it makes every step slow
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.base = temp.name
        for name, value in (("WAITS", (0.05,) * 4), ("BLOCK", 64 * 1024), ("RESERVE", 0)):
            patcher = mock.patch.object(downloader, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.files = MockFiles()
        await self.files.__aenter__()
        self.addAsyncCleanup(self.files.__aexit__)
        self.rig = Rig(self.base, self.files.url, self.files.file_host)
        await self.rig.open()
        self.addAsyncCleanup(self._close_rig)
        self.downloads, self.activity = self.rig.downloads, self.rig.activity
        self.client, self.examples = self.rig.client, self.rig.examples
        await self.downloads.start()

    async def _close_rig(self):
        await self.rig.close()  # a test may have put another one here

    def file(self, name, data, file_id, sha256=True, size=None, **more):
        """A file of the host, and what CivitAI says about it."""
        served = self.files.add(f"{file_id}", data)
        self.served = served
        return {
            "id": file_id, "name": name, "sizeKB": (size or len(data)) / 1024, "type": "Model", "primary": True,
            "pickleScanResult": "Success", "virusScanResult": "Success", "metadata": {"format": "SafeTensor"},
            "hashes": {"SHA256": served.sha256, "AutoV1": _autov1(data)} if sha256 else {},
            "downloadUrl": self.files.address(f"{file_id}"), **more,
        }

    @staticmethod
    def version(version_id, *files, images=(), **more):
        return {"id": version_id, "name": f"v{version_id}", "baseModel": "SDXL 1.0", "trainedWords": ["word"],
                "publishedAt": "2026-01-01T00:00:00.000Z", "files": list(files), "images": list(images), **more}

    async def start(self, model_id=1, version_id=11, **options):
        result = await self.downloads.add([{"model_id": model_id, "version_id": version_id}], **options)
        self.assertEqual((result["skipped"], result["choose"]), ([], []))
        return self.activity.get(result["added"][0]["id"])

    async def finished(self, row, status="done"):
        await until(lambda: row["status"] in ("done", "attention") and row["id"] not in self.downloads._tasks)
        self.assertEqual((row["status"], row["error"]) if status == "done" else row["status"],
                         ("done", None) if status == "done" else status, row)

    def read(self, row):
        return Path(row["_path"]).read_bytes()


def _autov1(data):
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "x")
        Path(path).write_bytes(data)
        return autov1(path)


class Transfer(DownloadCase):
    async def test_model_lands_in_the_library(self):
        data = content(1)
        png = Path(helpers.make_png(os.path.join(self.base, "c.png"))).read_bytes()
        image = {"url": self.files.add_picture(png), "type": "image", "nsfwLevel": 1}
        self.client.add(1, [self.version(11, self.file("水彩 #1.safetensors", data, 5), images=[image])])
        self.examples.first = "waiting"
        row = await self.start()
        self.assertEqual((row["name"], row["type"], row["base_model"]), ("模型 A", "LORA", "SDXL 1.0"))
        await until(lambda: row["installed_id"] and row["examples"])
        path = self.rig.path("SDXL 1.0", "style", "水彩 #1.safetensors")
        self.assertEqual(row["_path"], path)
        self.assertEqual(self.read(row), data)

        entry = self.rig.library.get(row["installed_id"])
        self.assertEqual(entry.path, path)
        self.assertEqual((entry.meta["model_id"], entry.meta["version_id"], entry.meta["file_id"]), (1, 11, 5))
        self.assertEqual(entry.meta["trained_words"], ["word"])
        self.assertTrue(entry.meta["download_date"])
        self.assertEqual(os.path.basename(entry.preview), "水彩 #1.preview.png")
        self.assertIn("width=450", self.files.shown[0])
        self.assertEqual(await self.rig.hasher.cached(path), self.served.sha256.lower())
        self.assertIn("loras", self.rig.env.invalidated)

        # The model is there, the row is not finished before its images are.
        self.assertEqual(self.examples.calls, [("info", 1, "download"), ("enqueue", 1, 11, "download")])
        self.assertEqual((row["status"], row["phase"]), ("running", "examples"))
        self.examples.set(11, "running", saved=2)
        self.assertEqual((row["status"], row["examples"]["saved"]), ("running", 2))
        self.examples.set(11, "done")
        self.assertEqual((row["status"], row["phase"], row["error"], row["warning"]), ("done", None, None, None))
        self.assertTrue(row["finished_at"])
        self.assertEqual(self.rig.parts(), [])

    async def test_cut_connection_continues(self):
        data = content(2)
        self.client.add(1, [self.version(11, self.file("a.safetensors", data, 5))])
        self.served.cuts = [400_000, 300_000]
        row = await self.start()
        await self.finished(row)
        self.assertEqual(self.read(row), data)
        first, second, third = self.served.requests
        self.assertEqual(first[:3], [None, None, 200])
        self.assertEqual((second[1], second[2], third[2]), ('"v1"', 206, 206))
        self.assertGreater(int(second[0][6:-1]), 300_000)
        self.assertGreater(int(third[0][6:-1]), int(second[0][6:-1]))
        self.assertEqual(third[3], len(data) - int(third[0][6:-1]))

    async def test_range_without_etag_is_checked_by_hash(self):
        data = content(3)
        self.client.add(1, [self.version(11, self.file("a.safetensors", data, 5))])
        self.served.etag, self.served.cuts = None, [400_000]
        row = await self.start()
        await self.finished(row)
        self.assertEqual(self.read(row), data)
        self.assertEqual(self.served.requests[1][1:3], [None, 206])

    async def test_without_etag_and_hash_it_starts_again(self):
        data = content(3)
        self.client.add(1, [self.version(11, self.file("a.safetensors", data, 5, sha256=False))])
        self.served.etag, self.served.cuts = None, [400_000]
        row = await self.start()
        await self.finished(row)
        self.assertEqual(self.read(row), data)
        self.assertEqual(self.served.requests[1][0], None)

    async def test_changed_file_starts_again(self):
        old, new = content(4), content(5)
        file = self.file("a.safetensors", new, 5)
        self.client.add(1, [self.version(11, file)])
        served = self.served
        served.data, served.etag, served.cuts = old, '"old"', [500_000]
        with mock.patch.object(downloader, "WAITS", (0.2,) * 4):
            row = await self.start()
            await until(lambda: row["attempt"] == 2)
            served.data, served.etag = new, '"new"'
            await self.finished(row)
        self.assertEqual(served.requests[1][1:3], ['"old"', 200])
        self.assertEqual(self.read(row), new)

    async def test_server_without_ranges(self):
        data = content(6)
        self.client.add(1, [self.version(11, self.file("a.safetensors", data, 5))])
        self.served.cuts, self.served.ranges = [500_000], False
        row = await self.start()
        await self.finished(row)
        self.assertEqual(self.read(row), data)

    async def test_server_without_ranges_that_always_cuts_ends(self):
        self.client.add(1, [self.version(11, self.file("a.safetensors", content(6), 5))])
        self.served.cuts, self.served.ranges = [500_000] * 50, False
        row = await self.start()
        await self.finished(row, "attention")
        self.assertEqual(row["error"]["code"], "offline")
        self.assertLessEqual(len(self.served.requests), 10)

    async def test_416_starts_again(self):
        old, new = content(7), content(8, 300_000)
        self.client.add(1, [self.version(11, self.file("a.safetensors", new, 5))])
        served = self.served
        served.data, served.etag, served.cuts = old, None, [500_000]
        with mock.patch.object(downloader, "WAITS", (0.2,) * 4):
            row = await self.start()
            await until(lambda: row["attempt"] == 2)
            served.data = new
            await self.finished(row)
        self.assertEqual([request[2] for request in served.requests], [200, 416, 200])
        self.assertEqual(self.read(row), new)

    async def test_web_page_instead_of_a_file(self):
        self.client.add(1, [self.version(11, self.file("a.safetensors", content(9), 5))])
        self.served.html = True
        row = await self.start()
        await self.finished(row, "attention")
        self.assertEqual(row["error"]["code"], "bad_response")
        self.assertEqual(len(self.served.requests), 1)
        self.assertEqual(self.rig.parts(), [])

    async def test_wrong_content(self):
        good, bad = content(10), content(11)
        self.client.add(1, [self.version(11, self.file("a.safetensors", good, 5))])
        served = self.served
        served.data = bad
        row = await self.start()
        await self.finished(row, "attention")
        self.assertEqual(row["error"]["code"], "hash_mismatch")
        self.assertEqual(len(served.requests), 2)
        self.assertIn(("model", 1, True), self.client.asked)
        self.assertEqual(self.rig.parts(), [])
        self.assertFalse(os.path.exists(row["_path"]))
        self.assertEqual(self.examples.calls, [])

        served.data = good
        await self.downloads.retry(row["id"])
        await self.finished(row)
        self.assertEqual(self.read(row), good)

    async def test_wrong_size(self):
        data = content(12)
        self.client.add(1, [self.version(11, self.file("a.safetensors", data, 5, sha256=False, size=SIZE + 1024))])
        row = await self.start()
        await self.finished(row, "attention")
        self.assertEqual(row["error"]["code"], "hash_mismatch")
        self.client.models[1]["modelVersions"][0]["files"][0]["sizeKB"] = SIZE / 1024
        await self.downloads.retry(row["id"])
        await self.finished(row)

    async def test_five_tries_then_attention_keeps_the_part(self):
        data = content(13)
        self.client.add(1, [self.version(11, self.file("a.safetensors", data, 5))])
        self.served.cuts, self.served.statuses = [500_000], []
        with mock.patch.object(downloader, "WAITS", (0.3, 0.01, 0.01, 0.01)):
            row = await self.start()
            await until(lambda: row["attempt"] == 2)
            self.served.statuses = [500, 503, 500, 502]
            await self.finished(row, "attention")
        self.assertEqual((row["error"]["code"], len(self.served.requests)), ("civitai_down", 5))
        self.assertGreater(os.path.getsize(row["_part"]), 400_000)
        self.assertEqual(row["received"], os.path.getsize(row["_part"]))
        await self.downloads.retry_all()
        await self.finished(row)
        self.assertEqual(self.served.requests[-1][2], 206)
        self.assertEqual(self.read(row), data)

    async def test_refused_signed_address_is_asked_for_again(self):
        data = content(14)
        self.client.add(1, [self.version(11, self.file("a.safetensors", data, 5))])
        self.served.statuses = [403, 400]
        row = await self.start()
        await self.finished(row)
        self.assertEqual(self.read(row), data)

    async def test_missing_file_is_not_tried_again(self):
        self.client.add(1, [self.version(11, self.file("a.safetensors", content(14), 5))])
        self.served.statuses = [404]
        row = await self.start()
        await self.finished(row, "attention")
        self.assertEqual((row["error"]["code"], len(self.served.requests)), ("not_found", 1))

    async def test_full_drive(self):
        data = content(15)
        self.client.add(1, [self.version(11, self.file("a.safetensors", data, 5))])
        with mock.patch.object(downloader, "_free_space", lambda row: 1000):
            row = await self.start()
            await self.finished(row, "attention")
        self.assertEqual(row["error"], {"code": "disk_full", "params": {"needed": len(data), "free": 1000}})
        error = OSError(28, "No space left on device")
        with mock.patch.object(downloader._Part, "append", side_effect=error):
            await self.downloads.retry(row["id"])
            await self.finished(row, "attention")
        self.assertEqual(row["error"]["code"], "disk_full")
        await self.downloads.retry(row["id"])
        await self.finished(row)

    async def test_failing_extras_do_not_fail_the_model(self):
        image = {"url": self.files.add_picture(404), "type": "image", "nsfwLevel": 1}
        self.client.add(1, [self.version(11, self.file("a.safetensors", content(16), 5), images=[image])])
        with self.assertLogs("lora_manager_plus", "WARNING"):
            row = await self.start()
            await self.finished(row)
        self.assertEqual(row["warning"], "cover_failed")
        self.assertEqual(self.rig.library.get(row["installed_id"]).meta["version_id"], 11)

    async def test_speed_and_numbers_move(self):
        self.client.add(1, [self.version(11, self.file("a.safetensors", content(17), 5))])
        self.served.delay = 0.05
        row = await self.start()
        await until(lambda: row["speed"] > 0)
        rev = self.activity.rev
        before = row["received"]
        await until(lambda: row["received"] > before)
        self.assertEqual(self.activity.rev, rev)
        shown = self.activity.snapshot(rev)
        self.assertIsNone(shown["rows"])
        self.assertEqual(shown["active"][0]["received"], row["received"])
        self.assertEqual(shown["active"][0]["total"], SIZE)
        self.assertGreater(shown["totals"]["speed"], 0)
        self.served.delay = 0
        await self.finished(row)
        self.assertEqual(row["speed"], 0)

    async def test_nothing_secret_is_logged_or_stored(self):
        records = []
        handler = logging.Handler()
        handler.emit = lambda record: records.append(logging.Formatter().format(record))
        root = logging.getLogger()
        level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            self.client.add(1, [self.version(11, self.file("a.safetensors", content(18), 5)),
                                self.version(12, self.file("b.safetensors", content(19), 6))])
            self.files.files["5"].cuts = [300_000, 300_000]
            self.files.files["6"].cuts, self.files.files["6"].ranges = [300_000] * 50, False
            good, bad = await self.start(1, 11), await self.start(1, 12)
            await self.finished(good)
            await self.finished(bad, "attention")
        finally:
            root.removeHandler(handler)
            root.setLevel(level)
        await self.rig.db.run(lambda conn: None)
        data = Path(self.rig.env.data_dir)
        stored = b"".join(path.read_bytes() for path in data.glob("lmp.db*"))
        self.assertIn(b"b.safetensors", stored)
        said = "\n".join(records) + json.dumps(self.activity.snapshot())
        for secret in (SECRET, "X-Amz", KEY):
            self.assertNotIn(secret, said)
            self.assertNotIn(secret.encode(), stored)


class Life(DownloadCase):
    async def test_kill_and_continue(self):
        data = content(20, 4_000_000)
        self.client.add(1, [self.version(11, self.file("a.safetensors", data, 5))])
        self.served.delay = 0.03
        model = json.dumps(self.client.models[1])
        # Another process downloads and dies without any clean-up.
        await self.rig.close()
        child = await asyncio.to_thread(subprocess.Popen, [
            sys.executable, __file__, "--child", self.base, self.files.url, self.files.file_host, model])
        try:
            await until(lambda: self.rig.parts() and os.path.getsize(self.rig.parts()[0]) > 600_000, 30)
        finally:
            child.kill()
            child.wait()
        part = self.rig.parts()[0]
        have = os.path.getsize(part)
        self.assertLess(have, len(data))

        self.served.delay = 0
        self.rig = Rig(self.base, self.files.url, self.files.file_host)
        self.rig.client.models[1] = json.loads(model)
        await self.rig.open()
        self.downloads, self.activity = self.rig.downloads, self.rig.activity
        row, = self.activity.rows()
        self.assertEqual((row["status"], row["_part"]), ("running", part))
        await self.downloads.start()
        self.assertEqual((row["status"], row["received"]), ("queued", have))
        await self.finished(row)
        self.assertEqual(self.served.requests[-1][:3], [f"bytes={have}-", '"v1"', 206])
        self.assertEqual(self.read(row), data)
        self.assertEqual(self.rig.parts(), [])

    async def reopen(self):
        models = self.rig.client.models
        await self.rig.close()
        self.rig = Rig(self.base, self.files.url, self.files.file_host)
        self.rig.client.models = models
        await self.rig.open()
        self.downloads, self.activity, self.examples = self.rig.downloads, self.rig.activity, self.rig.examples

    async def test_restart_between_rename_and_registration(self):
        self.client.add(1, [self.version(11, self.file("a.safetensors", content(21), 5))])
        row = await self.start()
        await self.finished(row)
        # What the database holds when the program dies right after the rename.
        self.activity.patch(row["id"], status="running", installed_id=None)
        os.unlink(os.path.splitext(row["_path"])[0] + ".json")
        await self.reopen()
        await self.downloads.start()
        row, = self.activity.rows()
        await self.finished(row)
        self.assertEqual(len(self.served.requests), 1)
        self.assertEqual(self.rig.library.get(row["installed_id"]).meta["version_id"], 11)
        self.assertEqual(os.listdir(os.path.dirname(row["_path"])), ["a.json", "a.safetensors"])

    async def test_a_stop_at_any_moment_keeps_the_part(self):
        self.client.add(1, [self.version(11, self.file("a.safetensors", content(33), 5))])
        self.served.gate = asyncio.Event()  # every run gets one chunk only
        row = await self.start()
        await until(lambda: os.path.exists(row["_part"]) and os.path.getsize(row["_part"]))
        await self.downloads.close()
        for wait in range(20):
            before = os.path.getsize(row["_part"])
            again = Downloads(self.rig.env, self.rig.db, self.client, self.rig.settings, self.rig.library,
                              self.examples, self.activity, self.rig.hasher)
            await again.start()
            await asyncio.sleep(wait / 1000)
            await again.close()
            self.assertGreaterEqual(os.path.getsize(row["_part"]), before)
        self.served.gate = None
        self.rig.downloads = again
        await again.start()
        await until(lambda: row["status"] == "done")
        self.assertEqual(self.read(row), content(33))

    async def test_a_cancel_at_any_moment_leaves_nothing_half_done(self):
        self.client.add(1, [self.version(11, self.file("a.safetensors", content(34), 5))])
        outcomes = set()
        for wait in range(0, 120, 12):
            row = await self.start()
            await asyncio.sleep(wait / 1000)
            await self.downloads.cancel(row["id"])
            self.assertEqual(self.activity.rows(), [])
            folder = os.path.dirname(row["_path"])
            names = sorted(os.listdir(folder)) if os.path.exists(folder) else []
            self.assertIn(names, ([], ["a.json", "a.safetensors"]))
            outcomes.add(len(names))
            for name in names:
                os.unlink(os.path.join(folder, name))
        self.assertEqual(outcomes, {0, 2})

    async def test_restart_while_images_are_missing(self):
        self.client.add(1, [self.version(11, self.file("a.safetensors", content(22), 5))])
        self.examples.first = "running"
        row = await self.start()
        await until(lambda: row["phase"] == "examples" and row["examples"])
        await self.reopen()
        self.examples.first = "running"
        await self.downloads.start()
        row, = self.activity.rows()
        await until(lambda: self.examples.calls)
        self.assertEqual(self.examples.calls[-1], ("enqueue", 1, 11, "download"))
        self.examples.set(11, "done")
        await self.finished(row)

    async def test_missing_images_need_attention(self):
        self.client.add(1, [self.version(11, self.file("a.safetensors", content(23), 5))])
        self.examples.first = "running"
        row = await self.start()
        await until(lambda: row["examples"])
        self.examples.set(11, "partial", saved=3, failed=1)
        self.assertEqual(row["status"], "attention")
        self.assertEqual(row["error"], {
            "code": "examples_missing", "params": {"missing": 1, "expected": 4, "reason": None}})
        await until(lambda: not self.downloads._tasks)
        await self.downloads.retry(row["id"])
        await until(lambda: self.examples.calls.count(("enqueue", 1, 11, "download")) == 2)
        self.assertEqual(row["status"], "running")
        full = {"code": "disk_full", "params": {"needed": 10, "free": 1}}
        self.examples.set(11, "paused", error=full)
        self.assertEqual((row["status"], row["error"]), ("attention", full))
        self.examples.set(11, "running")  # space again: it goes on by itself
        self.assertEqual((row["status"], row["error"]), ("running", None))
        self.examples.set(11, "none")
        self.assertEqual(row["status"], "done")

    async def test_cancel_removes_the_part(self):
        self.client.add(1, [self.version(11, self.file("a.safetensors", content(24), 5)),
                            self.version(12, self.file("b.safetensors", content(25), 6))])
        self.rig.settings.update({"max_concurrent": 1})
        self.files.files["5"].delay = 0.05
        row, next_row = await self.start(1, 11), await self.start(1, 12)
        await until(lambda: self.rig.parts() and os.path.getsize(self.rig.parts()[0]) > 200_000)
        self.assertEqual(next_row["status"], "queued")
        await self.downloads.cancel(row["id"])
        self.assertIsNone(self.activity.get(row["id"]))
        self.assertFalse(os.path.exists(row["_part"]))
        await self.finished(next_row)
        self.assertEqual(self.examples.calls, [("info", 1, "download"), ("enqueue", 1, 12, "download")])
        stored = await self.rig.db.run(lambda conn: conn.execute("SELECT id FROM activity").fetchall())
        self.assertEqual(stored, [(next_row["id"],)])
        with self.assertRaises(LmpError):
            await self.downloads.cancel(row["id"])

    async def test_cancelled_downloads_leave_no_empty_folders(self):
        root = self.rig.env.roots("loras")[0]
        os.makedirs(os.path.join(root, "mine"))
        self.client.add(1, [self.version(i, self.file(f"{i}.safetensors", content(i), i)) for i in range(11, 14)])
        for i in range(11, 14):
            self.files.files[str(i)].delay = 0.05
        rows = [await self.start(1, 11, folder="new/deep"), await self.start(1, 12, folder="new/deep")]
        await until(lambda: len(self.rig.parts()) == 2)
        await self.rig.library.scan("loras")
        await self.downloads.cancel(rows[0]["id"])
        self.assertTrue(os.path.isdir(os.path.join(root, "new", "deep")))  # the other one still needs it
        await self.downloads.cancel(rows[1]["id"])
        row = await self.start(1, 13, folder="mine/inner")
        await until(self.rig.parts)
        await self.downloads.cancel(row["id"])
        self.assertEqual(os.listdir(root), ["mine"])  # a folder that was there before stays, also when it is empty
        self.assertEqual(os.listdir(os.path.join(root, "mine")), [])
        self.assertEqual([node["path"] for node in self.rig.library.folders("loras")["tree"]], ["mine"])

    async def test_a_cancel_beside_a_new_model_leaves_the_folder(self):
        self.client.add(1, [self.version(i, self.file(f"{i}.safetensors", content(i), i)) for i in (11, 12)])
        self.files.files["12"].delay = 0.05
        first, second = await self.start(1, 11, folder="new"), await self.start(1, 12, folder="new")
        await self.finished(first)
        os.unlink(first["_path"])
        os.unlink(first["_path"][:-len(".safetensors")] + ".json")
        await self.downloads.cancel(second["id"])
        self.assertTrue(os.path.isdir(os.path.dirname(first["_path"])))  # a model was there: it is not ours any more

    async def test_cancel_while_images_arrive_keeps_the_model(self):
        self.client.add(1, [self.version(11, self.file("a.safetensors", content(26), 5))])
        self.examples.first = "running"
        row = await self.start()
        await until(lambda: row["examples"])
        await self.downloads.cancel(row["id"])
        self.assertEqual(self.examples.calls[-1], ("cancel", 11))
        self.assertTrue(os.path.exists(row["_path"]))
        self.assertEqual(self.activity.rows(), [])

    async def test_cancel_all_starts_nothing_new(self):
        versions = [self.version(i, self.file(f"{i}.safetensors", content(i), i)) for i in range(11, 16)]
        self.client.add(1, versions)
        self.rig.settings.update({"max_concurrent": 1})
        for i in range(11, 16):
            self.files.files[str(i)].delay = 0.05
            await self.start(1, i)
        await until(lambda: self.files.active == 1)
        with mock.patch.object(self.downloads, "_launch") as launch:
            await self.downloads.cancel_all()
        launch.assert_not_called()
        self.assertEqual((self.activity.rows(), self.rig.parts()), ([], []))

    async def test_cancel_all_looks_again_once_after_everything_is_stopped(self):
        self.client.add(1, [self.version(i, self.file(f"{i}.safetensors", content(i), i)) for i in range(11, 14)])
        self.rig.settings.update({"max_concurrent": 3})
        for i in range(11, 14):
            self.files.files[str(i)].delay = 0.05
            await self.start(1, i, folder=f"new {i}")
        await until(lambda: len(self.rig.parts()) == 3)
        scan, left = self.rig.library.scan, []

        async def look(category):
            left.append((category, len(self.activity.rows())))
            return await scan(category)

        with mock.patch.object(self.rig.library, "scan", look):
            await self.downloads.cancel_all()
        self.assertEqual((left, self.rig.library.folders("loras")["tree"]), ([("loras", 0)], []))

    async def test_cancel_all_goes_on_when_a_part_is_in_use(self):
        self.client.add(1, [self.version(i, self.file(f"{i}.safetensors", content(i), i)) for i in range(11, 14)])
        for i in range(11, 14):
            self.files.files[str(i)].delay = 0.05
            await self.start(1, i)
        await until(self.rig.parts)
        with mock.patch.object(downloader, "_remove", side_effect=PermissionError("in use")), \
                self.assertLogs("lora_manager_plus", "WARNING"):
            await self.downloads.cancel_all()
        self.assertEqual(self.activity.rows(), [])

    async def test_concurrency_changes_live(self):
        self.client.add(1, [self.version(i, self.file(f"{i}.safetensors", content(i), i)) for i in range(11, 16)])
        self.rig.settings.update({"max_concurrent": 1})
        for file in self.files.files.values():
            file.gate = asyncio.Event()
        rows = [await self.start(1, i) for i in range(11, 16)]
        await until(lambda: self.files.active == 1)
        await asyncio.sleep(0.2)
        self.assertEqual(self.files.active, 1)
        self.rig.settings.update({"max_concurrent": 3})
        await until(lambda: self.files.active == 3)
        self.rig.settings.update({"max_concurrent": 1})
        for i in (11, 12):
            self.files.files[str(i)].gate.set()
        await until(lambda: rows[0]["status"] == rows[1]["status"] == "done")
        await asyncio.sleep(0.4)
        self.assertEqual((self.files.active, rows[3]["status"]), (1, "queued"))
        for file in self.files.files.values():
            file.gate.set()
        for row in rows:
            await self.finished(row)
        self.assertEqual(self.files.peak, 3)

    async def test_place_is_free_while_images_load(self):
        self.client.add(1, [self.version(i, self.file(f"{i}.safetensors", content(i), i)) for i in (11, 12)])
        self.rig.settings.update({"max_concurrent": 1})
        self.examples.first = "running"
        rows = [await self.start(1, i) for i in (11, 12)]
        await until(lambda: all(row["installed_id"] for row in rows))
        self.assertEqual([row["status"] for row in rows], ["running", "running"])

    async def test_same_file_name_twice(self):
        self.client.add(1, [self.version(11, self.file("model.safetensors", content(27), 5)),
                            self.version(12, self.file("model.safetensors", content(28), 6))])
        first, second = await self.start(1, 11), await self.start(1, 12)
        self.assertEqual((first["file_name"], second["file_name"]), ("model.safetensors", "model_v12.safetensors"))
        for row in (first, second):
            await self.finished(row)
            self.assertEqual(read_meta(row["_path"])["version_id"], row["version_id"])
        self.assertNotEqual(self.read(first), self.read(second))

    async def test_foreign_file_is_never_touched(self):
        self.client.add(1, [self.version(11, self.file("model.safetensors", content(29), 5))])
        foreign = Path(self.rig.path("SDXL 1.0", "style", "Model.ckpt"))
        foreign.parent.mkdir(parents=True)
        if os.name != "nt":
            foreign = foreign.with_name("model.ckpt")
        foreign.write_bytes(b"mine")
        row = await self.start()
        self.assertEqual(row["file_name"], "model_v11.safetensors")
        # Somebody takes this name too before the download is finished.
        self.assertFalse(os.path.exists(row["_path"]))
        Path(row["_path"]).write_bytes(b"also mine")
        taken = row["_path"]
        await self.finished(row)
        self.assertEqual(row["file_name"], "model_v11_v11.safetensors")
        self.assertEqual((foreign.read_bytes(), Path(taken).read_bytes()), (b"mine", b"also mine"))
        self.assertEqual(self.read(row), content(29))

    async def test_left_over_sidecars(self):
        self.client.add(1, [self.version(11, self.file("a.safetensors", content(30), 5)),
                            self.version(12, self.file("b.safetensors", content(31), 6))])
        folder = Path(self.rig.path("x"))
        folder.mkdir()
        (folder / "a.json").write_text(json.dumps({"version_id": 99, "note": 1}))
        (folder / "b.json").write_text(json.dumps({"version_id": 12, "lmp": {"notes": "keep"}, "other": 1}))
        first, second = await self.start(1, 11, folder="x"), await self.start(1, 12, folder="x")
        self.assertEqual((first["file_name"], second["file_name"]), ("a_v11.safetensors", "b.safetensors"))
        await self.finished(first)
        await self.finished(second)
        self.assertEqual(json.loads((folder / "a.json").read_text()), {"version_id": 99, "note": 1})
        kept = json.loads((folder / "b.json").read_text(encoding="utf-8"))
        self.assertEqual((kept["lmp"], kept["other"], kept["model_id"]), ({"notes": "keep"}, 1, 1))


class RenamedFolder(DownloadCase):
    """The folder of a download gets another name before the model is in it."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        rig = self.rig
        self.ops = FileOps(rig.env, rig.library, rig.hasher, Favorites(rig.env.data_dir), rig.tasks, rig.settings,
                           rig.thumbs)
        helpers.make_model(rig.path("S", "deep", "old.safetensors"))
        await rig.library.scan("loras")
        self.data = content(40)
        self.client.add(1, [self.version(11, self.file("new.safetensors", self.data, 5))])

    async def rename(self, new="T", old="S"):
        await self.ops.rename_folder("loras", old, new)

    async def in_place(self, row, folder):
        """The model is there with all that belongs to it, and nowhere is anything left over."""
        await self.finished(row)
        self.assertEqual((row["warning"], row["folder"], self.read(row)), (None, folder, self.data))
        entry = self.rig.library.find(row["installed_id"])
        self.assertEqual(entry.path, self.rig.path(*folder.split("/"), "new.safetensors"))
        self.assertEqual(entry.meta["version_id"], 11)
        self.assertEqual((os.listdir(self.rig.path()), self.rig.parts()), ([folder.split("/")[0]], []))
        return entry

    async def test_while_its_bytes_arrive(self):
        self.served.gate = asyncio.Event()
        row = await self.start(folder="S/deep")
        await until(lambda: self.rig.parts() and row["phase"] == "download")
        await self.rename()
        await self.rename("U", old="T")
        self.assertEqual([os.path.dirname(part) for part in self.rig.parts()], [self.rig.path("U", "deep")])
        self.served.gate.set()
        await self.in_place(row, "U/deep")
        self.assertEqual([request[0] for request in self.served.requests], [None])  # it never began again

    async def test_while_it_waits(self):
        self.rig.settings.update({"max_concurrent": 1})
        first = self.file("first.safetensors", content(41), 6)
        self.client.add(2, [self.version(21, first)])
        self.served.gate = asyncio.Event()
        running, row = await self.start(2, 21, folder="S"), await self.start(folder="S/later")
        await self.rename()
        self.assertEqual((row["status"], row["folder"]), ("queued", "T/later"))
        self.served.gate.set()
        await self.finished(running)
        await self.in_place(row, "T/later")
        stored = await self.rig.db.run(lambda conn: conn.execute("SELECT data FROM activity").fetchall())
        self.assertEqual({json.loads(data)["folder"] for data, in stored}, {"T", "T/later"})

    async def test_after_it_was_stopped(self):
        self.served.cuts = [700_000, 0, 0, 0, 0]
        row = await self.start(folder="S")
        await self.finished(row, "attention")
        await self.rename()
        self.assertEqual((os.path.getsize(row["_part"]), len(self.rig.parts())), (700_000, 1))
        self.served.cuts.clear()
        self.served.requests.clear()

        # Once more while it reads what it has already.
        real, steps, loop, others = downloader._Part.hash_next, [], asyncio.get_running_loop(), []

        def hash_next(part):
            steps.append(part.size)
            if len(steps) == 3:
                loop.call_soon_threadsafe(lambda: others.append(asyncio.ensure_future(self.rename("U", old="T"))))
                time.sleep(0.05)
            return real(part)

        with mock.patch.object(downloader._Part, "hash_next", hash_next):
            await self.downloads.retry(row["id"])
            await self.in_place(row, "U")
        self.assertIsNone(others[0].exception())
        self.assertEqual(steps, sorted(set(steps)))
        self.assertEqual([request[0] for request in self.served.requests], ["bytes=700000-"])

    async def test_while_its_cover_arrives(self):
        png = Path(helpers.make_png(os.path.join(self.base, "c.png"))).read_bytes()
        image = {"url": self.files.add_picture(png), "type": "image", "nsfwLevel": 1}
        self.client.models[1]["modelVersions"][0]["images"] = [image]
        real, asked, go_on = self.client.fetch_media, asyncio.Event(), asyncio.Event()

        async def fetch_media(*args):
            asked.set()
            await go_on.wait()
            return await real(*args)

        with mock.patch.object(self.client, "fetch_media", fetch_media):
            row = await self.start(folder="S")
            await asked.wait()
            renamed = asyncio.create_task(self.rename())
            await asyncio.sleep(0.05)
            go_on.set()
            await renamed
            entry = await self.in_place(row, "T")
        self.assertEqual(entry.preview, self.rig.path("T", "new.preview.png"))

    async def test_while_it_is_cancelled(self):
        self.served.gate = asyncio.Event()
        row = await self.start(folder="S")
        await until(lambda: self.rig.parts() and row["phase"] == "download")
        real, others = self.rig.library.scan, []

        async def scan(*args):
            others.append(asyncio.create_task(self.downloads.cancel(row["id"])))
            await asyncio.sleep(0.05)
            return await real(*args)

        with mock.patch.object(self.rig.library, "scan", scan):
            await self.rename()
        await others[0]
        self.assertEqual((self.activity.rows(), self.rig.parts()), ([], []))

    async def test_a_folder_that_cannot_be_renamed(self):
        self.served.gate = asyncio.Event()
        row = await self.start(folder="S")
        await until(lambda: self.rig.parts() and row["phase"] == "download")
        os.makedirs(self.rig.path("taken"))
        with self.assertRaises(LmpError):
            await self.rename("taken")
        os.rmdir(self.rig.path("taken"))
        self.served.gate.set()
        await self.in_place(row, "S")


def child(base, url, file_host, model):
    """The process that test_kill_and_continue kills."""
    async def main():
        rig = Rig(base, url, file_host)
        rig.client.models[1] = json.loads(model)
        await rig.open()
        await rig.downloads.start()
        await rig.downloads.add([{"model_id": 1, "version_id": 11}])
        await asyncio.sleep(60)

    with mock.patch.object(downloader, "BLOCK", 64 * 1024), mock.patch.object(downloader, "RESERVE", 0):
        asyncio.run(main())


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        child(*sys.argv[2:])
    else:
        unittest.main()
