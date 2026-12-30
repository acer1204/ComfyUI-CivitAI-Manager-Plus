"""Example images: the cases of the plan, against the mock CivitAI."""

import asyncio
import json
import os
import re
import tempfile
import time
import unittest
from unittest import mock

from helpers import FakeEnv
from mock_civitai import MockCivitai, picture

from lmp import examples as module
from lmp.civitai import CivitaiClient
from lmp.config import Settings
from lmp.db import Database
from lmp.examples import Examples, GB
from lmp.older import Saved
from lmp.thumbs import Thumbs
from lmp.util import LmpError, sniff_media

MODEL, VERSION = 100, 1001


class FakeThumbs:
    """Like Thumbs.make, without Pillow's work. Videos fail when `videos` is False."""

    def __init__(self):
        self.videos = True

    async def make(self, src, dst):
        with open(src, "rb") as f:
            kind = sniff_media(f.read(32))
        if kind == "mp4" and not self.videos:
            return False
        with open(dst, "wb") as f:
            f.write(b"RIFF0000WEBPthumb")
        return True


class Case(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)  # unittest switches it on; it makes every await 50 times slower
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.env = FakeEnv(os.path.join(self._tmp.name, "資料 #1"))
        self.free = 100 * GB
        for patch in (mock.patch.dict(os.environ, {}, clear=False),
                      mock.patch.object(module, "free_space", lambda folder: self.free),
                      mock.patch.object(module, "RETRY_WAIT", 0.01), mock.patch.object(module, "DISK_WAIT", 0.05),
                      mock.patch.object(module, "NOTIFY_WAIT", 0.02)):
            patch.start()
            self.addCleanup(patch.stop)
        self.settings = Settings(self.env.data_dir)
        self.mock = await MockCivitai().start()
        self.addAsyncCleanup(self.mock.stop)
        self.changes = []
        await self.boot()
        self.addAsyncCleanup(self.shut)

    async def boot(self):
        self.client = CivitaiClient(self.settings, self.mock.url, self.mock.media_hosts)
        self.client.backoff = 0.01
        self.db = Database(os.path.join(self.env.data_dir, "lmp.db"))
        await self.db.open()
        self.thumbs = FakeThumbs()
        self.examples = Examples(self.env, self.db, self.client, self.settings, self.thumbs, self.changes.append)
        await self.examples.start()

    async def shut(self):
        await self.examples.close()
        await self.client.close()
        await self.db.close()

    def add_version(self, count=0, creator="artist", version_id=VERSION, **fields):
        if MODEL not in self.mock._models:
            self.mock.add_model(MODEL, "水彩 LoRA", creator=creator)
        self.mock.add_version(MODEL, version_id, f"v{version_id}")
        return self.mock.add_images(version_id, count, **fields) if count else []

    async def wait_for(self, version_id=VERSION, states=("done", "none", "partial")):
        await self.until(lambda: (self.examples.state(version_id) or {}).get("state") in states)
        return self.examples.state(version_id)

    async def until(self, condition):
        async def poll():
            while not condition():
                await asyncio.sleep(0.005)

        await asyncio.wait_for(poll(), 20)

    async def fetch(self, version_id=VERSION, **options):
        await self.examples.enqueue(MODEL, version_id, **options)
        return await self.wait_for(version_id)

    def check(self, state, name, expected=0, saved=0, removed=0, failed=0, code=None):
        self.assertEqual(
            {**state, "error": (state["error"] or {}).get("code")},
            {"state": name, "expected": expected, "saved": saved, "removed": removed, "failed": failed, "error": code})

    def files(self, *parts):
        folder = os.path.join(self.examples.dir(), str(MODEL), *map(str, parts or (VERSION,)))
        return sorted(name for name in os.listdir(folder) if os.path.isfile(os.path.join(folder, name)))

    def want_all(self, on=True):
        self.settings.update({"all_examples": on})

    async def images(self, version_id=VERSION):
        return await self.examples.load_images(MODEL, version_id)


class List(Case):
    async def test_list_of_7(self):
        added = self.add_version(7)
        self.check(await self.fetch(), "done", expected=7, saved=7)
        self.assertEqual(self.files(), [f"{image.id}.png" for image in added])  # PNG behind a .jpeg address
        self.assertEqual(self.files(VERSION, "thumbs"), [f"{image.id}.webp" for image in added])
        images = await self.images()
        self.assertEqual([image["image_id"] for image in images], [image.id for image in added])
        self.assertEqual([image["meta"]["seed"] for image in images], [image.id for image in added])
        first = images[0]
        self.assertEqual(first["url"], f"info/{MODEL}/media/{VERSION}/{added[0].id}.png")
        self.assertEqual(first["thumb_url"], f"info/{MODEL}/media/{VERSION}/thumbs/{added[0].id}.webp")
        self.assertTrue(first["saved"] and first["online"])
        self.assertEqual(self.mock.count(r"^/api/v1/images"), 0)
        self.assertEqual(self.mock.count(r"^/api/"), 2)
        with open(self.examples.media_path(MODEL, VERSION, f"{added[0].id}.png"), "rb") as f:
            self.assertEqual(f.read(), picture(added[0].id))

    async def test_list_of_15_gets_prompts_but_no_extras(self):
        added = self.add_version(15)
        self.mock.add_images(VERSION, 5, listed=False)
        self.check(await self.fetch(), "done", expected=15, saved=15)
        images = await self.images()
        self.assertEqual([image["image_id"] for image in images], [image.id for image in added])
        self.assertTrue(all(image["meta"]["prompt"] for image in images))
        self.assertEqual(self.mock.count(r"^/api/v1/images"), 1)

    async def test_a_full_list_is_what_the_page_shows(self):
        added = self.add_version(20)
        self.mock.add_images(VERSION, 54, listed=False)
        self.assertEqual(len(await self.examples.online_images(MODEL, VERSION)), 20)
        self.check(await self.fetch(), "done", expected=20, saved=20)
        images = await self.images()
        self.assertEqual([image["image_id"] for image in images], [image.id for image in added])
        self.assertTrue(all(image["meta"]["prompt"] for image in images))
        self.assertEqual(len(self.files()), 20)

    async def test_the_setting_brings_the_rest_with_the_next_repair(self):
        self.add_version(20)
        self.mock.add_images(VERSION, 5, listed=False)
        self.check(await self.fetch(), "done", expected=20, saved=20)
        self.assertEqual(await self.examples.incomplete({VERSION: MODEL}), set())
        self.want_all()
        await self.shut()
        await self.boot()  # the program remembers it
        self.assertEqual(await self.examples.incomplete({VERSION: MODEL}), {VERSION})
        self.mock.fail(r"^/api/v1/images", 500, times=3)
        self.check(await self.fetch(source="repair"), "partial", expected=20, saved=20, code="civitai_down")
        self.check(await self.fetch(source="repair"), "done", expected=25, saved=25)
        self.assertEqual(await self.examples.incomplete({VERSION: MODEL}), set())
        asked = len(self.mock.requests)
        await self.fetch(source="repair")
        self.assertEqual(len(self.mock.requests), asked)

    async def test_a_stopped_repair_still_brings_the_rest_later(self):
        self.add_version(20)
        self.mock.add_images(VERSION, 5, listed=False)
        await self.fetch()
        self.want_all()
        look, looking = module._missing_files, asyncio.Event()
        loop = asyncio.get_running_loop()

        def slow(*args):
            loop.call_soon_threadsafe(looking.set)
            time.sleep(0.1)
            return look(*args)

        for refresh in (False, True):
            looking.clear()
            with mock.patch.object(module, "_missing_files", slow):
                await self.examples.enqueue(MODEL, VERSION, "repair", refresh)
                await looking.wait()
                await self.examples.cancel(VERSION)
            self.assertEqual((self.examples.state(VERSION)["state"], self.examples._rows[VERSION]["more"]), ("paused", 1))
        self.check(await self.fetch(source="repair"), "done", expected=25, saved=25)

    async def test_a_full_page_without_its_prompts_is_not_finished(self):
        self.add_version(20)
        self.mock.fail(r"^/api/v1/images", 500, times=3)
        self.check(await self.fetch(), "partial", expected=20, saved=20, code="civitai_down")
        self.check(await self.fetch(source="repair"), "done", expected=20, saved=20)
        self.assertTrue(all(image["meta"] for image in await self.images()))

    async def test_pictures_of_the_older_manager_that_the_page_does_not_show(self):
        self.add_version(20)
        others = self.mock.add_images(VERSION, 3, listed=False)
        listed = {item["id"]: item for item in (await self.client.images(VERSION, "artist"))["items"]}
        images = [module.image_json(listed[image.id]) for image in others]
        images.append({**images[0], "image_id": 77, "uuid": None, "url": "https://elsewhere.example/77.png", "online": False})
        own = {**images[0], "image_id": None, "uuid": "own-1", "url": "", "online": False, "own": True}
        files = {}
        for number, image in enumerate([*images, own]):
            files[module.image_key(image)] = path = os.path.join(self._tmp.name, f"copy{number}.png")
            with open(path, "wb") as f:
                f.write(picture(9000 + number))

        async def older(version_id):
            return Saved(None, [dict(image) for image in images], dict(files), [dict(own)], {})

        self.examples.older = older
        self.mock.fail(re.escape(images[1]["uuid"]), 500, times=None)  # taken down, but the answer is no 404
        self.check(await self.fetch(), "done", expected=25, saved=25)
        shown = {image["image_id"] or image["uuid"]: image for image in await self.images()}
        self.assertEqual([shown[key]["online"] for key in (others[0].id, others[1].id, others[2].id, 77, "own-1")],
                         [True, False, True, False, False])
        for key, number in ((others[0].id, None), (others[1].id, 1), (77, 3)):
            with open(self.examples.media_path(MODEL, VERSION, f"{key}.png"), "rb") as f:
                self.assertEqual(f.read(), picture(key if number is None else 9000 + number))
        for _ in range(2):
            self.check(await self.fetch(refresh=True), "done", expected=25, saved=25)
        self.assertEqual(await self.examples.incomplete({VERSION: MODEL}), set())

    async def test_nobody_is_asked_twice_for_more_when_there_is_none(self):
        self.add_version(20)
        self.add_version(12, version_id=1002)
        self.add_version(20, version_id=1003)
        for version_id in (VERSION, 1002, 1003):
            await self.fetch(version_id)
        self.want_all()
        versions = {VERSION: MODEL, 1002: MODEL, 1003: MODEL}
        self.assertEqual(await self.examples.incomplete(versions), {VERSION, 1003})  # 12 images are all of them
        self.check(await self.fetch(source="repair"), "done", expected=20, saved=20)
        self.mock.remove_model(MODEL)
        self.client._cache.clear()
        self.check(await self.fetch(1003, source="repair"), "done", expected=20, saved=20, code="gone")
        self.assertEqual(await self.examples.incomplete(versions), set())

    async def test_without_the_setting_saved_images_stay_and_no_others_come(self):
        self.want_all()
        self.add_version(20)
        others = self.mock.add_images(VERSION, 6, listed=False)
        self.check(await self.fetch(), "done", expected=26, saved=26)
        self.want_all(False)
        self.check(await self.fetch(refresh=True), "done", expected=26, saved=26)
        self.assertTrue(all(image["online"] and image["saved"] for image in await self.images()))
        for image in others[:4]:
            os.unlink(self.examples.media_path(MODEL, VERSION, f"{image.id}.png"))
        self.assertEqual(await self.examples.incomplete({VERSION: MODEL}), {VERSION})
        self.check(await self.fetch(source="repair"), "done", expected=22, saved=22)
        self.assertEqual([image["image_id"] for image in await self.images()][20:], [image.id for image in others[4:]])
        self.assertEqual(await self.examples.incomplete({VERSION: MODEL}), set())
        await self.examples.delete_version(MODEL, VERSION, permanent=True)
        self.check(await self.fetch(), "done", expected=20, saved=20)

    async def test_an_unfinished_job_from_before_the_setting_ends_with_the_page(self):
        self.want_all()
        self.add_version(20)
        self.mock.add_images(VERSION, 30, listed=False)
        self.free = 0  # the list is not even made
        await self.examples.enqueue(MODEL, VERSION)
        self.want_all(False)
        self.free = 100 * GB
        self.check(await self.wait_for(), "done", expected=20, saved=20)

    async def test_a_database_from_before_the_setting(self):
        self.add_version(20)
        self.check(await self.fetch(), "done", expected=20, saved=20)
        await self.db.run(lambda conn: conn.execute("ALTER TABLE example_jobs DROP COLUMN more"))
        await self.shut()
        await self.boot()
        self.check(self.examples.state(VERSION), "done", expected=20, saved=20)
        self.want_all()  # that version of the program had fetched everything
        self.assertEqual(await self.examples.incomplete({VERSION: MODEL}), set())

    async def test_the_setting_brings_everything_of_the_author(self):
        self.want_all()
        # Later posts have higher post ids; the endpoint answers newest first.
        posts = [self.add_version(9, post_id=50), *(self.mock.add_images(VERSION, 25, post_id=p) for p in (70, 90, 80))]
        strangers = self.mock.add_images(VERSION, 3, username="somebody")
        self.check(await self.fetch(), "done", expected=84, saved=84)
        images = await self.images()
        ids = [image["image_id"] for image in images]
        listed = [image.id for image in [*posts[0], *posts[1]][:20]]
        rest = [image.id for post in (posts[1], posts[3], posts[2]) for image in post if image.id not in listed]
        self.assertEqual(ids, listed + rest)
        self.assertFalse({image.id for image in strangers} & set(ids))
        self.assertTrue(all(image["meta"] for image in images))
        self.assertEqual(self.mock.count(r"^/api/v1/images"), 1)
        for request in self.mock.requests:
            if request.path == "/api/v1/images":
                self.assertIn("username=artist", request.query)
        self.assertEqual(len(self.files()), 84)

    async def test_a_short_list_asks_for_one_page_only(self):
        self.add_version(12)
        self.mock.add_images(VERSION, 250, listed=False, post_id=1)
        listing = await module.list_images(self.client, await self.client.model(MODEL), VERSION, True)
        self.assertEqual((len(listing.images), listing.limited), (12, False))
        self.assertTrue(all(image["meta"] for image in listing.images))
        self.assertEqual(self.mock.count(r"^/api/v1/images"), 1)

    async def test_more_than_400_are_cut_with_a_remark(self):
        self.add_version(450)
        model = await self.client.model(MODEL)
        listing = await module.list_images(self.client, model, VERSION, True)
        self.assertEqual((len(listing.images), listing.limited), (400, True))
        self.assertEqual(self.mock.count(r"^/api/v1/images"), 2)

    async def test_creator_deleted(self):
        added = self.add_version(14, creator=None)
        added[12].meta = None
        self.check(await self.fetch(), "done", expected=14, saved=14)
        images = await self.images()
        self.assertEqual([bool(image["meta"]) for image in images], [i != 12 for i in range(14)])
        self.assertEqual(self.mock.count(r"^/api/v1/images\?imageId="), 3)
        self.assertEqual(self.mock.count(r"^/api/v1/images\?modelVersionId="), 0)

    async def test_creator_name_that_the_api_refuses(self):
        self.want_all()
        self.add_version(20, creator="art-ist")
        self.mock.add_images(VERSION, 9, listed=False)
        self.check(await self.fetch(), "done", expected=20, saved=20)
        self.assertTrue(all(image["meta"] for image in await self.images()))
        self.assertEqual(self.mock.count(r"^/api/v1/images\?modelVersionId="), 0)

    async def test_a_full_list_without_a_user_name_says_nothing_about_the_others(self):
        self.want_all()
        self.add_version(25)
        self.check(await self.fetch(), "done", expected=25, saved=25)
        lost = (await self.images())[22]
        self.mock._models[MODEL].creator = None  # deleted his account
        os.unlink(self.examples.media_path(MODEL, VERSION, lost["url"].rpartition("/")[2]))
        self.check(await self.fetch(refresh=True), "done", expected=25, saved=25)
        self.assertTrue(all(image["online"] for image in await self.images()))

    async def test_a_refresh_does_not_trust_the_answers_of_a_moment_ago(self):
        self.want_all()
        self.add_version(22)
        self.check(await self.fetch(), "done", expected=22, saved=22)
        self.mock.add_images(VERSION, 1)
        self.check(await self.fetch(refresh=True), "done", expected=23, saved=23)

    async def test_images_match_by_uuid_although_file_names_differ(self):
        added = self.add_version(20)
        listed = await self.client.model(MODEL)
        asked = await self.client.images(VERSION, "artist")
        self.assertNotEqual({i["url"].rsplit("/", 1)[1] for i in listed["modelVersions"][0]["images"]},
                            {i["url"].rsplit("/", 1)[1] for i in asked["items"]})
        self.check(await self.fetch(), "done", expected=20, saved=20)
        self.assertEqual(self.files(), [f"{image.id}.png" for image in added])

    async def test_version_without_images(self):
        self.add_version(0)
        self.check(await self.fetch(), "none")
        self.assertEqual(await self.images(), [])

    async def test_empty_prompt_is_not_asked_again(self):
        self.add_version(12, meta=None)
        for image in self.mock.version(VERSION).images:
            image.meta = {}  # hasMeta is true, but there is nothing in it
        await self.fetch()
        self.assertFalse(any(image["has_meta"] for image in await self.images()))
        os.unlink(self.examples.media_path(MODEL, VERSION, self.files()[0]))
        await self.fetch(source="repair")
        self.assertEqual(self.mock.count(r"^/api/v1/images"), 1)

    async def test_missing_prompts_do_not_make_the_set_incomplete_but_repair_asks_again(self):
        self.add_version(12)
        self.mock.fail(r"^/api/v1/images", 500, times=3)
        self.check(await self.fetch(), "done", expected=12, saved=12)
        self.assertEqual(sum(1 for image in await self.images() if image["meta"]), 10)
        self.client._cache.clear()
        self.mock.fail("^/api/", 503, times=None)
        self.check(await self.fetch(source="repair"), "done", expected=12, saved=12)
        self.mock.clear_faults()
        await self.fetch(source="repair")
        self.assertEqual(sum(1 for image in await self.images() if image["meta"]), 12)

    async def test_a_cut_off_list_that_cannot_be_completed_is_partial(self):
        self.want_all()
        self.add_version(30)
        self.mock.fail(r"^/api/v1/images", 500, times=3)
        self.check(await self.fetch(), "partial", expected=20, saved=20, code="civitai_down")
        await self.examples.retry(VERSION)
        self.check(await self.wait_for(), "done", expected=30, saved=30)

    async def test_online_images_save_nothing(self):
        self.add_version(25, kind="image", nsfw_level=8)
        self.want_all()
        images = await self.examples.online_images(MODEL, VERSION)
        self.assertEqual(len(images), 25)
        self.assertEqual({image["nsfw_level"] for image in images}, {8})
        self.assertTrue(images[0]["url"].startswith(self.mock.cdn_url))
        self.assertIsNone(await self.images())
        self.assertIsNone(self.examples.state(VERSION))
        self.assertFalse(os.path.exists(self.examples.dir()))


class Files(Case):
    async def test_video_with_the_real_thumbs(self):
        self.examples._thumbs = Thumbs(os.path.join(self.env.data_dir, "thumbs"))
        self.addCleanup(self.examples._thumbs.close)
        moving = self.add_version(1, kind="video", width=480)[0]
        still = self.mock.add_images(VERSION, 1, width=480)[0]
        self.check(await self.fetch(), "done", expected=2, saved=2)
        self.assertEqual(self.files(), [f"{moving.id}.mp4", f"{still.id}.png"])
        self.assertEqual(self.files(VERSION, "thumbs"), [f"{moving.id}.webp", f"{still.id}.webp"])
        self.assertIn("original=true", next(r.path for r in self.mock.requests if r.server == "cdn"))
        self.assertEqual((await self.images())[0]["type"], "video")

    async def test_civitai_makes_the_thumb_when_we_cannot(self):
        moving = self.add_version(1, kind="video")[0]
        self.thumbs.videos = False
        self.check(await self.fetch(), "done", expected=1, saved=1)
        self.assertEqual(self.files(VERSION, "thumbs"), [f"{moving.id}.webp"])
        self.assertEqual(self.mock.count("anim=false"), 1)

    async def test_no_thumb_at_all_is_no_failure(self):
        self.add_version(1, kind="video")
        self.thumbs.videos = False
        self.mock.fail("anim=false", 500, times=None)
        self.check(await self.fetch(), "done", expected=1, saved=1)
        self.assertTrue((await self.images())[0]["thumb_url"].startswith("http"))

    async def test_removed_image(self):
        added = self.add_version(5)
        added[2].missing = True
        self.check(await self.fetch(), "done", expected=5, saved=4, removed=1)
        self.assertEqual(len(await self.images()), 4)
        self.assertEqual(self.mock.count(added[2].uuid), 1)

    async def test_failed_image_is_partial_and_retry_fetches_only_that_one(self):
        added = self.add_version(5)
        self.mock.fail(added[3].uuid, 500, times=module.TRIES)
        self.check(await self.fetch(), "partial", expected=5, saved=4, failed=1, code="civitai_down")
        self.assertEqual(self.mock.count(added[3].uuid), module.TRIES)
        images = await self.images()
        self.assertTrue(images[3]["url"].startswith("http") and not images[3]["saved"])
        self.mock.requests.clear()
        await self.examples.retry(VERSION)
        self.check(await self.wait_for(), "done", expected=5, saved=5)
        self.assertEqual([r.path.split("/")[2] for r in self.mock.requests if r.server == "cdn"], [added[3].uuid])

    async def test_too_large_and_no_picture(self):
        added = self.add_version(3)
        added[0].data = b"x" * 5000
        added[1].data = b"<svg xmlns='http://www.w3.org/2000/svg'/>"
        with mock.patch.object(module, "MAX_BYTES", 4000):
            self.check(await self.fetch(), "partial", expected=3, saved=1, failed=2, code=mock.ANY)
        self.assertEqual(self.mock.count(added[0].uuid), 1)
        self.assertEqual(self.files(), [f"{added[2].id}.png"])

    async def test_an_image_429_stops_everybody_and_costs_no_try(self):
        self.add_version(6)
        self.mock.fail(r"/original=true/", 429, times=4, headers={"Retry-After": "1"})
        loop = asyncio.get_running_loop()
        started = loop.time()
        self.check(await self.fetch(), "done", expected=6, saved=6)
        self.assertGreaterEqual(loop.time() - started, 0.95)

    async def test_a_list_429_waits_and_goes_on(self):
        self.add_version(3)
        self.mock.fail(r"^/api/v1/models/", 429, times=1, headers={"Retry-After": "31"})
        with mock.patch.object(Examples, "_hold", autospec=True) as hold:
            self.check(await self.fetch(), "done", expected=3, saved=3)
        self.assertEqual(hold.call_args.args[1].params, {"retry_after": 31})

    async def test_media_path_is_strict(self):
        image = self.add_version(1)[0]
        await self.fetch()
        name = f"{image.id}.png"
        self.assertTrue(os.path.isfile(self.examples.media_path(str(MODEL), VERSION, name)))
        self.assertTrue(os.path.isfile(self.examples.media_path(MODEL, VERSION, f"{image.id}.webp", thumb=True)))
        for args in ((MODEL, VERSION, "../info.json"), (MODEL, VERSION, f"{name}/"), ("..", VERSION, name),
                     (MODEL, "desc", name), (MODEL, VERSION, "1.png"), (MODEL, VERSION, "info.json"),
                     (MODEL, VERSION, f"thumbs\\{image.id}.webp")):
            with self.assertRaises(LmpError, msg=args) as caught:
                self.examples.media_path(*args)
            self.assertEqual(caught.exception.status, 404)


class Jobs(Case):
    async def test_restart_in_the_middle_fetches_only_what_is_missing(self):
        added = self.add_version(8)
        for image in added[5:]:
            self.mock.fail(image.uuid, 500, times=None)
        with mock.patch.object(module, "RETRY_WAIT", 60):
            await self.examples.enqueue(MODEL, VERSION)
            await self.until(lambda: self.examples.state(VERSION)["saved"] == 5)
            # No clean shutdown: only the tasks end, as when the process is killed.
            for task in [self.examples._loop_task, *(t for j in self.examples._queue for t in j.tasks)]:
                task.cancel()
            self.examples._queue, self.examples._jobs = [], {}
            await self.shut()
        folder = os.path.join(self.examples.dir(), str(MODEL), str(VERSION))
        left_over = os.path.join(folder, f"{added[6].id}.lmp-tmp")
        with open(left_over, "wb") as f:
            f.write(b"half")
        os.utime(left_over, (1, 1))
        self.mock.clear_faults()
        self.mock.requests.clear()
        await self.boot()
        self.check(await self.wait_for(), "done", expected=8, saved=8)
        self.assertEqual({r.path.split("/")[2] for r in self.mock.requests if r.server == "cdn"},
                         {image.uuid for image in added[5:]})
        self.assertFalse(os.path.exists(left_over))

    async def test_refresh_keeps_what_civitai_removed(self):
        added = self.add_version(9)
        await self.fetch()
        for image in added[2:4]:
            self.mock.remove_image(image)
        new = self.mock.add_images(VERSION, 1)[0]
        self.check(await self.fetch(refresh=True), "done", expected=10, saved=10)
        images = {image["image_id"]: image for image in await self.images()}
        self.assertEqual(len(self.files()), 10)
        self.assertEqual({id for id, image in images.items() if not image["online"]}, {i.id for i in added[2:4]})
        self.assertTrue(all(image["saved"] and image["meta"] for image in images.values()))
        self.assertIn(new.id, images)

    async def test_refresh_from_9_to_7(self):
        added = self.add_version(9)
        await self.fetch()
        for image in added[7:]:
            self.mock.remove_image(image)
        self.check(await self.fetch(refresh=True), "done", expected=9, saved=9)
        self.assertEqual((len(self.files()), len(await self.images())), (9, 9))

    async def test_an_empty_list_replaces_nothing(self):
        added = self.add_version(4)
        await self.fetch()
        for image in added:
            self.mock.remove_image(image)
        self.check(await self.fetch(refresh=True), "done", expected=4, saved=4)

    async def test_model_gone(self):
        self.add_version(3)
        await self.fetch()
        self.mock.remove_model(MODEL)
        self.check(await self.fetch(refresh=True), "done", expected=3, saved=3, code="gone")
        info = await self.examples.load_info(MODEL)
        self.assertTrue(info["gone"] and info["model"]["gone"])
        self.assertEqual(info["model"]["name"], "水彩 LoRA")
        self.assertTrue(all(image["online"] for image in await self.images()))

    async def test_version_gone_and_never_known(self):
        self.add_version(3)
        await self.fetch()
        self.mock.add_version(MODEL, 1002, "v2", published_at="2026-02-01T00:00:00.000Z")
        self.mock.remove_version(VERSION)
        self.check(await self.fetch(refresh=True), "done", expected=3, saved=3, code="gone")
        versions = {v["id"]: v for v in (await self.examples.load_info(MODEL))["model"]["versions"]}
        self.assertTrue(versions[VERSION]["gone"])
        self.assertIsNone(versions[1002]["gone"])
        await self.examples.enqueue(999, 9999)
        self.check(await self.wait_for(9999), "none", code="gone")
        self.assertFalse(os.path.exists(os.path.join(self.examples.dir(), "999")))

    async def test_offline_is_partial_and_continues_after_a_restart(self):
        self.add_version(2)
        self.mock.fail("^/api/", 503, times=None)
        self.check(await self.fetch(), "partial", code="civitai_down")
        self.mock.clear_faults()
        await self.shut()
        await self.boot()
        self.check(await self.wait_for(states=("done",)), "done", expected=2, saved=2)

    async def test_a_complete_set_stays_complete_when_nobody_can_be_asked(self):
        self.want_all()
        self.add_version(30)
        await self.fetch()
        for unreachable in ("^/api/", "^/api/v1/images"):
            self.client._cache.clear()  # it keeps the answers for 5 minutes
            self.mock.fail(unreachable, 503, times=None)
            self.check(await self.fetch(refresh=True), "done", expected=30, saved=30)
            self.assertIsNone((await self.examples.load_info(MODEL))["gone"])
            self.mock.clear_faults()
        self.mock.add_images(VERSION, 3, listed=False)
        self.check(await self.fetch(refresh=True), "done", expected=33, saved=33)

    async def refresh_without_an_answer(self):
        """A refresh of the complete version, while CivitAI has not said anything yet."""
        asked = asyncio.Event()

        async def silence(*_, **__):
            asked.set()
            await asyncio.Event().wait()

        with mock.patch.object(self.client, "model", silence):
            await self.examples.enqueue(MODEL, VERSION, "repair", refresh=True)
            await asked.wait()
        self.assertEqual(self.examples.state(VERSION)["state"], "running")

    async def test_a_cancelled_refresh_leaves_a_complete_set_complete(self):
        self.add_version(3)
        await self.fetch()
        self.mock.remove_model(MODEL)
        self.check(await self.fetch(refresh=True), "done", expected=3, saved=3, code="gone")
        await self.refresh_without_an_answer()
        self.assertTrue(await self.examples.cancel(VERSION))
        self.check(self.examples.state(VERSION), "done", expected=3, saved=3, code="gone")
        await self.shut()
        await self.boot()
        self.mock.fail("^/api/", 503, times=None)
        await self.examples.retry(VERSION)  # as after a deletion that failed
        self.check(await self.wait_for(), "done", expected=3, saved=3, code="gone")

    async def test_a_cancelled_refresh_that_has_found_new_images_leaves_them_missing(self):
        self.add_version(3)
        await self.fetch()
        new = self.mock.add_images(VERSION, 1)[0]
        self.mock.fail(new.uuid, 500, times=None)
        with mock.patch.object(module, "RETRY_WAIT", 60):
            await self.examples.enqueue(MODEL, VERSION, refresh=True)
            await self.until(lambda: self.examples.state(VERSION)["expected"] == 4)
            await self.examples.cancel(VERSION)
        self.check(self.examples.state(VERSION), "paused", expected=4, saved=3, code="cancelled")

    async def test_the_program_ends_during_a_refresh(self):
        self.add_version(3)
        await self.fetch()
        await self.refresh_without_an_answer()
        await self.shut()
        self.mock.fail("^/api/", 503, times=None)
        await self.boot()
        self.check(await self.wait_for(), "done", expected=3, saved=3)

    async def test_a_new_folder_in_the_middle_of_a_job(self):
        added = self.add_version(6)
        self.mock.fail(added[5].uuid, 500, times=None)
        new = os.path.join(self._tmp.name, "new")
        with mock.patch.object(module, "RETRY_WAIT", 60):
            await self.examples.enqueue(MODEL, VERSION, "user")
            await self.until(lambda: self.examples.state(VERSION)["saved"] == 5)
            self.settings.update({"examples_dir": new})
            self.mock.clear_faults()
            await self.examples.restart()
        self.check(await self.wait_for(), "done", expected=6, saved=6)
        self.assertEqual(self.files(), [f"{image.id}.png" for image in added])
        self.assertEqual((await self.examples.load_info(MODEL))["model"]["versions"][0]["saved_by"], "user")

    async def test_a_job_always_ends(self):
        self.add_version(2)
        path = os.path.join(self.examples.dir(), str(MODEL), "info.json")

        async def forget(job):  # somebody puts another info.json there at the last moment
            with open(path, encoding="utf-8") as f:
                info = json.load(f)
            with open(path, "w", encoding="utf-8") as f:
                json.dump({**info, "examples": {}}, f)
            return {}

        with mock.patch.object(self.examples, "_save_description_images", forget):
            self.check(await self.fetch(), "done", expected=2, saved=2)
        self.assertEqual(len(await self.images()), 2)
        with mock.patch.object(self.examples, "_save_description_images", side_effect=KeyError), \
                self.assertLogs("lora_manager_plus", "ERROR"):
            self.check(await self.fetch(refresh=True), "partial", expected=2, saved=2, code="internal")

    async def test_low_disk_pauses_and_resumes_by_itself(self):
        self.add_version(3)
        self.free = 9 * GB
        await self.examples.enqueue(MODEL, VERSION)
        state = await self.wait_for(states=("paused",))
        self.assertEqual(state["error"], {"code": "disk_full", "params": {"needed": 10 * GB, "free": 9 * GB}})
        self.assertEqual(self.mock.requests, [])
        self.changes.clear()
        self.free = 11 * GB
        self.check(await self.wait_for(), "done", expected=3, saved=3)
        self.assertIn(VERSION, self.changes)

    async def test_low_disk_stops_a_refresh_only_when_there_are_new_images(self):
        self.add_version(3)
        await self.fetch()
        self.free = 9 * GB
        self.check(await self.fetch(refresh=True), "done", expected=3, saved=3)
        self.mock.add_images(VERSION, 2)
        await self.examples.enqueue(MODEL, VERSION, refresh=True)
        self.check(await self.wait_for(states=("paused",)), "paused", expected=5, saved=3, code="disk_full")
        self.free = 11 * GB
        self.check(await self.wait_for(), "done", expected=5, saved=5)

    async def test_cancel_stays_cancelled_until_retry(self):
        added = self.add_version(6)
        self.mock.fail(added[5].uuid, 500, times=None)
        with mock.patch.object(module, "RETRY_WAIT", 60):
            await self.examples.enqueue(MODEL, VERSION)
            await self.until(lambda: self.examples.state(VERSION)["saved"] == 5)
            await self.examples.cancel(VERSION)
        self.check(self.examples.state(VERSION), "paused", expected=6, saved=5, code="cancelled")
        self.assertFalse([name for name in self.files() if name.endswith(".lmp-tmp")])
        self.mock.clear_faults()
        self.mock.requests.clear()
        await self.shut()
        await self.boot()
        await asyncio.sleep(0.05)
        self.assertEqual(self.examples.state(VERSION)["state"], "paused")
        self.assertEqual(self.mock.requests, [])
        await self.examples.retry(VERSION)
        self.check(await self.wait_for(), "done", expected=6, saved=6)

    async def test_cancel_and_a_new_request_in_the_same_moment(self):
        added = self.add_version(3)
        self.mock.fail(added[2].uuid, 500, times=None)
        with mock.patch.object(module, "RETRY_WAIT", 60):
            await self.examples.enqueue(MODEL, VERSION)
            await self.until(lambda: self.examples.state(VERSION)["saved"] == 2)
            self.mock.clear_faults()
            await asyncio.gather(self.examples.cancel(VERSION), self.examples.enqueue(MODEL, VERSION))
        self.assertIn(self.examples.state(VERSION)["state"], ("waiting", "running"))
        self.check(await self.wait_for(), "done", expected=3, saved=3)

    async def test_saving_on_purpose_counts_while_the_job_still_runs(self):
        image = self.add_version(2)[1]
        self.mock.fail(image.uuid, 500, times=1)
        with mock.patch.object(module, "RETRY_WAIT", 0.3):
            await self.examples.enqueue(MODEL, VERSION)
            await self.until(lambda: self.examples.state(VERSION)["saved"] == 1)
            await self.examples.enqueue(MODEL, VERSION, "user")
            await self.examples.enqueue(MODEL, VERSION, "repair")  # changes nothing any more
            self.check(await self.wait_for(), "done", expected=2, saved=2)
        info = await self.examples.load_info(MODEL)
        self.assertEqual(info["model"]["versions"][0]["saved_by"], "user")
        self.assertEqual((await self.examples.usage(set(), set()))["orphans"], [])

    async def test_no_job_without_enqueue(self):
        # A cancelled model download never calls enqueue: nothing may exist for it.
        self.add_version(3)
        await self.examples.save_info(await self.client.model(MODEL), "download")
        self.assertIsNone(self.examples.state(VERSION))
        self.assertIsNone(await self.images())
        with self.assertRaises(LmpError):
            await self.examples.retry(VERSION)

    async def test_repair_of_a_complete_version_costs_nothing_but_a_lost_file_is_fetched(self):
        added = self.add_version(3)
        await self.fetch()
        self.mock.requests.clear()
        self.changes.clear()
        self.check(await self.fetch(source="repair"), "done", expected=3, saved=3)
        self.assertEqual((self.mock.requests, self.changes), ([], [VERSION]))
        os.unlink(self.examples.media_path(MODEL, VERSION, f"{added[1].id}.png"))
        await self.examples.enqueue(MODEL, VERSION, "repair")
        self.check(await self.wait_for(), "done", expected=3, saved=3)
        self.assertEqual(sum(1 for r in self.mock.requests if r.server == "cdn"), 1)

    async def test_order_and_limit_of_four(self):
        for number in range(3):
            self.add_version(6, version_id=VERSION + number)
        running, most, order = 0, 0, []
        original = self.client.fetch_media

        async def fetch_media(url, dest, limit):
            nonlocal running, most
            order.append(int(dest.split(os.sep)[-2]))
            running, most = running + 1, max(most, running + 1)
            await asyncio.sleep(0.02)
            try:
                return await original(url, dest, limit)
            finally:
                running -= 1

        with mock.patch.object(self.client, "fetch_media", fetch_media):
            await self.examples.enqueue(MODEL, VERSION, "repair")
            await self.examples.enqueue(MODEL, VERSION + 1)
            await self.examples.enqueue(MODEL, VERSION + 2)
            for number in range(3):
                await self.wait_for(VERSION + number)
        self.assertEqual(most, module.MAX_FETCHES)
        self.assertEqual(order[-1], VERSION)
        self.assertEqual(order[0], VERSION + 2)

    async def test_changes_are_reported_but_not_for_every_image(self):
        self.add_version(30)
        with mock.patch.object(module, "NOTIFY_WAIT", 0.5):
            await self.fetch()
        self.assertLess(len(self.changes), 15)


class Info(Case):
    async def test_info_is_merged_and_works_offline(self):
        url = f"https://image.civitai.com/x/217179cb-87a0-4e96-8d77-e410f757aba0/width=525/a.jpeg"
        self.mock.add_model(MODEL, "水彩", description=f'<p onclick="x()">Hi<script>1</script></p><img src="{url}">')
        self.mock.add_version(MODEL, VERSION, "v1", trained_words=["a, b,", " c "], description="<b>old")
        self.mock.add_version(MODEL, 1002, "v2", published_at="2026-05-01T00:00:00.000Z")
        self.mock.add_file(VERSION, "x.safetensors")
        await self.examples.save_info(await self.client.model(MODEL), "user")
        self.mock.remove_version(1002)
        self.mock.version(VERSION).description = None
        self.mock.version(VERSION).trained_words = ["neu"]
        await self.examples.save_info(await self.client.model(MODEL, fresh=True), None)
        info = await self.examples.load_info(MODEL)
        self.assertEqual((info["saved_by"], info["gone"]), ("user", None))
        self.assertEqual(info["model"]["description_html"], f'<p>Hi</p><img src="{url}" alt="">')
        first, second = info["model"]["versions"]
        self.assertEqual((first["id"], first["trained_words"], first["description_html"], first["gone"]),
                         (VERSION, ["neu"], "<b>old</b>", None))
        self.assertEqual(second["id"], 1002)
        self.assertTrue(second["gone"])
        self.assertIsNone(first["saved_by"])
        self.assertIsNone(await self.examples.load_info(5))

    async def test_a_model_that_is_gone(self):
        self.add_version(1)
        await self.examples.mark_gone(MODEL)
        self.assertIsNone(await self.examples.load_info(MODEL))
        await self.fetch()
        await self.examples.mark_gone(MODEL)
        first = (await self.examples.load_info(MODEL))["gone"]
        self.assertTrue(first)
        with mock.patch.object(module, "now_str", return_value="later"):
            await self.examples.mark_gone(MODEL)
        self.assertEqual((await self.examples.load_info(MODEL))["gone"], first)

    async def test_pictures_of_the_description_become_local(self):
        self.add_version(1)
        picture_of = self.mock.add_images(VERSION, 1, listed=False)[0]
        shown, lost = self.mock.media_url(picture_of), f"{self.mock.cdn_url}/x/nothing/width=1/a.png"
        self.mock._models[MODEL].description = "".join(
            f'<img src="{src}">' for src in (shown, lost, "https://evil.example/a"))
        await self.fetch()
        html = (await self.examples.load_info(MODEL))["model"]["description_html"]
        sources = re.findall(r'src="([^"]+)"', html)
        self.assertEqual(sources, [f"info/{MODEL}/desc/{picture_of.uuid}.png", lost])
        self.assertTrue(os.path.isfile(self.examples.desc_path(MODEL, f"{picture_of.uuid}.png")))

    async def test_damaged_info_is_set_aside(self):
        self.add_version(2)
        await self.fetch()
        path = os.path.join(self.examples.dir(), str(MODEL), "info.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("{half")
        for look in (self.examples.load_info(MODEL), self.images(), self.examples.usage(set(), set())):
            self.assertFalse((await look or {}).get("orphans"))
        self.assertEqual(self.files(""), ["info.json"])  # looking changes nothing
        self.mock.requests.clear()
        self.check(await self.fetch(source="repair"), "done", expected=2, saved=2)
        self.assertEqual(sum(1 for r in self.mock.requests if r.server == "cdn"), 0)
        self.assertEqual(len(await self.images()), 2)
        self.assertEqual(len(self.files("")), 2)

    async def test_info_json_has_no_key_and_is_plain(self):
        self.settings.update({"civitai_api_key": "topsecret"})
        self.add_version(1)
        await self.fetch()
        with open(os.path.join(self.examples.dir(), str(MODEL), "info.json"), encoding="utf-8") as f:
            text = f.read()
        self.assertNotIn("topsecret", text)
        entry = json.loads(text)["examples"][str(VERSION)]
        self.assertEqual(entry["saved_by"], "download")
        self.assertEqual({"image_id", "uuid", "file", "thumb", "online"} - set(entry["images"][0]), set())


class Storage(Case):
    async def test_usage_and_orphans(self):
        for number, source in enumerate(("download", "download", "user", "repair")):
            self.add_version(2, version_id=VERSION + number)
            await self.fetch(VERSION + number, source=source)
        with mock.patch.object(module, "free_space", lambda folder: 5):
            usage = await self.examples.usage({VERSION}, set())
        self.assertEqual((usage["versions"], usage["free"]), (4, 5))
        self.assertEqual([o["version_id"] for o in usage["orphans"]], [VERSION + 1, VERSION + 3])
        self.assertEqual(usage["orphans"][0]["name"], f"水彩 LoRA v{VERSION + 1}")
        saved = await self.examples.saved({VERSION + number: MODEL for number in (1, 2, 99)})
        self.assertEqual({id: (item["count"], item["keep"]) for id, item in saved.items()},
                         {VERSION + 1: (2, False), VERSION + 2: (2, True)})
        size = saved[VERSION + 1]["bytes"]
        self.assertEqual(usage["orphans"][0]["bytes"], size)
        self.assertGreater(usage["bytes"], 4 * size)
        self.assertEqual((await self.examples.usage(set(), {MODEL}))["orphans"], [])
        versions = {v["id"]: v["saved_by"] for v in (await self.examples.load_info(MODEL))["model"]["versions"]}
        self.assertEqual(versions[VERSION + 2], "user")
        self.mock.remove_model(MODEL)
        await self.fetch(VERSION + 1, refresh=True)
        self.assertEqual((await self.examples.usage(set(), set()))["orphans"], [])

    async def test_other_folders_are_not_ours(self):
        self.add_version(2)
        await self.fetch()
        ours = await self.examples.usage(set(), set())
        self.assertEqual([o["version_id"] for o in ours["orphans"]], [VERSION])
        for name in ("2024/12/a.png", "2024/05/b.png", "2024/c.png", "2023", f"{MODEL}/77/d.png", f"0{MODEL}/{VERSION}/e.png",
                     f"{MODEL}/0{VERSION}/f.png"):
            path = os.path.join(self.examples.dir(), *name.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(picture(1))
        with open(os.path.join(self.examples.dir(), "2024", "info.json"), "w", encoding="utf-8") as f:
            f.write('{"model": "Canon"}')
        self.assertEqual(await self.examples.usage(set(), set()), ours)
        self.assertEqual(list(await self.examples.saved({12: 2024, 77: MODEL, VERSION: MODEL})), [VERSION])
        with self.assertRaises(LmpError):
            self.examples.media_path(2023, 12, "a.png")
        with mock.patch.object(module.trash, "to_trash", side_effect=AssertionError):
            await self.examples.delete_version(2024, 12)
            await self.examples.delete_version(MODEL, 77, permanent=True)
        self.assertTrue(os.path.exists(os.path.join(self.examples.dir(), str(MODEL), "77", "d.png")))

    async def test_images_of_a_version_without_texts_are_not_left_over(self):
        self.add_version(2)
        await self.fetch()
        path = os.path.join(self.examples.dir(), str(MODEL), "info.json")
        with open(path, encoding="utf-8") as f:
            info = json.load(f)
        info["model"]["versions"] = []
        with open(path, "w", encoding="utf-8") as f:
            json.dump(info, f)
        self.assertEqual(info["examples"][str(VERSION)]["saved_by"], "download")
        self.assertEqual((await self.examples.usage(set(), set()))["orphans"], [])
        self.assertTrue((await self.examples.saved({VERSION: MODEL}))[VERSION]["keep"])

    async def test_images_without_their_info_json_are_not_left_over(self):
        self.add_version(2)
        await self.fetch()
        before = await self.examples.usage(set(), set())
        path = os.path.join(self.examples.dir(), str(MODEL), "info.json")
        size = os.path.getsize(path)
        os.unlink(path)
        usage = await self.examples.usage(set(), set())
        self.assertEqual((usage["bytes"], usage["versions"], usage["orphans"]), (before["bytes"] - size, 1, []))
        self.assertTrue((await self.examples.saved({VERSION: MODEL}))[VERSION]["keep"])
        with self.assertRaises(LmpError):
            self.examples.media_path(MODEL, VERSION, self.files()[0])
        await self.shut()  # without the table of jobs nothing says any more that they are ours
        os.unlink(os.path.join(self.env.data_dir, "lmp.db"))
        await self.boot()
        usage = await self.examples.usage(set(), set())
        self.assertEqual((usage["bytes"], usage["versions"], usage["orphans"]), (0, 0, []))

    async def test_delete_version(self):
        self.add_version(3)
        self.add_version(2, version_id=1002)
        await self.fetch()
        await self.fetch(1002)
        folder = os.path.join(self.examples.dir(), str(MODEL), str(VERSION))
        moved = []

        async def to_trash(paths):
            moved.extend(paths)
            for path in paths:
                os.rename(path, path + ".bin")

        with mock.patch.object(module.trash, "to_trash", to_trash):
            await self.examples.delete_version(MODEL, VERSION)
        self.assertEqual(moved, [folder])
        self.assertIsNone(self.examples.state(VERSION))
        self.assertEqual(self.examples.state(1002)["state"], "done")
        images = await self.images()
        for image in images:
            self.assertTrue(image["meta"] and not image["saved"] and image["url"].startswith("http"))
        self.assertIsNotNone(await self.examples.load_info(MODEL))
        rows = await self.db.run(lambda c: c.execute("SELECT version_id FROM example_jobs").fetchall())
        self.assertEqual(rows, [(1002,)])

    async def test_delete_forever(self):
        self.add_version(2)
        await self.fetch()
        with mock.patch.object(module.trash, "to_trash", side_effect=AssertionError):
            await self.examples.delete_version(MODEL, VERSION, permanent=True)
        self.assertFalse(os.path.exists(os.path.join(self.examples.dir(), str(MODEL), str(VERSION))))
        self.assertIsNone(self.examples.state(VERSION))

    async def test_delete_that_fails_keeps_the_images(self):
        self.add_version(2)
        await self.fetch()

        async def to_trash(paths):
            raise LmpError("trash_unavailable")

        with mock.patch.object(module.trash, "to_trash", to_trash), self.assertRaises(LmpError):
            await self.examples.delete_version(MODEL, VERSION)
        self.check(self.examples.state(VERSION), "done", expected=2, saved=2)
        self.assertEqual(len(self.files()), 2)

    async def test_pause_for_delete_stops_all_writing(self):
        added = self.add_version(10)
        self.mock.fail(added[9].uuid, 500, times=None)
        with mock.patch.object(module, "RETRY_WAIT", 60):
            await self.examples.enqueue(MODEL, VERSION)
            await self.until(lambda: self.examples.state(VERSION)["saved"] >= 3)
            self.assertTrue(await self.examples.pause_for_delete(VERSION))
            self.assertFalse(await self.examples.pause_for_delete(VERSION))
        before = self.files(), self.files(VERSION, "thumbs")
        await asyncio.sleep(0.1)
        self.assertEqual((self.files(), self.files(VERSION, "thumbs")), before)

    async def test_folder_choice(self):
        self.assertEqual(self.examples.dir(), os.path.join(self.env.models_dir, "lmp_examples"))
        with mock.patch.object(module, "_writable", return_value=False):
            other = Examples(self.env, self.db, self.client, self.settings, self.thumbs, None)
            self.assertEqual(other.dir(), os.path.join(self.env.data_dir, "examples"))
        good = os.path.join(self._tmp.name, "範例")
        os.makedirs(good)
        self.assertEqual(self.examples.check_dir(good), good)
        for path, reason in (("x", "not_absolute"), (good + "x", "missing"),
                             (self.env.roots("loras")[0], "model_folder")):
            with self.assertRaises(LmpError) as caught:
                self.examples.check_dir(path)
            self.assertEqual(caught.exception.params, {"reason": reason})
        self.settings.update({"examples_dir": good})
        self.assertEqual(self.examples.dir(), good)

    async def test_a_folder_with_other_content_gets_a_folder_of_ours(self):
        pictures = os.path.join(self._tmp.name, "Pictures")
        os.makedirs(os.path.join(pictures, "2024", "12"))
        inside = os.path.join(pictures, "lmp_examples")
        self.assertEqual(self.examples.check_dir(pictures), inside)
        self.assertEqual(self.examples.check_dir(inside), inside)  # the page shows this path and may send it again
        self.assertEqual(self.examples.check_dir(self.env.models_dir), os.path.join(self.env.models_dir, "lmp_examples"))
        self.settings.update({"examples_dir": inside})
        self.add_version(1)
        await self.fetch()
        self.assertEqual(self.examples.check_dir(inside), inside)
        moved = os.path.join(self._tmp.name, "moved")
        os.rename(inside, moved)
        self.assertEqual(self.examples.check_dir(moved), moved)  # what we have saved is known everywhere
        with open(inside, "wb"), self.assertRaises(LmpError) as caught:
            self.examples.check_dir(pictures)
        self.assertEqual(caught.exception.params, {"reason": "read_only"})


if __name__ == "__main__":
    unittest.main()
