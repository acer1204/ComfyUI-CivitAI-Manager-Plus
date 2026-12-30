"""Thumbs, TaskManager and Favorites."""

import asyncio
import json
import logging
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from helpers import make_png, make_video

from lmp import thumbs as thumbs_module
from lmp.favorites import Favorites
from lmp.tasks import TaskManager
from lmp.thumbs import Thumbs
from lmp.util import LmpError, write_json_atomic

try:
    import av
    from PIL import Image, ImageFile, ImageOps
except ImportError:
    av = None


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


@unittest.skipUnless(av, "needs Pillow and PyAV")
class ThumbsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.cache = os.path.join(self.dir, "thumbs")
        self.thumbs = Thumbs(self.cache)
        self.addCleanup(self.thumbs.close)

    def path(self, name):
        return os.path.join(self.dir, name)

    async def test_small_images_are_sent_as_they_are(self):
        src = make_png(self.path("小 圖.png"), 900, 900)
        self.assertEqual(await self.thumbs.cover(src), src)
        self.assertFalse(os.path.exists(self.cache))

    async def test_big_image_becomes_one_webp(self):
        src = make_png(self.path("大 #1.png"), 600, 300, noise=True)
        real, calls = thumbs_module._make, []
        with mock.patch.object(thumbs_module, "_make", lambda *a: (calls.append(a), time.sleep(0.05), real(*a))[2]):
            results = await asyncio.gather(*(self.thumbs.cover(src) for _ in range(12)))
            results.append(await self.thumbs.cover(src))
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(set(results)), 1)
        self.assertEqual(os.path.dirname(results[0]), self.cache)
        with Image.open(results[0]) as image:
            self.assertEqual((image.format, image.size), ("WEBP", (450, 225)))
        # A new file under the same name gets a new thumb.
        make_png(src, 600, 600, noise=True)
        self.assertNotEqual(await self.thumbs.cover(src), results[0])

    async def test_one_caller_that_leaves_does_not_stop_the_job(self):
        src = make_png(self.path("a.png"), 600, 300, noise=True)
        real = thumbs_module._make
        with mock.patch.object(thumbs_module, "_make", lambda *a: (time.sleep(0.1), real(*a))[1]):
            first = asyncio.create_task(self.thumbs.cover(src))
            second = asyncio.create_task(self.thumbs.cover(src))
            await asyncio.sleep(0.05)
            first.cancel()
            self.assertTrue((await second).endswith(".webp"))

    async def test_video_shows_its_first_frame(self):
        src = make_video(self.path("片.mp4"), 640, 480)
        thumb = await self.thumbs.cover(src)
        with Image.open(thumb) as image:
            self.assertEqual(image.size, (450, 338))
            red, green, blue = image.convert("RGB").getpixel((200, 200))
        self.assertTrue(red > 200 and green < 60 and blue < 60, (red, green, blue))

    async def test_orientation_transparency_and_small_pictures(self):
        exif = Image.Exif()
        exif[0x0112] = 6
        Image.new("RGB", (1000, 600), "red").save(self.path("turned.jpg"), exif=exif)
        Image.new("RGBA", (100, 50), (0, 0, 255, 0)).save(self.path("clear.png"))
        for name, size in (("turned.jpg", (450, 750)), ("clear.png", (100, 50))):
            self.assertTrue(await self.thumbs.make(self.path(name), self.path(name + ".webp")))
            with Image.open(self.path(name + ".webp")) as image:
                self.assertEqual(image.size, size)
        with Image.open(self.path("clear.png.webp")) as image:
            self.assertEqual(image.convert("RGBA").getpixel((5, 5))[3], 0)

    async def test_a_big_picture_is_made_smaller_first(self):
        """Every step after the decoder makes a copy, and four pictures can be decoded at the same time."""
        exif = Image.Exif()
        exif[0x0112] = 6
        big = Image.new("RGBA", (4000, 2000), (255, 0, 0, 0))
        big.paste((0, 0, 255, 255), (0, 0, 2000, 2000))
        big.save(self.path("big.png"), exif=exif)
        seen, real = [], ImageOps.exif_transpose
        with mock.patch.object(ImageOps, "exif_transpose", lambda image: (seen.append(image.size), real(image))[1]):
            self.assertTrue(await self.thumbs.make(self.path("big.png"), self.path("big.webp")))
        self.assertEqual(seen, [(2000, 1000)])
        with Image.open(self.path("big.webp")) as image:  # turned to the right: blue is above now
            self.assertEqual(image.size, (450, 900))
            image = image.convert("RGBA")
            self.assertEqual((image.getpixel((225, 100))[2:], image.getpixel((225, 800))[3]), ((255, 255), 0))

    async def test_too_many_pixels(self):
        """Small on the disk, gigabytes in memory. Other nodes switch off the limit of Pillow."""
        Image.new("L", (10_001, 10_000)).save(self.path("bomb.png"))
        with mock.patch.object(Image, "MAX_IMAGE_PIXELS", None), \
                mock.patch.object(ImageFile.ImageFile, "load", side_effect=ValueError("must not decode")) as load:
            self.assertFalse(await self.thumbs.make(self.path("bomb.png"), self.path("bomb.webp")))
        load.assert_not_called()

    async def test_what_cannot_be_shown(self):
        bad_image, bad_video = self.path("bad.png"), self.path("bad.mp4")
        Path(bad_image).write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 300_000)
        Path(bad_video).write_bytes(b"\0\0\0\x20ftypisom" + b"x" * 1000)
        self.assertEqual(await self.thumbs.cover(bad_image), bad_image)
        self.assertIsNone(await self.thumbs.cover(bad_video))
        self.assertIsNone(await self.thumbs.cover(self.path("missing.png")))
        Path(self.path("x.svg")).write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
        self.assertFalse(await self.thumbs.make(self.path("x.svg"), self.path("x.webp")))
        self.assertFalse(os.path.exists(self.path("x.webp")))

    async def test_without_pillow_and_pyav(self):
        image = make_png(self.path("a.png"), 600, 300, noise=True)
        video = make_video(self.path("a.mp4"))
        with mock.patch.dict(sys.modules, {"PIL": None, "av": None}):
            self.assertEqual(await self.thumbs.cover(image), image)
            self.assertIsNone(await self.thumbs.cover(video))

    async def test_sweep(self):
        used = make_png(self.path("used.png"), 600, 300, noise=True)
        old = make_png(self.path("old.png"), 600, 301, noise=True)
        fresh = make_png(self.path("fresh.png"), 600, 302, noise=True)
        kept, gone, young = [await self.thumbs.cover(p) for p in (used, old, fresh)]
        for path in (kept, gone):
            os.utime(path, (1, 1))
        await self.thumbs.sweep({used, self.path("missing.png")})
        self.assertEqual([os.path.exists(p) for p in (kept, gone, young)], [True, False, True])


class TasksTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)  # unittest turns it on; it costs more than these tests

    async def test_progress_errors_and_result(self):
        tasks = TaskManager()

        async def work(task):
            task.total = 60
            for i in range(60):
                task.current = f"file {i}"
                task.fail(f"file {i}", "file_in_use", {"n": i})
                task.done += 1
            task.result["groups"] = 3

        task = tasks.start("duplicates", work)
        self.assertEqual(tasks.get(task.id).as_dict()["status"], "running")
        await task.wait()
        data = json.loads(json.dumps(task.as_dict()))
        self.assertEqual(set(data), {"id", "kind", "status", "total", "done", "ok", "failed", "current", "errors",
                                     "result", "started_at", "finished_at"})
        self.assertEqual((data["status"], data["done"], data["failed"], len(data["errors"])), ("done", 60, 60, 50))
        self.assertEqual(data["errors"][0], {"name": "file 0", "code": "file_in_use", "params": {"n": 0}})
        self.assertEqual((data["result"], data["current"]), ({"groups": 3}, ""))
        self.assertGreaterEqual(data["finished_at"], data["started_at"])

    async def test_exclusive_cancel_failure_and_limit(self):
        tasks = TaskManager()

        async def until_cancelled(task):
            while not task.cancelled:
                await asyncio.sleep(0.001)

        running = tasks.start("scan", until_cancelled)
        with self.assertRaises(LmpError) as caught:
            tasks.start("scan", until_cancelled)
        self.assertEqual((caught.exception.code, caught.exception.status), ("task_running", 409))
        other = tasks.start("scan", until_cancelled, exclusive=False)
        tasks.cancel(running.id)
        await running.wait()
        self.assertEqual((running.status, other.status), ("cancelled", "running"))

        async def known(task):
            raise LmpError("disk_full", params={"free": 1})

        async def unknown(task):
            raise RuntimeError("secret path")

        failed, crashed = tasks.start("a", known), tasks.start("b", unknown)
        await failed.wait()
        await crashed.wait()
        self.assertEqual((failed.status, failed.errors), ("error", [{"name": "", "code": "disk_full", "params": {"free": 1}}]))
        self.assertEqual((crashed.status, crashed.errors[0]["code"]), ("error", "internal"))

        async def nothing(task):
            pass

        for _ in range(30):
            last = tasks.start("c", nothing)
            await last.wait()
        self.assertEqual(len(tasks.list()), 20)
        self.assertIs(tasks.list()[0], last)
        self.assertIn(other, tasks.list())
        for lookup in (tasks.get, tasks.cancel):
            with self.assertRaises(LmpError) as caught:
                lookup("nope")
            self.assertEqual(caught.exception.status, 404)
        await tasks.close()
        self.assertEqual(other.status, "cancelled")


def entry(rel, model_id=None, category="loras"):
    return SimpleNamespace(category=category, rel=rel, stem=Path(rel).stem, meta={
        "model_id": model_id, "model_name": "Name" if model_id else None, "content_type": "LORA", "creator": "me",
        "base_model": "Pony", "nsfw_level": 1})


class FavoritesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.favorites = Favorites(self.dir)

    def test_file_and_model_keys(self):
        fav, plain, known = self.favorites, entry("a/圖 1.safetensors"), entry("b.safetensors", 7)
        fav.set(plain, True)
        fav.set(plain, True)
        fav.set(known, True)
        self.assertTrue(fav.is_favorite(plain) and fav.is_favorite(known) and fav.is_favorite(7))
        self.assertTrue(fav.is_favorite(entry("other version.safetensors", 7)))
        self.assertFalse(fav.is_favorite(8) or fav.is_favorite(entry("圖 1.safetensors")))
        self.assertEqual([item["key"] for item in Favorites(self.dir).list()], ["m:7", "f:loras/a/圖 1.safetensors"])
        self.assertEqual(set(fav.list()[0]), {"key", "model_id", "name", "type", "creator", "base_model", "thumb_url",
                                              "nsfw_level", "added_at"})
        fav.set(known, False)
        self.assertFalse(fav.is_favorite(7))

    def test_many_at_once_are_one_write(self):
        many = [entry(f"{i}.safetensors") for i in range(5)]
        with mock.patch("lmp.favorites.write_json_atomic", wraps=write_json_atomic) as write:
            self.favorites.set_many(many, True)
            self.favorites.set_many(many, True)
        self.assertEqual(write.call_count, 1)
        self.favorites.set_many(many[1:], False)
        self.assertEqual([item["name"] for item in Favorites(self.dir).list()], ["0"])

    def test_a_model_of_the_browser(self):
        info = {"model_id": 9, "name": "N", "type": "LORA", "creator": "c", "base_model": "Pony", "thumb_url": "https://x",
                "nsfw_level": 2, "junk": 1}
        self.favorites.set(info, True)
        self.assertNotIn("junk", self.favorites.list()[0])
        self.assertEqual(self.favorites.list()[0]["thumb_url"], "https://x")
        self.favorites.set(self.favorites.list()[0], False)
        self.assertEqual(self.favorites.list(), [])

    def test_follows_rename_move_and_link(self):
        fav, old = self.favorites, entry("a.safetensors")
        fav.set(entry("first.safetensors"), True)
        fav.set(old, True)
        new = entry("sub/b.safetensors")
        fav.moved(old, new)
        self.assertTrue(fav.is_favorite(new))
        self.assertFalse(fav.is_favorite(old))
        self.assertEqual(fav.list()[0]["name"], "b")
        fav.linked(new)
        self.assertTrue(fav.is_favorite(new))
        linked = entry("sub/b.safetensors", 5)
        self.assertTrue(fav.is_favorite(linked))
        fav.linked(linked)
        self.assertEqual([(i["key"], i["model_id"], i["name"]) for i in Favorites(self.dir).list()],
                         [("m:5", 5, "Name"), ("f:loras/first.safetensors", None, "first")])
        fav.moved(linked, entry("c.safetensors", 5))
        self.assertTrue(fav.is_favorite(5))

    def test_link_to_a_model_that_is_a_favourite_already(self):
        self.favorites.set(entry("a.safetensors"), True)
        self.favorites.set({"model_id": 5, "name": "Mine"}, True)
        self.favorites.linked(entry("a.safetensors", 5))
        self.assertEqual([i["name"] for i in self.favorites.list()], ["Mine"])

    def test_deleted_file(self):
        gone, known = entry("a.safetensors"), entry("b.safetensors", 5)
        for item in (gone, known):
            self.favorites.set(item, True)
            self.favorites.forget_file(item)
        self.assertEqual([i["key"] for i in Favorites(self.dir).list()], ["m:5"])

    def test_damaged_store(self):
        path = Path(self.dir, "favorites.json")
        for text, corrupt in (("{oops", 1), ('{"a": 1}', 1), ('[1, {"key": 5}, {"key": "m:1", "model_id": 1}]', 1)):
            path.write_text(text)
            loaded = Favorites(self.dir).list()
            self.assertEqual(len([n for n in os.listdir(self.dir) if "corrupt" in n]), corrupt)
        self.assertEqual([i["key"] for i in loaded], ["m:1"])


if __name__ == "__main__":
    unittest.main()
