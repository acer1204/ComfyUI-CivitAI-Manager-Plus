"""CivitaiClient against the mock: parameters, errors, retries, redirects, who gets the key."""

import asyncio
import hashlib
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import aiohttp
from helpers import make_png
from mock_civitai import MockCivitai

from lmp import civitai
from lmp.civitai import CivitaiClient, is_public_host
from lmp.util import LmpError


class FakeSettings:
    def __init__(self, **values):
        self.values = {"nsfw_mode": "hide", "proxy": "", **values}
        self.key = ""

    def get(self, key):
        return self.values[key]

    def api_key(self):
        return (self.key, "settings") if self.key else ("", None)


class Case(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.settings = FakeSettings()
        self.mock = await MockCivitai().start()
        self.addAsyncCleanup(self.mock.stop)
        self.client = CivitaiClient(self.settings, self.mock.url, self.mock.media_hosts)
        self.client.backoff = 0.01
        self.addAsyncCleanup(self.client.close)

    def path(self, name):
        return os.path.join(self._tmp.name, name)

    def fill(self):
        self.mock.add_model(1, "Water Colour", tags=["Style", "anime"], creator="ann", stats={"thumbsUpCount": 9})
        self.mock.add_version(1, 11, "v1", "SDXL 1.0")
        self.mock.add_version(1, 12, "v2", "Pony", published_at="2026-03-01T00:00:00.000Z")
        self.mock.add_model(2, "Ink Colour", type="LoCon", tags=["anime"], creator="bob", stats={"thumbsUpCount": 5})
        self.mock.add_version(2, 21, "v1", "SD 1.5")
        self.mock.add_model(3, "Adult", type="Checkpoint", nsfw=True, creator="bob", tags=["style"])
        self.mock.add_version(3, 31, "v1", "SDXL 1.0")
        self.mock.add_model(4, "Hidden", minor=True)
        self.mock.add_version(4, 41, "v1")

    async def ids(self, **filters):
        return [model["id"] for model in (await self.client.search(**filters))["items"]]

    async def fails(self, code, awaitable):
        with self.assertRaises(LmpError) as caught:
            await awaitable
        self.assertEqual(caught.exception.code, code)
        return caught.exception


class Search(Case):
    async def test_filters(self):
        self.fill()
        self.assertEqual(await self.ids(), [1, 2])
        self.assertEqual(await self.ids(query="colour"), [1, 2])
        self.assertEqual(await self.ids(types=["LORA", "LoCon"]), [1, 2])
        self.assertEqual(await self.ids(base_models=["SD 1.5", "Pony"]), [1, 2])
        self.assertEqual(await self.ids(base_models=["Pony"]), [1])
        self.assertEqual(await self.ids(category="style"), [1])
        self.assertEqual(await self.ids(query="bob", by="user"), [2])
        self.assertEqual(await self.ids(query="Anime", by="tag"), [1, 2])
        self.settings.values["nsfw_mode"] = "blur"
        self.assertEqual(await self.ids(query="bob", by="user"), [2, 3])

    async def test_tag_and_category_send_one_tag_and_filter_the_other_here(self):
        self.fill()
        self.assertEqual(await self.ids(query="anime", by="tag", category="Style"), [1])
        self.assertNotIn("style", self.mock.requests[-1].query.lower())

    async def test_query_that_repeats_the_user_name_is_dropped(self):
        self.fill()
        self.assertEqual(await self.ids(query="Ann ", username="ann"), [1])
        self.assertNotIn("query=", self.mock.requests[-1].query)

    async def test_unknown_user_finds_nothing(self):
        self.fill()
        self.assertEqual(await self.client.search(query="no-body", by="user"), {"items": [], "next_cursor": None})

    async def test_unknown_sort_and_pages_by_cursor_only(self):
        for number in range(1, 8):
            self.mock.add_model(number, f"m{number}", stats={"thumbsUpCount": -number})
            self.mock.add_version(number, number * 10)
        first = await self.client.search(query="m", sort="Most Buzz", period="Month", limit=3)
        second = await self.client.search(query="m", limit=3, cursor=first["next_cursor"])
        last = await self.client.search(query="m", limit=3, cursor=second["next_cursor"])
        self.assertEqual([m["id"] for page in (first, second, last) for m in page["items"]], [1, 2, 3, 4, 5, 6, 7])
        self.assertIsNone(last["next_cursor"])
        self.assertIn("sort=Highest+Rated", self.mock.requests[0].query)
        self.assertIn("period=Month", self.mock.requests[0].query)
        self.assertEqual(self.mock.count("page="), 0)

    async def test_pasted_address(self):
        self.fill()
        self.assertEqual(await self.ids(query="https://civitai.com/models/4/hidden"), [4])  # no list shows it
        found = (await self.client.search(query="civitai.red/models/1?modelVersionId=11", by="tag"))["items"]
        self.assertEqual([version["id"] for version in found[0]["modelVersions"]], [11, 12])
        self.assertEqual(await self.ids(query="https://civitai.red/api/download/models/21"), [2])
        self.assertEqual(await self.ids(query="https://civitai.com/models/999"), [])
        self.assertEqual(await self.ids(query="1"), [])  # a number is searched as a name

    async def test_enums(self):
        choices = await self.client.enums()
        self.assertEqual(choices["base_models"][0], "Flux.1 D")
        self.assertEqual(len(choices["base_models"]), len(set(choices["base_models"])))
        self.assertIn("SD 2.1", choices["base_models"])
        self.assertEqual((len(choices["categories"]), len(choices["sorts"]), len(choices["periods"])), (15, 7, 5))
        await self.client.enums()
        self.assertEqual(self.mock.count("enums"), 1)

    async def test_enums_without_a_connection(self):
        self.mock.fail("enums", 503, times=None)
        choices = await self.client.enums()
        self.assertIn("SDXL 1.0", choices["base_models"])
        self.assertIn("LORA", choices["types"])


class Lookups(Case):
    async def test_model_version_hash_ids(self):
        self.fill()
        data = bytes(range(256)) * 4500  # more than 1,114,112 bytes, so it has an AutoV1
        self.mock.add_file(11, "a.safetensors", data)
        sha256 = hashlib.sha256(data).hexdigest()
        self.assertEqual((await self.client.version_by_hash(sha256))["id"], 11)
        autov1 = hashlib.sha256(data[0x100000:0x110000]).hexdigest()[:8]
        self.assertEqual((await self.client.version_by_hash(autov1))["id"], 11)
        self.assertIsNone(await self.client.version_by_hash("0" * 64))
        self.assertEqual((await self.client.version(11))["modelId"], 1)
        self.assertEqual((await self.client.model(4))["name"], "Hidden")
        self.assertEqual({m["id"] for m in await self.client.models_by_ids([1, 3, 3, 4, 77])}, {1, 3})
        await self.fails("not_found", self.client.model(77))
        self.mock.fail("/by-hash/00000000", 200, body='{"id": 5}')
        await self.fails("bad_response", self.client.version_by_hash("0" * 8))

    async def test_many_ids_are_split(self):
        for number in range(1, 121):
            self.mock.add_model(number, "m")
            self.mock.add_version(number, number + 1000)
        self.assertEqual(len(await self.client.models_by_ids(range(1, 121))), 120)
        self.assertEqual(self.mock.count(r"^/api/v1/models\?"), 3)

    async def test_images(self):
        self.fill()
        added = self.mock.add_images(11, 230)
        first = await self.client.images(11, "ann")
        second = await self.client.images(11, "ann", first["next_cursor"])
        self.assertEqual((len(first["items"]), len(second["items"]), second["next_cursor"]), (200, 30, None))
        one = civitai.image_json(await self.client.image(added[4].id))
        self.assertEqual((one["image_id"], one["uuid"], one["meta"]["seed"]), (added[4].id, added[4].uuid, added[4].id))
        self.assertIsNone(await self.client.image(1))
        for name in (None, "", "a-b", "名"):
            with self.assertRaises(ValueError):
                await self.client.images(11, name)

    async def test_cache(self):
        self.fill()
        model = await self.client.model(1)
        model["modelVersions"].clear()  # a caller may do what it wants with its copy
        self.assertEqual(len((await self.client.model(1))["modelVersions"]), 2)
        self.assertEqual(self.mock.count("/models/1"), 1)
        await self.client.model(1, fresh=True)
        self.assertEqual(self.mock.count("/models/1"), 2)
        with mock.patch.object(civitai, "CACHE_SECONDS", -1):
            await self.client.model(1)
        self.assertEqual(self.mock.count("/models/1"), 3)
        with mock.patch.object(civitai, "CACHE_ENTRIES", 2):
            for id in (1, 2, 3):
                await self.client.model(id, fresh=True)
            self.assertEqual(len(self.client._cache), 2)


class Errors(Case):
    async def dead_server(self):
        """An address that hangs up, and the first lines that it got. (Windows needs 2 s to refuse a connection.)"""
        seen = []

        async def hang_up(reader, writer):
            seen.append((await reader.readline()).decode())
            writer.close()

        server = await asyncio.start_server(hang_up, "127.0.0.1", 0)
        self.addCleanup(server.close)
        return f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}", seen

    async def test_statuses(self):
        for status, key, code in ((401, "", "key_needed"), (401, "k", "key_rejected"), (403, "", "forbidden"),
                                  (403, "k", "key_rejected"), (404, "", "not_found"), (400, "", "bad_response")):
            self.settings.key = key
            self.mock.fail("/models/1", status)
            await self.fails(code, self.client.model(1))
        self.assertEqual(self.mock.count("/models/1"), 6)  # none of these is tried again

    async def test_retries(self):
        self.fill()
        self.mock.fail("/models/1", 503, times=2)
        self.assertEqual((await self.client.model(1))["id"], 1)
        self.mock.fail("/models/2", 500, times=None)
        await self.fails("civitai_down", self.client.model(2))
        self.assertEqual(self.mock.count("/models/2"), 3)

    async def test_retry_after(self):
        self.fill()
        self.mock.fail("/models/1", 429, headers={"Retry-After": "0"})
        self.assertEqual((await self.client.model(1))["id"], 1)
        self.mock.fail("/models/2", 429, times=None, headers={"Retry-After": "45"})
        error = await self.fails("rate_limited", self.client.model(2))
        self.assertEqual((error.params, self.mock.count("/models/2")), ({"retry_after": 45}, 1))
        self.mock.fail("/models/3", 429, times=None)
        error = await self.fails("rate_limited", self.client.model(3))
        self.assertEqual((error.params, self.mock.count("/models/3")), ({"retry_after": 60}, 3))

    async def test_answers_that_are_no_data(self):
        self.mock.fail("/models/1", 200, body="<html>", content_type="text/html")
        await self.fails("bad_response", self.client.model(1))
        for body in ("[]", "[" * 100_000):
            self.mock.fail("/models/1", 200, body=body)
            await self.fails("bad_response", self.client.model(1))

    async def test_offline_and_timeout(self):
        address, seen = await self.dead_server()
        client = CivitaiClient(self.settings, address)
        client.backoff = 0.01
        self.addAsyncCleanup(client.close)
        await self.fails("offline", client.model(1))
        self.assertGreaterEqual(len(seen), 3)
        with mock.patch.object(civitai, "API_TIMEOUT", aiohttp.ClientTimeout(total=0.0001)):
            await self.fails("timeout", self.client.model(1))

    async def test_proxy_setting_is_used_at_once(self):
        self.fill()
        await self.client.model(1)
        self.settings.values["proxy"], seen = await self.dead_server()
        await self.fails("offline", self.client.model(2))
        self.assertIn(f"GET {self.mock.url}/api/v1/models/2", seen[0])


class Media(Case):
    async def test_bytes_decide_the_extension(self):
        self.fill()
        image, moving = self.mock.add_images(11, 1)[0], self.mock.add_images(11, 1, kind="video")[0]
        dest = self.path("圖 #1%.lmp-tmp")
        self.assertEqual(await self.client.fetch_media(self.mock.media_url(image), dest, 10 ** 6), "png")
        self.assertTrue(os.path.getsize(dest))
        urls = civitai.media_urls({"url": self.mock.media_url(image)})
        self.assertEqual(await self.client.fetch_media(urls["thumb_url"], dest, 10 ** 6), "webp")
        urls = civitai.media_urls({"url": self.mock.media_url(moving), "type": "video"})
        self.assertEqual(await self.client.fetch_media(urls["url"], dest, 10 ** 6), "mp4")
        self.assertEqual(await self.client.fetch_media(urls["thumb_url"], dest, 10 ** 6), "webp")

    async def test_nothing_stays_after_a_failure(self):
        self.fill()
        with open(make_png(self.path("big.png"), 200, 200, noise=True), "rb") as f:
            big = f.read()
        os.unlink(self.path("big.png"))
        large, script = self.mock.add_images(11, 1, data=big)[0], self.mock.add_images(11, 1, data=b"<svg/>")[0]
        dest = self.path("x")
        await self.fails("file_too_large", self.client.fetch_media(self.mock.media_url(large), dest, 1000))
        await self.fails("bad_response", self.client.fetch_media(self.mock.media_url(script), dest, 1000))
        large.missing = True
        await self.fails("not_found", self.client.fetch_media(self.mock.media_url(large), dest, 1000))
        self.assertEqual(os.listdir(self._tmp.name), [])

    async def test_cancel_leaves_no_file(self):
        self.fill()
        image = self.mock.add_images(11, 1)[0]
        started = asyncio.Event()

        async def endless(*_):
            started.set()
            yield b"\x89PNG"
            await asyncio.sleep(60)

        with mock.patch.object(aiohttp.StreamReader, "iter_any", endless):
            task = asyncio.create_task(self.client.fetch_media(self.mock.media_url(image), self.path("x"), 1000))
            await started.wait()
            await asyncio.sleep(0.05)
            self.assertEqual(os.listdir(self._tmp.name), ["x"])
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(os.listdir(self._tmp.name), [])

    async def test_cancel_while_the_file_is_being_created(self):
        self.fill()
        image = self.mock.add_images(11, 1)[0]
        started, opened = threading.Event(), []

        def slow_open(*args):
            started.set()
            time.sleep(0.1)
            opened.append(open(*args))
            return opened[0]

        with mock.patch.object(civitai, "open", slow_open, create=True):
            task = asyncio.create_task(self.client.fetch_media(self.mock.media_url(image), self.path("x"), 1000))
            await asyncio.to_thread(started.wait)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(opened[0].closed)
        self.assertEqual(os.listdir(self._tmp.name), [])

    async def test_only_civitai_and_never_with_the_key(self):
        self.fill()
        self.settings.key = "secret"
        image = self.mock.add_images(11, 1)[0]
        cases = {
            "http://image.civitai.com/a.png": "forbidden", "https://evil.example/a.png": "forbidden",
            "https://civitai.com.evil.example/a": "forbidden", "https://127.0.0.1/a.png": "forbidden",
            "file:///c:/a.png": "bad_response", "": "bad_response", "nothing": "bad_response",
            "http://[bad": "bad_response",
            # An i without a dot is another domain, which anybody can buy.
            "https://image.c\u0131vitai.com/a.png": "forbidden", "https://image.xn--cvitai-p9a.com/a.png": "forbidden",
        }
        for url, code in cases.items():
            self.assertFalse(self.client.is_media_url(url), url)
            await self.fails(code, self.client.fetch_media(url, self.path("x"), 1000))
        for url in ("https://image.civitai.com/a.png", "https://IMAGE.Civitai.com/a.png"):
            self.assertTrue(self.client.is_media_url(url))
        self.assertFalse(CivitaiClient(self.settings).is_media_url(self.mock.media_url(image)))
        self.mock.fail(image.uuid, 302, headers={"Location": "http://127.0.0.1:1/x"})
        await self.fails("forbidden", self.client.fetch_media(self.mock.media_url(image), self.path("x"), 1000))
        await self.client.fetch_media(self.mock.media_url(image), self.path("x"), 10 ** 6)
        self.assertFalse(any("Authorization" in request.headers for request in self.mock.requests))


class Download(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.fill()
        self.data = b"0123456789" * 1000
        self.mock.add_file(11, "模型 #1.safetensors", self.data)
        for name in ("b.safetensors", "c.safetensors"):
            self.mock.add_file(11, name, name.encode() * 100, fp="fp16")
        self.raw = next(v for v in (await self.client.model(1))["modelVersions"] if v["id"] == 11)
        self.url = civitai.model_files(self.raw)[0]["downloadUrl"]

    async def read(self, url=None, headers=None):
        async with await self.client.open_download(url or self.url, headers) as response:
            return response, await response.read()

    async def test_key_stays_with_civitai_and_the_signature_survives(self):
        self.settings.key = "secret"
        response, body = await self.read()
        self.assertEqual((response.status, body), (200, self.data))
        first, second = self.mock.requests[-2:]
        self.assertEqual((first.server, first.headers["Authorization"]), ("api", "Bearer secret"))
        self.assertEqual((second.server, "Authorization" in second.headers), ("cdn", False))
        self.assertIn("ComfyUI-LoRA-Manager-Plus/", second.headers["User-Agent"])

    async def test_every_file_has_its_own_address(self):
        raw = [file["downloadUrl"] for file in self.raw["files"]]
        self.assertEqual(raw[1], raw[2])  # as CivitAI answers
        bodies = [(await self.read(file["downloadUrl"]))[1] for file in civitai.model_files(self.raw)]
        self.assertEqual(bodies, [self.data, b"b.safetensors" * 100, b"c.safetensors" * 100])

    async def test_ranges(self):
        response, _ = await self.read()
        etag = response.headers["ETag"]
        response, body = await self.read(headers={"Range": "bytes=9000-", "If-Range": etag})
        self.assertEqual((response.status, body), (206, self.data[9000:]))
        response, body = await self.read(headers={"Range": "bytes=9000-", "If-Range": '"old"'})
        self.assertEqual((response.status, len(body)), (200, 10000))
        response, _ = await self.read(headers={"Range": "bytes=10000-"})
        self.assertEqual(response.status, 416)

    async def test_login(self):
        self.mock.login_required.add(11)
        await self.fails("key_needed", self.client.open_download(self.url))
        self.mock.api_key = "right"
        self.settings.key = "wrong"
        await self.fails("key_rejected", self.client.open_download(self.url))
        self.settings.key = "right"
        self.assertEqual((await self.read())[1], self.data)

    async def test_refused_addresses(self):
        await self.fails("forbidden", self.client.open_download("https://evil.example/x"))
        await self.fails("forbidden", self.client.open_download(f"{self.mock.cdn_url}/signed/1"))
        signed = "?X-Amz-Signature=topsecret"
        for target in ("http://cdn.example.com/x", "https://10.0.0.1/x", "https://localhost/x", "https://[::1]/x"):
            self.mock.fail("/api/download", 307, headers={"Location": target + signed})
            error = await self.fails("forbidden", self.client.open_download(self.url))
            self.assertNotIn("topsecret", f"{error} {error.params}")
        self.mock.fail("/api/download", 307, times=None, headers={"Location": self.url})
        await self.fails("bad_response", self.client.open_download(self.url))
        self.assertEqual(self.mock.count("/api/download"), 4 + civitai.MAX_HOPS + 1)

    async def test_a_page_is_no_file(self):
        self.mock.fail("/signed/", 200, body="<html>", content_type="text/html")
        await self.fails("bad_response", self.client.open_download(self.url))
        self.mock.fail("/signed/", 403)
        await self.fails("forbidden", self.client.open_download(self.url))

    async def test_mock_can_cut_and_slow_down(self):
        self.mock.cut_after(4000)
        with self.assertRaises(aiohttp.ClientError):
            await self.read()
        self.mock.speed = 50000
        started = asyncio.get_running_loop().time()
        self.assertEqual((await self.read())[1], self.data)
        self.assertGreater(asyncio.get_running_loop().time() - started, 0.15)

    def test_public_hosts(self):
        for host in ("a.r2.cloudflarestorage.com", "civitai.com", "b2.civitai.com."):
            self.assertTrue(is_public_host(host), host)
        for host in ("", None, "localhost", "x.localhost", "nas", "nas.local", "10.0.0.1", "127.1", "2130706433",
                     "0x7f.0.0.1", "1.0x7f", "::1", "fe80::1"):
            self.assertFalse(is_public_host(host), host)


if __name__ == "__main__":
    unittest.main()
