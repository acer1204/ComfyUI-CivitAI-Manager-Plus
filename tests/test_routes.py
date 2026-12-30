"""The HTTP interface with the real services behind it, against the mock CivitAI."""

import asyncio
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import aiohttp
import helpers
from aiohttp.test_utils import TestClient, TestServer
from mock_civitai import MockCivitai, picture

from lmp import __version__, access, civitai, downloader, examples, fileops, routes, trash, workflow
from lmp import services as services_module
from lmp.services import Services
from lmp.sidecar import read_meta
from lmp.util import LmpError, entry_id

KEY = "k3y-that-must-not-leak"
SECRETS = (KEY, "Traceback", "signature=")
GB = 1024 ** 3


def content(seed, size=1_200_000):
    """Large enough for CivitAI's short hash."""
    return random.Random(seed).randbytes(size)


async def until(check, seconds=20):
    ends = time.monotonic() + seconds
    while not await check():
        if time.monotonic() > ends:
            raise AssertionError("it never happened")
        await asyncio.sleep(0.02)


class Page:
    """What the manager page does with the API. Every answer is searched for things nobody may see."""

    def __init__(self, session, base=""):
        self.session, self.base = session, base

    async def call(self, method, path, expect=200, **options):
        async with self.session.request(method, f"{self.base}/api/lmp/{path}", **options) as response:
            text = await response.text()
            for secret in SECRETS:
                assert secret not in text and secret not in str(response.headers), (path, secret)
            data = json.loads(text)
            assert response.status == expect, (method, path, response.status, text[:500])
            assert data["ok"] is (expect == 200), text[:500]
            assert response.headers["Cache-Control"] == "no-store", path
            return data

    async def get(self, path, expect=200, **params):
        return await self.call("GET", path, expect, params=params)

    async def post(self, path, body=None, expect=200, **options):
        return await self.call("POST", path, expect, json=body or {}, headers={"X-LMP": "1"}, **options)

    async def error(self, path, body=None, status=400):
        """The code of a refused POST."""
        return (await self.post(path, body, expect=status))["error"]

    async def row(self, id):
        return next((row for row in (await self.get("downloads"))["rows"] if row["id"] == id), None)

    async def finished(self, id, status="done"):
        async def reached():
            row = await self.row(id)
            assert row and (row["status"] in ("queued", "running", status)), row
            return row["status"] == status

        await until(reached)
        return await self.row(id)

    async def task(self, task):
        async def ended():
            nonlocal task
            task = next(item for item in (await self.get("tasks"))["tasks"] if item["id"] == task["id"])
            return task["status"] != "running"

        await until(ended)
        return task

    async def delete(self, **body):
        """The result of the task that deletes models."""
        return (await self.task((await self.post("models/delete", body))["task"]))["result"]


class Case(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        for target, name, value in (
                (downloader, "RESERVE", 0), (examples, "free_space", lambda folder: 100 * GB),
                (examples, "NOTIFY_WAIT", 0.02), (examples, "RETRY_WAIT", 0.01),
                (fileops, "recycle", lambda paths: [os.unlink(path) for path in paths])):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.env = helpers.FakeEnv(os.path.join(folder.name, "資料 #1"))
        self.root = self.env.roots("loras")[0]
        self.mock = await MockCivitai().start()
        self.addAsyncCleanup(self.mock.stop)
        self.services, self.page = await self.open()

    async def open(self):
        services = Services(self.env, base_url=self.mock.url, media_hosts=self.mock.media_hosts)
        client = TestClient(TestServer(helpers.comfy_app(services)))
        await client.start_server()
        self.addAsyncCleanup(services.close)
        self.addAsyncCleanup(client.close)
        return services, Page(client)

    def model(self, name, seed=0, meta=None, cover=False, category="loras"):
        path = os.path.join(self.env.roots(category)[0], *name.split("/"))
        helpers.make_model(path, seed=seed)
        stem = os.path.splitext(path)[0]
        if meta:
            Path(stem + ".json").write_text(json.dumps(meta), "utf-8")
        if cover:
            helpers.make_png(stem + ".preview.png")
        return entry_id(path)

    async def scanned(self, category="loras"):
        await self.page.get("folders", category=category)

        async def ready():
            return not (await self.page.get("models", category=category))["scanning"]

        await until(ready)

    def publish(self, model_id=100, version_id=1001, images=3, seed=1, **version):
        if model_id not in self.mock._models:
            self.mock.add_model(model_id, "水彩 LoRA", tags=["style"])
        self.mock.add_version(model_id, version_id, trained_words=["wash"], **version)
        self.mock.add_file(version_id, f"water{version_id}.safetensors", data=content(seed))
        return self.mock.add_images(version_id, images)

    async def download(self, model_id=100, version_id=1001):
        answer = await self.page.post("downloads/add", {"items": [{"model_id": model_id, "version_id": version_id}]})
        return await self.page.finished(answer["added"][0]["id"])

    def saved(self, model_id=100, version_id=1001):
        folder = Path(self.env.models_dir, "lmp_examples", str(model_id), str(version_id))
        return sorted(path.name for path in folder.glob("*.*"))


class ThePage(Case):
    async def fetch(self, path):
        async with self.page.session.get(path) as response:
            return response.status, response.headers, await response.read()

    async def test_page_and_its_files(self):
        status, headers, body = await self.fetch("/loras-plus")
        self.assertEqual((status, headers["Cache-Control"]), (200, "no-cache"))
        self.assertIn("script-src 'self';", headers["Content-Security-Policy"])
        html = body.decode()
        self.assertNotIn("{{V}}", html)
        files = re.findall(r'(?:src|href)="(loras-plus/static/v[0-9a-f]{12}/[^"]+)"', html)
        self.assertGreater(len(files), 10)
        for file in files:
            status, headers, body = await self.fetch("/" + file)
            self.assertEqual(status, 200, file)
            self.assertEqual(headers["Content-Type"], ("text/css" if file.endswith(".css") else "text/javascript")
                             + "; charset=utf-8")
            self.assertEqual((headers["Cache-Control"], headers["X-Content-Type-Options"]), (routes.FOREVER, "nosniff"))
        status, headers, _ = await self.fetch("/loras-plus/static/js/main.js")
        self.assertEqual((status, headers["Cache-Control"]), (200, "no-cache"))

    async def test_only_files_of_the_page(self):
        for path in ("index.html", "js/../index.html", "%2e%2e/%2e%2e/__init__.py", "..%2f..%2fREADME.md", "js%5c..%5cindex.html",
                     "/etc/passwd", "C:/Windows/win.ini", "js", "js/", "js/none.js", "js/main.js%00.css", "js/main.js::$DATA",
                     "v123456789abc/../../../lmp/util.py", "v123456789abc/v123456789abc/js/main.js"):
            status, headers, body = await self.fetch(aiohttp.client.URL(f"/loras-plus/static/{path}", encoded=True))
            self.assertEqual(status, 404, path)
            if headers["Content-Type"].startswith("application/json"):
                self.assertEqual(headers["Cache-Control"], "no-store")


class WhoMayDoWhat(Case):
    async def everything(self, expected, headers=None, only=("GET", "POST")):
        """Call every route; expected(method, path) is the wanted error code, or None for "not refused"."""
        for method, path, _ in routes.Api(None).table():
            if method not in only:
                continue
            address = re.sub(r"\{(\w+)(?::(?:[^{}]|\{[^{}]*\})*)?\}",
                             lambda match: "0" * 24 if match[1] == "id" else "1", path)
            async with self.page.session.request(
                    method, f"/lmp/{address}", headers=headers, **({"json": {}} if method == "POST" else {})) as response:
                error = (json.loads(await response.text())).get("error")
                refused = error if error in ("login_needed", "read_only", "bad_origin", "another_instance") else None
                self.assertEqual(refused, expected(method, path), (method, path))
                self.assertNotEqual(error, "internal", path)

    async def test_other_web_pages_cannot_write(self):
        await self.everything(lambda method, path: "bad_origin", only=("POST",))
        await self.everything(lambda method, path: "bad_origin", {"X-LMP": "0"}, only=("POST",))
        for options in ({"data": "{}"}, {"data": {"patch": "x"}}, {"data": b"{}", "headers": {"Content-Type": "text/plain"}}):
            headers = {"X-LMP": "1", **options.pop("headers", {})}
            answer = await self.page.call("POST", "settings", 403, headers=headers, **options)
            self.assertEqual(answer["error"], "bad_origin")
        for body in ("{", "[]", '"x"'):
            answer = await self.page.call("POST", "settings", 400, data=body,
                                          headers={"X-LMP": "1", "Content-Type": "application/json"})
            self.assertEqual(answer["error"], "bad_request")

    async def test_other_devices_can_only_look(self):
        def expected(method, path):
            free = method == "GET" or path.startswith(("workflow/", "civitai/", "access/log"))
            return None if free else "read_only"

        away = {"X-LMP": "1", "X-Forwarded-For": "10.0.0.7"}
        with mock.patch.object(workflow, "ACK_TIMEOUT", 0.01):
            self.mock.fail("/api/", 404, times=None)
            await self.everything(expected, away)
        await self.page.post("settings", {"patch": {"proxy": "http://me:hidden@10.0.0.1:1"}})
        config = await self.page.call("GET", "config", headers=away)
        self.assertEqual((config["access"], config["settings"]["proxy"]), ("readonly", ""))
        self.assertEqual((await self.page.get("config"))["access"], "full")

    async def test_password(self):
        cheap = mock.patch.dict(access._SCRYPT, {"n": 16, "p": 1})
        cheap.start()
        self.addCleanup(cheap.stop)
        page = self.page
        self.assertEqual((await page.get("config"))["has_password"], False)
        self.assertEqual(await page.error("access/password", {"new": "short"}), "bad_password")
        await page.post("access/password", {"new": "correct horse"})
        config = await page.get("config")  # this browser stays signed in
        self.assertEqual((config["access"], config["has_password"]), ("full", True))

        self.page.session.session.cookie_jar.clear()
        self.assertEqual(await page.get("config"), {"ok": True, "version": __version__, "access": "login"})
        allowed = ("config", "access/login")
        await self.everything(lambda method, path: None if path in allowed else "login_needed", {"X-LMP": "1"})
        self.assertEqual(await page.error("access/login", {"password": "wrong"}, 403), "wrong_password")
        self.assertEqual(await page.error("access/login", {}, 403), "wrong_password")
        await page.post("access/login", {"password": "correct horse"})
        self.assertEqual((await page.get("config"))["access"], "full")

        self.assertEqual(await page.error("access/password", {"new": "", "current": "no"}, 403), "wrong_password")
        await page.post("access/logout")
        await page.get("models", 401, category="loras")
        await page.post("access/login", {"password": "correct horse"})
        await page.post("access/password", {"new": "", "current": "correct horse"})
        self.assertEqual((await page.get("config"))["access"], "full")
        self.assertEqual(await page.error("access/login", {"password": "x"}, 409), "no_password")

    async def test_second_comfyui(self):
        self.publish()
        await self.page.post("models/bulk", {"ids": [self.model("a.safetensors")]}, expect=404)
        other, page = await self.open()
        self.assertEqual((await page.get("downloads"))["rows"], [])
        self.assertFalse(other.owner)
        self.page, first = page, self.page
        free = ("workflow/", "civitai/", "access/log")
        with mock.patch.object(workflow, "ACK_TIMEOUT", 0.01):
            await self.everything(lambda method, path: None if method == "GET" or path.startswith(free)
                                  else "another_instance", {"X-LMP": "1"})
        await self.scanned()
        self.assertEqual((await page.get("models", category="loras"))["total"], 1)
        # The other one is gone: the next request takes over, or the program by itself.
        await self.services.close()
        await page.post("folders/create", {"category": "loras", "root_index": 0, "folder": "new"})
        self.assertTrue(other.owner)
        self.assertEqual((await first.get("downloads"))["rows"], [])
        self.assertFalse(self.services.owner)
        with mock.patch.object(services_module, "TAKE_OVER_SECONDS", 0.05):
            self.services.start_soon()
            await asyncio.sleep(0.1)
            await other.close()

            async def took_over():
                return self.services.owner

            await until(took_over)

    async def test_the_password_counts_in_a_comfyui_that_was_started_before_it(self):
        cheap = mock.patch.dict(access._SCRYPT, {"n": 16, "p": 1})
        cheap.start()
        self.addCleanup(cheap.stop)
        await self.page.get("config")
        _, second = await self.open()
        self.assertEqual((await second.get("config"))["access"], "full")
        await self.page.post("access/password", {"new": "correct horse"})
        self.assertEqual((await second.get("config"))["access"], "login")
        await second.get("models", 401, category="loras")
        await second.post("access/login", {"password": "correct horse"})
        self.assertEqual((await second.get("config"))["access"], "full")
        await self.page.post("access/password", {"new": "battery staple", "current": "correct horse"})
        self.assertEqual((await second.get("config"))["access"], "login")
        self.assertEqual(await second.error("access/login", {"password": "correct horse"}, 403), "wrong_password")
        await self.page.post("access/password", {"new": "", "current": "battery staple"})
        self.assertEqual((await second.get("config"))["access"], "full")

    async def test_one_browser_is_signed_in_to_two_comfyuis(self):
        cheap = mock.patch.dict(access._SCRYPT, {"n": 16, "p": 1})
        cheap.start()
        self.addCleanup(cheap.stop)
        await self.page.post("access/password", {"new": "correct horse"})
        self.env.port = 8189
        _, second = await self.open()
        first_jar, second_jar = (page.session.session.cookie_jar for page in (self.page, second))
        await second.post("access/login", {"password": "correct horse"})
        self.assertEqual({cookie.key for jar in (first_jar, second_jar) for cookie in jar},
                         {"lmp_session_8188", "lmp_session_8189"})
        await second.post("access/logout")
        self.assertEqual(len(second_jar), 0)
        self.assertEqual((await second.get("config"))["access"], "login")
        self.assertEqual((await self.page.get("config"))["access"], "full")

    async def test_looking_writes_nothing(self):
        self.publish(images=1)
        await self.download()
        self.publish(version_id=1002, published_at="2026-05-01T00:00:00.000Z")
        path = Path(self.env.models_dir, "lmp_examples", "100", "info.json")
        before = path.read_bytes()
        _, second = await self.open()
        away = {"headers": {"X-Forwarded-For": "10.0.0.7"}}
        for page, options in ((self.page, away), (second, {})):
            info = await page.call("GET", "info/100", params={"refresh": 1}, **options)
            self.assertEqual((info["source"], info["stale"], len(info["model"]["versions"])), ("local", False, 2))
        self.mock.remove_model(100)
        await self.page.call("GET", "info/100", params={"refresh": 1}, **away)
        self.assertEqual(path.read_bytes(), before)
        path.write_text("{half", "utf-8")
        self.assertEqual((await self.page.call("GET", "info/100", **away))["source"], "online")
        self.assertEqual(path.read_text("utf-8"), "{half")
        self.assertEqual(len(list(path.parent.glob("info.json*"))), 1)

    async def test_a_bug_is_one_word_for_the_page(self):
        with mock.patch.object(self.services, "storage", side_effect=RuntimeError(KEY)), \
                self.assertLogs("lora_manager_plus", "ERROR") as logged:
            answer = await self.page.get("storage", 500)
        self.assertEqual((answer["error"], answer["message"]), ("internal", "internal"))
        self.assertIn("RuntimeError", logged.output[0])

    async def test_first_requests_wait_for_the_start(self):
        paths = ["downloads", "tasks", "favorites", "config", "storage"]
        self.services.start_soon()
        answers = await asyncio.gather(*map(self.page.get, paths), self.page.get("models", category="loras"))
        self.assertEqual(len(answers), 6)
        self.assertTrue(self.services.owner)

    async def test_a_failed_start_is_tried_again(self):
        with mock.patch("lmp.library.Library.start", side_effect=OSError("disk")), \
                self.assertLogs("lora_manager_plus", "ERROR"):
            await self.page.get("downloads", 500)
        await self.page.get("downloads")
        self.assertTrue(self.services.owner)


class Settings(Case):
    async def test_settings_and_key(self):
        page = self.page
        with mock.patch.dict(os.environ, {}, clear=False):
            for name in ("CIVITAI_API_TOKEN", "CIVITAI_API_KEY", "CIVITAI_TOKEN"):
                os.environ.pop(name, None)
            self.assertEqual((await page.get("config"))["api_key_source"], None)
            answer = await page.post("settings", {"patch": {"civitai_api_key": KEY, "max_concurrent": 9, "nsfw_mode": "blur"}})
            self.assertEqual((answer["has_api_key"], answer["api_key_source"]), (True, "settings"))
            self.assertEqual((answer["settings"]["max_concurrent"], answer["settings"]["nsfw_mode"]), (5, "blur"))
            config = await page.get("config")
            self.assertEqual(config["settings"], answer["settings"])
            self.assertEqual([category["key"] for category in config["categories"]], list(helpers.CATEGORIES))
            self.assertEqual(config["categories"][0], {
                "key": "loras", "label": "LoRA", "label_en": "LoRA", "default_root": 0,
                "roots": [{"index": 0, "name": "loras", "path": self.root}]})
            self.assertEqual((config["comfy_open"], config["external_media_blocked"], config["port"]), (False, False, 8188))
            self.assertGreater(config["models_dir_free"], 0)
            self.assertEqual(config["examples_dir"], os.path.join(self.env.models_dir, "lmp_examples"))
            answer = await page.post("settings", {"patch": {"civitai_api_key": ""}})
            self.assertFalse(answer["has_api_key"])

    async def test_bad_settings(self):
        page = self.page
        for patch in ({"nsfw_mode": "x"}, {"proxy": "ftp://x"}, {"examples_dir": 5}, {"path_template": "../x"}):
            self.assertEqual(await page.error("settings", {"patch": patch}), "bad_setting")
        self.assertEqual(await page.error("settings", {"patch": []}), "bad_request")
        for folder in ("relative", os.path.join(self.env.data_dir, "none"), self.root):
            self.assertEqual(await page.error("settings", {"patch": {"examples_dir": folder}}), "bad_examples_dir")
        # This folder has other content, so the images get their own folder in it.
        ours = os.path.join(self.env.data_dir, "lmp_examples")
        answer = await page.post("settings", {"patch": {"examples_dir": self.env.data_dir}})
        self.assertEqual((answer["settings"]["examples_dir"], (await page.get("config"))["examples_dir"]), (ours, ours))
        await page.post("settings", {"patch": {"examples_dir": ours}})

    async def test_another_examples_folder_while_images_arrive(self):
        images = self.publish(images=4)
        self.mock.fail(images[3].uuid + "/original", 500, times=None)
        with mock.patch.object(examples, "RETRY_WAIT", 60):
            id = (await self.page.post("downloads/add", {"items": [{"model_id": 100}]}))["added"][0]["id"]

            async def three_are_there():
                return len(self.saved()) == 3

            await until(three_are_there)
            await self.page.post("settings", {"patch": {"examples_dir": self.env.data_dir}})
            self.mock.clear_faults()
        await self.page.finished(id)
        self.assertEqual(len(list(Path(self.env.data_dir, "lmp_examples", "100", "1001").glob("*.png"))), 4)


class Models(Case):
    async def test_list(self):
        for i in range(5):
            self.model(f"SDXL/m{i}.safetensors", i, {"model_id": i + 1, "version_id": i + 11, "base_model": "SDXL 1.0",
                                                     "tags": ["a", f"t{i}"], "published_at": f"2026-01-0{i + 1}T00:00:00.000Z"})
        plain = self.model("plain.safetensors", 9)
        await self.scanned()
        page = self.page
        everything = await page.get("models", category="loras", page_size=4)
        self.assertEqual([everything[key] for key in ("total", "page", "pages", "scanning", "unmatched")], [6, 1, 2, False, 1])
        self.assertEqual([card["name"] for card in everything["items"]], ["plain", "m4", "m3", "m2"])
        self.assertEqual([card["name"] for card in (await page.get("models", category="loras", page_size=4, page=99))["items"]],
                         ["m1", "m0"])

        async def names(**filters):
            return [card["name"] for card in (await page.get("models", category="loras", sort="name", order="asc", **filters))["items"]]

        self.assertEqual(await names(folder="SDXL", search="M3"), ["m3"])
        self.assertEqual([await names(stem=stem) for stem in ("M3", "m3.safetensors", "m")], [["m3"], ["m3"], []])
        self.assertEqual(await names(recursive=0), ["plain"])
        self.assertEqual(await names(base_model=["SDXL 1.0", "Pony"], tag=["a", "t1"]), ["m1"])
        self.assertEqual(await names(tag=["t0", "t1"], tag_mode="any"), ["m0", "m1"])
        await page.post(f"models/{plain}/update", {"favorite": True})
        self.assertEqual(await names(favorites="true"), ["plain"])
        self.assertEqual(await names(favorites=0, missing_info=1, updates=0), ["m0", "m1", "m2", "m3", "m4", "plain"])
        self.assertEqual((await page.get("models/ids", category="loras", favorites=1))["ids"], [plain])
        facets = await page.get("facets", category="loras", tag="t1")
        self.assertEqual(facets["base_models"], [{"name": "SDXL 1.0", "count": 1}])
        self.assertIn({"name": "a", "count": 1}, facets["tags"])
        folders = await page.get("folders", category="loras")
        self.assertEqual((folders["tree"][0]["path"], folders["root_count"], folders["total"]), ("SDXL", 1, 6))

        for path in ("models", "models/ids", "folders", "facets"):
            for category in ({}, {"category": "nope"}, {"category": "../x"}):
                self.assertEqual((await page.get(path, 400, **category))["error"], "unknown_category")
        for bad in ({"page": "x"}, {"page_size": "-1"}, {"favorites": "maybe"}):
            self.assertEqual((await page.get("models", 400, category="loras", **bad))["error"], "bad_request")

        folders = await page.get("folders", category="loras", by="author")
        for branch in folders["tree"]:
            for path in ("models", "models/ids"):
                found = await page.get(path, category="loras", by="author", folder=branch["path"])
                self.assertEqual(found["total"] if path == "models" else len(found["ids"]), branch["count"])
        self.assertEqual((sum(branch["count"] for branch in folders["tree"]), folders["total"]), (6, 6))
        for path in ("models", "models/ids", "folders", "facets"):
            self.assertEqual((await page.get(path, 400, category="loras", by="size"))["error"], "bad_request")

    async def test_one_model(self):
        id = self.model("a.safetensors", 1, {"model_id": 5, "version_id": 6, "model_name": "Name", "trained_words": ["x"]}, cover=True)
        other = self.model("b.safetensors", 2)
        await self.scanned()
        page = self.page
        model = (await page.get(f"models/{id}"))["model"]
        self.assertEqual((model["title"], model["abs_path"], model["companions"]),
                         ("Name", os.path.join(self.root, "a.safetensors"), ["a.json", "a.preview.png"]))

        session = self.page.session
        for query, expected in ((model["preview"]["url"], routes.FOREVER), (f"models/{id}/preview?full=1", "no-cache")):
            async with session.get(f"/api/lmp/{query}", headers={"Range": "bytes=0-7"}) as response:
                self.assertEqual((response.status, await response.read()), (206, b"\x89PNG\r\n\x1a\n"))
                self.assertEqual((response.headers["Content-Type"], response.headers["Cache-Control"]), ("image/png", expected))
                self.assertEqual(response.headers["Content-Security-Policy"], "default-src 'none'; sandbox")
        await page.get(f"models/{other}/preview", 404)

        changed = (await page.post(f"models/{id}/update", {
            "favorite": True, "notes": "mine", "tags": [" a ", "a", ""], "trigger_words": [], "base_model": "Pony",
            "strength_model": 0.7, "strength_clip": None}))["model"]
        self.assertEqual([changed[key] for key in ("favorite", "notes", "tags", "trigger_words", "base_model", "syntax")],
                         [True, "mine", ["a"], [], "Pony", "<lora:a:0.7>"])
        changed = (await page.post(f"models/{id}/update", {"trigger_words": None, "base_model": "", "favorite": False}))["model"]
        self.assertEqual((changed["trigger_words"], changed["base_model"], changed["favorite"]), (["x"], None, False))
        for bad in ({"favorite": 1}, {"notes": 5}, {"tags": "a"}, {"tags": [1]}, {"strength_model": "1"},
                    {"strength_clip": True}, {"strength_model": 1e9}, {"base_model": []}, {"notes": "x" * 60_000}):
            self.assertEqual(await page.error(f"models/{id}/update", bad), "bad_request", bad)

        renamed = (await page.post(f"models/{id}/rename", {"name": "新名字"}))["model"]
        self.assertEqual((renamed["file_name"], renamed["notes"]), ("新名字.safetensors", "mine"))
        self.assertEqual(await page.error(f"models/{other}/rename", {"name": "../b"}), "bad_name")
        self.assertEqual(await page.error(f"models/{other}/rename", {"name": "新名字"}, 409), "target_exists")
        for path in ("", "/update", "/rename", "/cover", "/link"):
            body = {"name": "x", "version_id": 1, "image_id": 1, "ref": "1"}
            gone = f"models/{'0' * 24}{path}"
            await (page.post(gone, body, expect=404) if path else page.get(gone, 404))
        await page.get("models/zzz", 404)

    async def test_files_of_an_offline_drive(self):
        id = self.model("deep/a.safetensors", 1)
        await self.scanned()
        shutil.rmtree(self.root)
        self.assertEqual(await self.page.error(f"models/{id}/update", {"notes": "x"}, 409), "root_offline")
        self.assertFalse(os.path.exists(self.root))
        await self.page.task((await self.page.post("scan", {"category": "loras"}))["task"])
        self.assertEqual(await self.page.error("workflow/send-loras", {"items": [{"id": id}]}, 409), "root_offline")

    async def test_a_window_that_is_out_of_date(self):
        """It knows one model by an old name and shows one that is gone. The others must not wait for a reload."""
        ids = [self.model(f"m{i}.safetensors", i) for i in range(3)]
        await self.scanned()
        page = self.page
        await self.page.delete(ids=ids[2:], permanent=ids[2:])
        renamed = (await page.post(f"models/{ids[1]}/rename", {"name": "new"}))["model"]["id"]
        both = [ids[0], renamed]
        self.assertEqual((await page.post("models/bulk", {"ids": ids, "favorite": True}))["updated"], both)
        self.assertEqual((await page.get("models/ids", category="loras", favorites=1, sort="name", order="asc"))["ids"], both)
        self.assertEqual((await page.post(f"models/{ids[1]}/update", {"notes": "typed"}))["model"]["id"], renamed)
        self.assertEqual((await page.get(f"models/{ids[1]}"))["model"]["notes"], "typed")
        self.assertEqual((await page.post("repair/estimate", {"ids": ids}))["models"], 2)
        self.assertEqual((await page.task((await page.post("updates/check", {"ids": ids}))["task"]))["status"], "done")
        self.assertEqual([item["id"] for item in (await page.post("models/delete-info", {"ids": ids}))["items"]], both)
        self.assertEqual((await page.post("workflow/send-loras", {"items": [{"id": ids[1]}]}))["status"], "no_client")
        task = await page.task((await page.post("models/move", {"ids": ids, "root_index": 0, "folder": "sub"}))["task"])
        self.assertEqual([pair["old_id"] for pair in task["result"]["moved"]], both)
        for path, body in (("models/bulk", {"favorite": True}), ("repair", {}), ("models/delete", {})):
            self.assertEqual(await page.error(path, {**body, "ids": ids[2:]}, 404), "not_found")
        self.assertEqual(await page.error("repair", {"ids": [], "category": "loras"}), "bad_request")

    async def test_notes_that_wait_for_a_move_go_with_the_file(self):
        id = self.model("a.safetensors", 1)
        await self.scanned()
        page, transfer, moving, go = self.page, fileops._transfer, threading.Event(), threading.Event()

        def slow(*args):
            moving.set()
            go.wait(10)
            return transfer(*args)

        with mock.patch.object(fileops, "_transfer", slow):
            task = (await page.post("models/move", {"ids": [id], "root_index": 0, "folder": "other drive"}))["task"]
            await asyncio.to_thread(moving.wait, 10)
            typed = asyncio.create_task(page.post(f"models/{id}/update", {"notes": "typed", "favorite": True}))
            await asyncio.sleep(0.1)
            go.set()
            moved, = (await page.task(task))["result"]["moved"]
        saved = (await typed)["model"]
        self.assertEqual((saved["id"], saved["folder"], saved["notes"], saved["favorite"]), (moved["id"], "other drive", "typed", True))
        self.assertEqual(read_meta(Path(self.root, "other drive", "a.safetensors"))["notes"], "typed")

    async def test_many_models(self):
        ids = [self.model(f"m{i}.safetensors", i, {"tags": ["old"], "creator": "作者", "base_model": "Pony"}) for i in range(3)]
        await self.scanned()
        page = self.page
        Path(self.root, "m2.json").write_text("[]", "utf-8")
        answer = await page.post("models/bulk", {"ids": ids, "add_tags": ["new"], "remove_tags": ["old"], "favorite": True})
        self.assertEqual((sorted(answer["updated"]), answer["errors"][0]["code"]), (sorted(ids[:2]), "sidecar_unreadable"))
        cards = (await page.get("models", category="loras", sort="name", order="asc"))["items"]
        self.assertEqual([(card["tags"], card["favorite"]) for card in cards], [(["new"], True)] * 2 + [(["old"], True)])
        self.assertEqual((await page.post("models/bulk", {"ids": ids, "favorite": False}))["errors"], [])
        os.unlink(os.path.join(self.root, "m2.json"))

        folder = await page.post("folders/create", {"category": "loras", "root_index": 0, "folder": "一/二"})
        self.assertEqual(folder["folder"], "一/二")
        body = {"category": "loras", "root_index": 0, "folder": "一/二"}
        self.assertEqual(await page.error("folders/create", body, 409), "target_exists")
        self.assertEqual(await page.error("folders/create", {**body, "folder": "../x"}), "bad_name")
        self.assertEqual(await page.error("folders/create", {**body, "root_index": 7}), "bad_root")
        self.assertEqual(await page.error("folders/create", {**body, "category": "x"}), "unknown_category")

        task = await page.task((await page.post("models/move", {"ids": ids, "root_index": 0, "folder": "一/二"}))["task"])
        self.assertEqual((task["kind"], task["status"], task["ok"]), ("file_ops", "done", 3))
        self.assertEqual([pair["old_id"] for pair in task["result"]["moved"]], ids)
        moved = [pair["id"] for pair in task["result"]["moved"]]
        self.assertEqual((await page.get("models/ids", category="loras", folder="一", order="asc", sort="name"))["ids"], moved)
        task = await page.task((await page.post("models/move", {"ids": moved[:1], "root_index": 0, "use_template": True}))["task"])
        self.assertTrue(os.path.exists(os.path.join(self.root, "Pony", "m0.safetensors")))  # "new" is no kind
        for bad, code in (({"ids": []}, "bad_request"), ({"ids": moved[1:], "root_index": "0"}, "bad_request"),
                          ({"ids": moved[1:], "root_index": 0, "folder": "../x"}, "bad_name")):
            self.assertEqual(await page.error("models/move", bad), code)

        shown = [moved[2], "0" * 24, moved[1]]
        found = await page.get("models/cards", category="loras", id=shown)
        self.assertEqual(([card["id"] for card in found["items"]], found["unmatched"]), ([moved[2], moved[1]], 3))
        place = {"category": "loras", "folder": "一/二"}
        self.assertEqual(await page.error("folders/remove", place, 409), "folder_not_empty")
        answer = await page.post("folders/rename", {**place, "name": "三"})
        self.assertEqual((answer["folder"], {pair["old_id"] for pair in answer["moved"]}), ("一/三", set(moved[1:])))
        self.assertEqual(await page.error("folders/rename", {**place, "name": "x"}, 404), "not_found")
        found = await page.get("models/cards", category="loras", id=moved[1:])  # another window still has the old ids
        self.assertEqual([card["id"] for card in found["items"]],
                         [pair["id"] for id in moved[1:] for pair in answer["moved"] if pair["old_id"] == id])
        await page.post("folders/create", {"category": "loras", "root_index": 0, "folder": "一/四"})
        await page.post("folders/remove", {"category": "loras", "folder": "一/四"})
        self.assertEqual(await page.error("folders/remove", {"category": "loras", "folder": "一/四"}, 404), "not_found")
        await page.post("models/move", {"ids": ["0" * 24], "root_index": 0}, expect=404)

        task = await page.task((await page.post("scan", {"category": "loras"}))["task"])
        self.assertEqual((task["status"], task["done"]), ("done", 3))
        await page.post(f"tasks/{task['id']}/cancel")
        await page.post("tasks/none/cancel", expect=404)

    async def test_duplicates(self):
        ids = [self.model(f"m{i}.safetensors", seed) for i, seed in enumerate((1, 1, 2))]
        await self.scanned()
        page = self.page
        self.assertEqual((await page.get("duplicates", category="loras"))["groups"], [])
        task = await page.task((await page.post("duplicates/scan", {"category": "loras"}))["task"])
        self.assertEqual(task["result"], {"groups": 1})
        group, = (await page.get("duplicates", category="loras"))["groups"]
        self.assertEqual({item["id"] for item in group["items"]}, set(ids[:2]))
        self.assertEqual(await page.error("duplicates/scan", {}), "bad_request")

        await page.post(f"models/{ids[1]}/update", {"notes": "mine", "favorite": True})
        for keep, code, status in ((5, "bad_request", 400), ("x", "not_found", 404)):
            self.assertEqual(await page.error("models/delete", {"ids": ids[1:2], "keep": keep}, status), code)
        self.assertEqual((await page.delete(ids=ids[1:2], keep=ids[0]))["deleted"], ids[1:2])
        kept = (await page.get(f"models/{ids[0]}"))["model"]
        self.assertEqual((kept["notes"], kept["favorite"]), ("mine", True))

    async def test_the_images_stay_with_the_copy_that_stays(self):
        self.publish()
        row = await self.download()
        path = os.path.join(self.root, "by hand.safetensors")
        shutil.copyfile(self.services.library.find(row["installed_id"]).path, path)
        copy = entry_id(path)
        await self.page.task((await self.page.post("scan", {"category": "loras"}))["task"])
        await self.page.task((await self.page.post("duplicates/scan", {"category": "loras"}))["task"])
        images = self.saved()
        self.assertEqual(len(images), 3)
        answer = await self.page.delete(ids=[row["installed_id"]], keep=copy, examples=[1001])
        self.assertEqual((answer["errors"], answer["kept_examples"], self.saved()), ([], [], images))
        card, = (await self.page.get("models", category="loras"))["items"]
        self.assertEqual((card["id"], card["version_id"], card["examples"]["saved"], bool(card["preview"])), (copy, 1001, 3, True))

    async def test_covers(self):
        images = self.publish(images=2)
        self.mock.add_images(1001, 1, kind="video")
        id = self.model("a.safetensors", 1, {"model_id": 100, "version_id": 1001})
        await self.scanned()
        page = self.page

        async def cover(expect=200, **options):
            return await page.call("POST", f"models/{id}/cover", expect, headers={"X-LMP": "1"}, **options)

        def form(data):
            form = aiohttp.FormData()
            form.add_field("note", "x")
            form.add_field("file", data, filename="c.png")
            return form

        self.assertEqual((await cover(data=form(picture(1))))["model"]["preview"]["type"], "image")
        self.assertTrue(os.path.exists(os.path.join(self.root, "a.preview.webp")))
        self.assertEqual((await cover(400, data=form(b"<svg/>")))["error"], "bad_media")
        no_file = aiohttp.FormData({"a": "b"})
        no_file._is_multipart = True
        self.assertEqual((await cover(400, data=no_file))["error"], "bad_request")
        with mock.patch.object(routes, "MAX_UPLOAD", 1000):
            self.assertEqual((await cover(413, data=form(b"x" * 2000)))["error"], "file_too_large")

        # An example image: from the internet while it is not saved, from the disk afterwards.
        body = {"version_id": 1001, "image_id": images[1].id}
        self.assertEqual((await page.post(f"models/{id}/cover", body))["model"]["preview"]["type"], "image")
        await self.page.finished((await page.post("info/100/save", {"versions": "all"}))["row_id"])
        self.mock.requests.clear()
        video = self.mock.version(1001).images[2].id
        self.assertEqual((await page.post(f"models/{id}/cover", {**body, "image_id": video}))["model"]["preview"]["type"], "video")
        self.assertEqual(self.mock.requests, [])
        self.assertEqual(await page.error(f"models/{id}/cover", {**body, "image_id": 5}, 404), "not_found")
        self.assertEqual(await page.error(f"models/{id}/cover", {**body, "image_id": None}), "bad_request")
        self.assertEqual([name for name in os.listdir(self.env.data_dir) if name.startswith("cover-")], [])
        self.assertEqual(await page.error(f"models/{self.model('b.safetensors')}/cover", body, 404), "not_found")

    async def test_the_level_is_that_of_the_cover(self):
        mild, = self.publish(images=1)
        adult, = self.mock.add_images(1001, 1, nsfw_level=16)
        self.publish(200, 2001, images=2, seed=2)
        page = self.page
        id = (await self.download())["installed_id"]

        async def level():
            return (await page.get(f"models/{id}"))["model"]["nsfw_level"]

        async def repair():
            await page.finished((await page.post("repair", {"ids": [id], "full": True}))["row_id"])

        self.assertEqual(await level(), 1)
        for image, expected in ((adult, 16), (mild, 1), (adult, 16)):
            body = {"version_id": 1001, "image_id": image.id}
            self.assertEqual((await page.post(f"models/{id}/cover", body))["model"]["nsfw_level"], expected)
            await repair()
            self.assertEqual(await level(), expected)
        # The cover of the user stays when the file turns out to be another model, and so does its level.
        await page.post(f"models/{id}/link", {"ref": "https://civitai.com/models/200"})
        self.assertEqual(await level(), 16)

    async def test_the_level_of_a_mild_cover_for_an_adult_model(self):
        self.publish(images=0)
        self.mock.add_images(1001, 2, nsfw_level=16)
        self.mock.add_images(1001, 1, nsfw_level=1)
        self.publish(200, 2001, images=0, seed=2)
        self.mock.add_images(2001, 1, nsfw_level=16)
        self.mock.add_images(2001, 1, nsfw_level=2)
        page = self.page
        id = (await self.download())["installed_id"]  # "hide" is the default: the mildest picture is the cover
        for work in (None, "repair", "link"):
            if work == "repair":
                await page.finished((await page.post("repair", {"ids": [id], "full": True}))["row_id"])
            elif work:
                await page.post(f"models/{id}/link", {"ref": "https://civitai.com/models/200"})
            level = (await page.get(f"models/{id}"))["model"]["nsfw_level"]
            self.assertEqual(level, 2 if work == "link" else 1, work)


class Civitai(Case):
    async def test_browse(self):
        self.publish()
        self.publish(version_id=1002, published_at="2026-05-01T00:00:00.000Z")
        self.publish(200, 2001)
        self.model("water1001.safetensors", 1, {"model_id": 100, "version_id": 1001})
        self.model("water2001.safetensors", 2)
        await self.scanned()
        page = self.page
        enums = await page.get("civitai/enums")
        self.assertEqual({key for key in enums if key != "ok"}, {"base_models", "types", "categories", "sorts", "periods"})

        found = await page.get("civitai/search", type=["LORA", "Checkpoint"], sort="Newest", nothing="x")
        marks = {card["version_id"]: [card[key] for key in ("installed_version", "installed_model", "maybe_installed")]
                 for card in found["items"]}
        self.assertEqual(marks, {1002: [False, True, False], 2001: [False, False, True]})
        found = await page.get("civitai/search", query="civitai.com/models/100?modelVersionId=1001")
        self.assertEqual(found["items"][0]["installed_ids"], [entry_id(os.path.join(self.root, "water1001.safetensors"))])
        await page.get("civitai/search", 400, by="nothing")
        self.mock.fail("/api/v1/models", 503, times=3)
        self.services.client.backoff = 0
        self.assertEqual((await page.get("civitai/search", 502))["error"], "civitai_down")

        self.assertEqual(await page.post("civitai/parse", {"text": "https://civitai.red/api/download/models/1002"}),
                         {"ok": True, "model_id": 100, "version_id": 1002})
        self.assertEqual((await page.post("civitai/parse", {"text": "100"}))["version_id"], None)
        self.assertEqual(await page.error("civitai/parse", {"text": "https://example.com/1"}), "bad_ref")
        self.assertEqual(await page.error("civitai/parse", {"text": "civitai.com/api/download/models/9"}, 404), "not_found")

    async def test_model_window(self):
        self.publish(images=2)
        page = self.page
        online = await page.get("info/100", version=1001)
        self.assertEqual((online["source"], online["stale"], online["favorite"]), ("online", False, False))
        self.assertEqual((online["model"]["versions"][0]["installed"], online["model"]["versions"][0]["examples"]), ([], None))
        images = await page.get("info/100/images/1001")
        self.assertEqual((len(images["images"]), images["images"][0]["saved"], images["state"]), (2, False, None))

        row = await self.download()
        local = await page.get("info/100")
        version = local["model"]["versions"][0]
        self.assertEqual((local["source"], version["installed"][0]["id"], version["examples"]["state"]),
                         ("local", row["installed_id"], "done"))
        self.assertEqual(set(online["model"]["versions"][0]), set(version))
        image = (await page.get("info/100/images/1001"))["images"][0]
        for url in (image["url"], image["thumb_url"]):
            async with page.session.get(f"/api/lmp/{url}") as response:
                self.assertEqual((response.status, response.headers["Cache-Control"]), (200, routes.FOREVER))
                self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
                self.assertIn(response.headers["Content-Type"], ("image/png", "image/webp"))

        # A version that is newer than what is saved, then the model disappears from CivitAI.
        self.publish(version_id=1002, published_at="2026-05-01T00:00:00.000Z")
        self.assertEqual(len((await page.get("info/100"))["model"]["versions"]), 1)
        self.assertEqual(len((await page.get("info/100", version=1002))["model"]["versions"]), 2)
        self.services.client.backoff = 0
        self.mock.fail("/api/v1/models", 503, times=3)
        offline = await page.get("info/100", refresh=1)
        self.assertEqual((offline["source"], offline["stale"]), ("local", True))
        self.assertFalse((await page.get("info/100", refresh=1))["stale"])
        self.mock.remove_model(100)
        gone = await page.get("info/100", refresh=1)
        self.assertTrue(gone["model"]["gone"])
        self.assertFalse(gone["stale"])
        await page.get("info/999", 404)
        await page.get("info/100", 400, version="x")

    async def test_paths_of_example_images(self):
        self.publish(images=1)
        await self.download()
        name, = self.saved()
        Path(self.env.models_dir, "lmp_examples", "100", "1001", "1.png").write_text("<script>", "utf-8")
        session = self.page.session
        for path in ("1.png", f"..%2f1001%2f{name}", "..%5c..%5cinfo.json", "info.json", "%2e%2e/info.json", f"{name}%00", "C:%5cx.png",
                     f"{name}::$DATA", "thumbs", "thumbs/..%2f" + name):
            for base in ("media/1001", "media/1001/thumbs", "media/..", "media/1001%2f..%2f1001", "desc"):
                async with session.get(aiohttp.client.URL(f"/api/lmp/info/100/{base}/{path}", encoded=True)) as response:
                    self.assertEqual(response.status, 404, (base, path))
                    self.assertEqual((await response.json())["error"], "not_found")
        for path in ("info/0x64", "info/-1", "info/" + "9" * 40, "info/100/images/x"):
            await self.page.get(path, 404)

    async def test_link(self):
        self.publish()
        id = self.model("mine.safetensors", 3)
        await self.scanned()
        model = (await self.page.post(f"models/{id}/link", {"ref": "https://civitai.com/models/100"}))["model"]
        self.assertEqual((model["model_id"], model["version_id"], model["preview"]["type"]), (100, 1001, "image"))
        self.assertEqual(await self.page.error(f"models/{id}/link", {"ref": "what"}), "bad_ref")

        async def complete():
            examples = (await self.page.get(f"models/{id}"))["model"]["examples"]
            return examples["state"] == "done" and examples["saved"] == 3

        await until(complete)

    async def test_favorites(self):
        self.publish()
        page = self.page
        info = {"model_id": 100, "name": "水彩", "type": "LORA", "creator": None, "thumb_url": "https://x/y", "nsfw_level": 1}
        on, off = {**info, "favorite": True}, {**info, "favorite": False}
        for _ in range(2):  # the second one comes from a window whose heart is still empty
            self.assertTrue((await page.post("favorites/set", on))["favorite"])
        item, = (await page.get("favorites"))["items"]
        self.assertEqual((item["model_id"], item["installed"], item["preview"]), (100, [], None))
        row = await self.download()
        file = self.model("only a file.safetensors", 2)
        await self.services.library.scan("loras")
        await page.post(f"models/{file}/update", {"favorite": True})
        first, second = (await page.get("favorites"))["items"]
        self.assertEqual((first["model_id"], first["installed"][0]["id"]), (None, file))
        self.assertEqual((second["installed"][0]["id"], second["preview"]["type"]), (row["installed_id"], "image"))
        self.assertFalse((await page.post("favorites/set", off))["favorite"])
        self.assertEqual([item["model_id"] for item in (await page.get("favorites"))["items"]], [None])
        for bad in ({}, info, {**on, "model_id": "100"}, {**on, "name": 5}):
            self.assertEqual(await page.error("favorites/set", bad), "bad_request")

    async def test_a_favorite_has_the_level_of_the_picture_it_shows(self):
        self.publish(version_id=1002, seed=2)
        self.publish(images=0)
        self.mock.add_images(1001, 2, nsfw_level=16)
        page = self.page

        async def shown(model_id):
            item = next(item for item in (await page.get("favorites"))["items"] if item["model_id"] == model_id)
            return bool(item["preview"]), item["nsfw_level"]

        # The heart on the card of the newest version. An older one with other pictures is installed.
        info = {"name": "水彩", "type": "LORA", "thumb_url": "https://x/y", "favorite": True}
        await page.post("favorites/set", {**info, "model_id": 100, "nsfw_level": 1})
        self.assertEqual(await shown(100), (False, 1))
        await self.download()
        self.assertEqual(await shown(100), (True, 16))
        # A file whose level nobody has noted.
        self.model("b.safetensors", 3, {"model_id": 200, "version_id": 2001}, cover=True)
        await self.services.library.scan("loras")
        await page.post("favorites/set", {**info, "model_id": 200, "nsfw_level": 8})
        self.assertEqual(await shown(200), (True, 8))


class Downloads(Case):
    async def test_add_choose_and_resolve(self):
        self.publish()
        second = self.mock.add_file(1001, "water fp16.safetensors", data=content(5), fp="fp16")
        page = self.page
        item = {"model_id": 100, "version_id": 1001}
        answer = await page.post("downloads/add", {"items": [item]})
        self.assertEqual((answer["added"], len(answer["choose"][0]["files"])), ([], 2))
        plan = await page.post("downloads/resolve", {"ref": "civitai.com/api/download/models/1001"})
        self.assertEqual([plan[key] for key in ("model_id", "version_id", "category", "root_index", "folder")],
                         [100, 1001, "loras", 0, "SDXL 1.0/style"])
        plan = await page.post("downloads/resolve", {**item, "file_id": second.id, "category": "checkpoints"})
        self.assertEqual((plan["file_id"], plan["category"], plan["roots"][0]["path"]),
                         (second.id, "checkpoints", self.env.roots("checkpoints")[0]))
        answer = await page.post("downloads/add", {"items": [{**item, "file_id": second.id}], "category": "loras",
                                                   "root_index": 0, "folder": "手選"})
        row = await page.finished(answer["added"][0]["id"])
        self.assertEqual((row["folder"], row["file_name"]), ("手選", "water fp16.safetensors"))
        self.assertFalse(any(key.startswith("_") for key in row))
        rev = (await page.get("downloads"))["rev"]
        self.assertIsNone((await page.get("downloads", rev=rev))["rows"])
        self.assertIsNotNone((await page.get("downloads", rev="null"))["rows"])
        self.assertEqual((await page.post("downloads/add", {"items": [{**item, "file_id": second.id}]}))["skipped"][0]["code"], "installed")

        # The row leads to the model also after a new name.
        renamed = (await page.post(f"models/{row['installed_id']}/rename", {"name": "z"}))["model"]
        self.assertEqual((await page.row(row["id"]))["installed_id"], renamed["id"])
        await page.post("downloads/clear-done")
        self.assertEqual((await page.get("downloads"))["rows"], [])

        for bad in ({}, {"items": []}, {"items": [5]}, {"items": [{"model_id": "100"}]}, {"items": [item], "folder": 5},
                    {"items": [{**item, "version_id": True}]}, {"items": [{**item, "confirm_unsafe": "yes"}]}):
            self.assertEqual(await page.error("downloads/add", bad), "bad_request")
        target = {"items": [{**item, "file_id": self.mock.version(1001).files[0].id}]}
        self.assertEqual(await page.error("downloads/add", {**target, "folder": "../x"}), "bad_name")
        self.assertEqual(await page.error("downloads/add", {**target, "category": "x"}), "bad_category")
        self.assertEqual(await page.error("downloads/add", {**target, "root_index": 9}), "bad_root")
        self.assertEqual(await page.error("downloads/resolve", {}), "bad_request")
        self.assertEqual(await page.error("downloads/resolve", {"ref": "x"}), "bad_ref")

    async def test_attention_retry_and_cancel(self):
        self.publish()
        page = self.page
        self.mock.api_key = KEY
        self.mock.login_required.add(1001)
        id = (await page.post("downloads/add", {"items": [{"model_id": 100}]}))["added"][0]["id"]
        row = await page.finished(id, "attention")
        self.assertEqual(row["error"]["code"], "key_needed")
        self.assertEqual((await page.get("downloads"))["totals"]["attention"], 1)
        await page.post("settings", {"patch": {"civitai_api_key": KEY}})
        await page.post("downloads/retry-all")
        await page.finished(id)
        await page.post(f"downloads/{id}/retry")
        await page.post(f"downloads/{id}/cancel")
        self.assertIsNone(await page.row(id))
        await page.post(f"downloads/{id}/cancel", expect=404)
        await page.post("downloads/nope/retry", expect=404)

        self.publish(version_id=1002, seed=2)
        self.mock.speed = 100_000
        await page.post("downloads/add", {"items": [{"model_id": 100, "version_id": 1002}]})
        await page.post("downloads/cancel-all")
        self.assertEqual([row["status"] for row in (await page.get("downloads"))["rows"]], [])
        self.assertEqual([name for _, _, names in os.walk(self.root) for name in names if "1002" in name], [])

    async def test_other_windows_learn_how_adult_pictures_are_shown(self):
        page = self.page
        before = await page.get("downloads")
        self.assertEqual(before["nsfw_mode"], "hide")
        await page.post("settings", {"patch": {"nsfw_mode": "blur"}})
        after = await page.get("downloads", rev=before["rev"])
        self.assertEqual((after["rows"], after["nsfw_mode"]), (None, "blur"))

    async def test_save_without_a_model_and_storage(self):
        self.publish(images=2)
        self.publish(200, 2001, images=1)
        page = self.page
        await page.finished((await page.post("info/100/save", {"versions": [1001]}))["row_id"])
        await self.download(200, 2001)
        self.assertEqual(await page.error("info/100/save", {"versions": []}), "bad_request")
        self.assertEqual(await page.error("info/100/save", {"versions": [7]}, 404), "not_found")
        usage = await page.get("storage")
        self.assertEqual((usage["versions"], usage["orphans"], usage["blocked"]), (2, [], None))

        # A model file deleted by hand leaves its images over; what was saved on purpose never counts.
        for folder, _, names in os.walk(self.root):
            for name in names:
                os.unlink(os.path.join(folder, name))
        usage = await page.get("storage")
        self.assertEqual([(item["model_id"], item["version_id"]) for item in usage["orphans"]], [(200, 2001)])
        gone = []

        async def to_trash(paths):
            gone.extend(paths)
            for path in paths:
                shutil.rmtree(path)

        everything = {"versions": [{"model_id": 200, "version_id": 2001}, {"model_id": 100, "version_id": 1001}]}
        self.env._roots["vae"] = [os.path.join(self.env.data_dir, "no drive", "vae")]
        self.assertEqual((await page.get("storage"))["blocked"]["code"], "root_offline")
        self.assertEqual(await page.error("storage/cleanup", everything, 409), "root_offline")
        self.env._roots["vae"] = []
        with mock.patch.object(trash, "to_trash", side_effect=LmpError("trash_failed")):
            self.assertEqual(await page.error("storage/cleanup", everything, 409), "trash_failed")
        with mock.patch.object(trash, "to_trash", to_trash):
            self.assertEqual((await page.post("storage/cleanup", everything))["deleted"], [2001])
            self.assertEqual((len(gone), self.saved(200, 2001), len(self.saved())), (1, [], 2))
            await page.post("info/100/delete-local", {"version_id": 1001})
        self.assertEqual(self.saved(), [])
        self.assertEqual(await page.error("storage/cleanup", {}), "bad_request")
        self.assertEqual(await page.error("info/100/delete-local", {}), "bad_request")

    async def test_clean_up_leaves_what_is_wanted_again(self):
        for number in range(1, 5):
            self.publish(100 * number, 1000 * number, images=1, seed=number)
            await self.page.finished((await self.page.post(f"info/{100 * number}/save", {"versions": "all"}))["row_id"])
        path = Path(self.env.models_dir, "lmp_examples")
        for info in path.glob("*/info.json"):  # as if their models had been deleted
            info.write_text(info.read_text("utf-8").replace('"saved_by": "user"', '"saved_by": "download"'), "utf-8")
        gone = []

        async def to_trash(paths):
            gone.append(Path(paths[0]).name)
            if len(gone) == 1:  # it takes long, and in the meantime
                await self.page.post("favorites/set", {"model_id": 200, "name": "", "type": "LORA", "nsfw_level": 1, "favorite": True})
                self.model("new.safetensors", 3, {"model_id": 300, "version_id": 3000})
                await self.services.library.scan("loras")
                raise PermissionError("in use")
            shutil.rmtree(paths[0])

        everything = [{key: item[key] for key in ("model_id", "version_id")} for item in (await self.page.get("storage"))["orphans"]]
        self.assertEqual(len(everything), 4)
        with mock.patch.object(trash, "to_trash", to_trash), self.assertLogs("lora_manager_plus", "WARNING"):
            answer = await self.page.post("storage/cleanup", {"versions": everything})
        self.assertEqual((gone, answer["deleted"]), (["1000", "4000"], [4000]))
        self.assertEqual([(error["version_id"], error["code"]) for error in answer["errors"]], [(1000, "file_error")])

    async def test_images_that_nobody_knows_about_are_not_preselected(self):
        self.publish()
        ids = [(await self.download())["installed_id"]]
        info = Path(self.env.models_dir, "lmp_examples", "100", "info.json")
        text = info.read_text("utf-8")
        for change, preselected in ((text, True), (text.replace('"saved_by": "download"', '"saved_by": null'), False), ("{", False)):
            info.write_text(change, "utf-8")
            examples_, = (await self.page.post("models/delete-info", {"ids": ids}))["examples"]
            self.assertEqual((examples_["count"], examples_["default"]), (3, preselected))

    async def test_a_surprise_with_some_images_does_not_stop_the_deletion(self):
        ids = []
        for number in (1, 2):
            self.publish(100 * number, 1000 * number, images=1, seed=number)
            ids.append((await self.download(100 * number, 1000 * number))["installed_id"])
        real = self.services.examples.delete_version

        async def broken(model_id, *args):
            if model_id == 100:
                raise RuntimeError("a bug")
            await real(model_id, *args)

        with mock.patch.object(self.services.examples, "delete_version", broken), \
                self.assertLogs("lora_manager_plus", "ERROR"):
            answer = await self.page.delete(ids=ids, permanent=ids, examples=[1000, 2000])
        self.assertEqual((answer["deleted"], answer["errors"]), (ids, []))
        self.assertEqual([(item["version_id"], item["code"]) for item in answer["kept_examples"]], [(1000, "internal")])
        self.assertEqual((len(self.saved(100, 1000)), self.saved(200, 2000)), (1, []))

    async def test_a_move_that_the_end_of_the_program_cut_off(self):
        id = self.model("a.safetensors", 1, {"model_name": "Title"}, cover=True)
        await self.scanned()
        library, stem = self.services.library, os.path.join(self.root, "a")
        await library.begin_moves({stem + "2.safetensors": library.get(id)})
        os.rename(stem + ".safetensors", stem + "2.safetensors")
        await self.services.close()
        await self.scanned()
        card, = (await self.page.get("models", category="loras"))["items"]
        self.assertEqual((card["file_name"], card["title"], card["preview"]["type"]), ("a2.safetensors", "Title", "image"))

    async def test_a_row_leads_to_a_model_that_civitai_does_not_know(self):
        id = self.model("a.safetensors", 1)
        await self.scanned()
        row = (await self.page.post("repair", {"ids": [id]}))["row_id"]
        await self.page.finished(row)
        renamed = (await self.page.post(f"models/{id}/rename", {"name": "b"}))["model"]
        self.assertEqual((await self.page.row(row))["installed_id"], renamed["id"])

    async def test_one_odd_model_does_not_stop_the_search_for_updates(self):
        for number in range(1, 4):
            self.model(f"{number}.safetensors", number, {"model_id": number, "version_id": 10 * number})
            self.publish(number, 10 * number)
            self.publish(number, 10 * number + 1, published_at="2026-05-01T00:00:00.000Z")
        await self.scanned()
        self.mock.fail("^/api/v1/models/2", 400, times=None)
        client = self.services.client
        listed = client.models_by_ids

        async def odd(ids):
            models = [model for model in await listed(ids) if model["id"] != 2]
            next(model for model in models if model["id"] == 1)["modelVersions"][0].pop("baseModel")
            return models

        with mock.patch.object(client, "models_by_ids", odd), self.assertLogs("lora_manager_plus", "ERROR"):
            task = await self.page.task((await self.page.post("updates/check", {"category": "loras"}))["task"])
        self.assertEqual([task[key] for key in ("status", "total", "done", "ok", "failed", "result")],
                         ["done", 3, 3, 1, 2, {"updates": 1}])
        self.assertEqual({error["name"]: error["code"] for error in task["errors"]},
                         {"1.safetensors": "internal", "2.safetensors": "bad_response"})

    async def test_updates(self):
        self.publish()
        await self.download()
        self.publish(version_id=1002, published_at="2026-05-01T00:00:00.000Z")
        page = self.page
        task = await page.task((await page.post("updates/check", {"category": "loras"}))["task"])
        self.assertEqual((task["status"], task["result"]), ("done", {"updates": 1}))
        card, = (await page.get("models", category="loras", updates=1))["items"]
        self.assertEqual(card["update"], {"version_id": 1002, "version_name": "v1"})
        self.assertEqual(await page.error("updates/check", {}), "bad_request")
        self.assertEqual(await page.error("updates/check", {"ids": ["x"]}, 404), "not_found")


class Workflow(Case):
    async def tab(self, *answers):
        """A ComfyUI tab that answers each message with the next of `answers`."""
        for answer in answers:
            await until(lambda: asyncio.sleep(0, bool(self.env.sent)))
            event, data, sid = self.env.sent.pop(0)
            self.assertEqual(sid, "tab")
            self.seen.append((event, data))
            await self.page.post("workflow/ack", {"request_id": data["request_id"], **answer})

    async def test_send(self):
        page, self.seen = self.page, []
        id = self.model("A/a.safetensors", 1, {"model_name": "Title"})
        self.model("B/a.safetensors", 2)
        plain = self.model("plain.safetensors", 3, {"lmp": {"strength_model": 0.5}})
        vae = self.model("v.safetensors", 3, category="vae")
        await self.scanned()
        await self.scanned("vae")
        body = {"items": [{"id": id, "strength_model": 0.8, "strength_clip": None}, {"id": plain}], "mode": "append"}
        self.assertEqual((await page.post("workflow/send-loras", body))["status"], "no_client")
        self.assertEqual(await page.error("workflow/active", {}), "bad_request")
        self.env.client_ids = ["tab"]
        self.assertEqual((await page.post("workflow/active", {"client_id": "tab"}))["messages"], [])
        self.assertTrue((await page.get("config"))["comfy_open"])

        done = {"status": "done", "code": "loras_added", "params": {"count": 2}}
        answer, _ = await asyncio.gather(page.post("workflow/send-loras", {**body, "node_id": "12"}), self.tab(done))
        self.assertEqual(answer, {"ok": True, **done, "candidates": []})
        event, data = self.seen.pop()
        self.assertEqual((event, data["mode"], data["node_id"]), ("lmp.loras", "append", "12"))
        self.assertEqual(data["entries"], [
            {"name": "A/a", "strength_model": 0.8, "strength_clip": 0.8, "title": "Title"},
            {"name": "plain", "strength_model": 0.5, "strength_clip": 0.5, "title": "plain"}])

        prompt = {"prompt": "p", "negative_prompt": "n", "params": {"seed": 5, "steps": None}, "lora_ids": [plain]}
        applied = {"status": "done", "code": "prompt_applied", "params": {"set": ["prompt"]}}
        answer, _ = await asyncio.gather(page.post("workflow/send-prompt", prompt), self.tab(applied, done))
        self.assertEqual((answer["code"], answer["loras"]["code"]), ("prompt_applied", "loras_added"))
        self.assertEqual([event for event, _ in self.seen], ["lmp.prompt", "lmp.loras"])
        nothing = {"status": "failed", "code": "no_prompt_target"}
        answer, _ = await asyncio.gather(page.post("workflow/send-prompt", prompt), self.tab(nothing))
        self.assertEqual((answer["status"], answer["loras"]), ("failed", None))

        with mock.patch.object(workflow, "ACK_TIMEOUT", 0.01):
            self.assertEqual((await page.post("workflow/send-loras", body))["status"], "waiting")
            answer = await page.post("workflow/send-prompt", prompt)
        self.assertEqual((answer["status"], answer["loras"]["status"]), ("waiting", "waiting"))
        messages = (await page.post("workflow/active", {"client_id": "tab"}))["messages"]
        self.assertEqual([(message["event"], len(message["data"].get("entries", ()))) for message in messages],
                         [("lmp.loras", 2), ("lmp.prompt", 0), ("lmp.loras", 1)])
        late = await page.post("workflow/ack", {"request_id": messages[0]["data"]["request_id"], **done})
        self.assertEqual(late, {"ok": True, "in_time": False})

        for bad, code, status in (({"items": []}, "bad_request", 400), ({**body, "mode": "x"}, "bad_request", 400),
                                  ({**body, "node_id": []}, "bad_request", 400), ({"items": [{"id": vae}]}, "bad_category", 400),
                                  ({"items": [{"id": "x"}]}, "not_found", 404)):
            self.assertEqual(await page.error("workflow/send-loras", bad, status), code)
        self.assertEqual(await page.error("workflow/send-prompt", {**prompt, "params": []}), "bad_request")


    async def test_made_up_tabs_do_not_push_the_real_one_out(self):
        self.env.client_ids, self.seen = ["tab"], []
        id = self.model("a.safetensors", 1)
        await self.scanned()
        await self.page.post("workflow/active", {"client_id": "tab"})
        for number in range(workflow.MAX_CLIENTS + 1):
            await self.page.post("workflow/active", {"client_id": str(number)})
        done = {"status": "done", "code": "loras_added", "params": {}}
        answer, _ = await asyncio.gather(
            self.page.post("workflow/send-loras", {"items": [{"id": id}], "mode": "append"}), self.tab(done))
        self.assertEqual(answer["status"], "done")


class EndToEnd(Case):
    async def test_from_search_to_delete_and_back(self):
        self.publish(images=20)
        self.mock.add_images(1001, 3, listed=False)  # the author posted more than CivitAI lists
        page = self.page
        self.assertEqual(await page.error("settings", {"patch": {"all_examples": "yes"}}), "bad_setting")
        await page.post("settings", {"patch": {"all_examples": True}})
        card, = (await page.get("civitai/search", query="水彩"))["items"]
        self.assertFalse(card["installed_version"])
        added = await page.post("downloads/add", {"items": [{"model_id": card["model_id"], "version_id": card["version_id"]}]})
        row = await page.finished(added["added"][0]["id"])

        folder = Path(self.root, "SDXL 1.0", "style")
        model = folder / "water1001.safetensors"
        self.assertEqual(model.read_bytes(), content(1))
        self.assertEqual({path.name for path in folder.iterdir()},
                         {"water1001.safetensors", "water1001.json", "water1001.preview.webp"})
        meta = read_meta(str(model))
        self.assertEqual((meta["model_id"], meta["version_id"], meta["trained_words"]), (100, 1001, ["wash"]))
        self.assertEqual(len(self.saved()), 23)
        shown = (await page.get("models", category="loras"))["items"][0]
        self.assertEqual((shown["id"], shown["examples"]["state"], shown["examples"]["saved"]), (row["installed_id"], "done", 23))
        card, = (await page.get("civitai/search", query="水彩"))["items"]
        self.assertEqual((card["installed_version"], card["row_id"]), (True, None))

        # A second file of the same version keeps the images alive.
        copy = Path(self.root, "copy.safetensors")
        copy.write_bytes(content(9))
        shutil.copy(folder / "water1001.json", self.root + "/copy.json")
        await self.services.library.scan("loras")
        ids = [row["installed_id"]]
        info = await page.post("models/delete-info", {"ids": ids})
        self.assertEqual((info["examples"], len(info["items"][0]["files"])), ([], 3))
        info = await page.post("models/delete-info", {"ids": ids + [entry_id(str(copy))]})
        self.assertEqual([(e["version_id"], e["count"], e["default"]) for e in info["examples"]], [(1001, 23, True)])
        copy.unlink()
        Path(self.root, "copy.json").unlink()
        await self.services.library.scan("loras")

        # The model cannot be deleted: nothing else happens either.
        with mock.patch("lmp.fileops._delete_files", side_effect=LmpError("file_in_use", status=409)):
            answer = await page.delete(ids=ids, permanent=ids, examples=[1001])
        self.assertEqual((answer["deleted"], answer["errors"][0]["code"], len(self.saved())), ([], "file_in_use", 23))
        with mock.patch.object(examples.shutil, "rmtree", side_effect=PermissionError()), \
                self.assertLogs("lora_manager_plus", "WARNING"):
            answer = await page.delete(ids=ids, permanent=ids, examples=[1001, 55])
        self.assertEqual((answer["deleted"], answer["kept_examples"]),
                         (ids, [{"version_id": 1001, "name": "水彩 LoRA v1", "code": "file_error",
                                 "params": {"name": "水彩 LoRA v1"}}]))
        self.assertEqual(len((await page.get("storage"))["orphans"]), 1)

        # The same file, copied into the folder by hand.
        (folder / "by hand.safetensors").write_bytes(content(1))
        await self.services.library.scan("loras")
        listed = await page.get("models", category="loras")
        self.assertEqual((listed["unmatched"], listed["items"][0]["model_id"]), (1, None))
        id = listed["items"][0]["id"]
        estimate = await page.post("repair/estimate", {"category": "loras"})
        self.assertEqual((estimate["models"], estimate["free"]), (1, 100 * GB))
        self.assertGreater(estimate["bytes_per_model"], 0)
        await page.finished((await page.post("repair", {"category": "loras"}))["row_id"])
        card, = (await page.get("models", category="loras"))["items"]
        self.assertEqual((card["version_id"], card["examples"]["state"], card["preview"]["type"]), (1001, "done", "image"))
        answer = await page.delete(ids=[id], permanent=[id], examples=[1001])
        self.assertEqual((answer["errors"], answer["kept_examples"], self.saved()), ([], [], []))
        self.assertEqual(list(folder.iterdir()), [])
        self.assertEqual((await page.get("info/100"))["source"], "local")  # texts and prompts stay

        id = self.model("z.safetensors")
        await self.services.library.scan("loras")
        for bad in ({}, {"ids": [id], "permanent": True}, {"ids": [id], "examples": ["1001"]}):
            self.assertEqual(await page.error("models/delete", bad), "bad_request")
        self.assertEqual(await page.error("repair", {}), "bad_request")

    async def test_killed_twice(self):
        """The process ends without any clean-up: in the middle of the file, then in the middle of the images."""
        images = self.publish(images=6)
        self.mock.speed = 600_000
        for image in images[3:]:
            self.mock.fail(image.uuid + "/original", 503, times=None)
        async with aiohttp.ClientSession() as session:
            child, page = await self.child(session)
            try:
                id = (await page.post("downloads/add", {"items": [{"model_id": 100}]}))["added"][0]["id"]
                await until(lambda: self.received(page, id))
            finally:
                await self.kill(child)
            self.mock.speed = 0

            child, page = await self.child(session)
            try:
                await until(lambda: page.row(id))  # Windows needs a moment to release the locks of the dead program

                async def half_of_the_images():
                    row = await page.row(id)
                    return row["phase"] == "examples" and row["examples"]["saved"] == 3

                await until(half_of_the_images)
            finally:
                await self.kill(child)
        self.mock.clear_faults()
        await until(lambda: self.page.row(id))
        row = await self.page.finished(id)
        await self.scanned()
        card, = (await self.page.get("models", category="loras"))["items"]
        self.assertEqual((row["installed_id"], card["examples"]["saved"], len(self.saved())), (card["id"], 6, 6))
        ranges = [request.headers.get("Range") for request in self.mock.requests if request.path.startswith("/signed/")]
        self.assertEqual((ranges[0], len(ranges)), (None, 2))
        self.assertRegex(ranges[1], r"bytes=\d+-")

    async def received(self, page, id):
        return (await page.row(id))["received"] > 200_000

    async def child(self, session):
        process = await asyncio.to_thread(subprocess.Popen, [
            sys.executable, __file__, "--child", self.env._base, self.mock.url, self.mock.cdn_url], stdout=subprocess.PIPE)
        port = await asyncio.to_thread(process.stdout.readline)
        return process, Page(session, f"http://127.0.0.1:{int(port)}")

    async def kill(self, child):
        child.kill()
        await asyncio.to_thread(child.wait)
        child.stdout.close()


async def child(base, url, media):
    """The program that test_killed_twice kills."""
    services = Services(helpers.FakeEnv(base), base_url=url, media_hosts=[media])
    server = TestServer(helpers.comfy_app(services))
    await server.start_server()
    services.start_soon()
    print(server.port, flush=True)
    await asyncio.sleep(60)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        downloader.BLOCK, downloader.RESERVE, examples.MIN_FREE = 64 * 1024, 0, 0
        examples.RETRY_WAIT, civitai.CACHE_SECONDS = 30, 0
        asyncio.run(child(*sys.argv[2:]))
    else:
        unittest.main()
