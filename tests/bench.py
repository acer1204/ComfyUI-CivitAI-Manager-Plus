"""Measures the table "Budgets" of the design: value, target, pass or FAIL.

    python tests/bench.py

Needs about two minutes and 500 MB in the temp folder. Nothing else should be running.
"""

import asyncio
import gc
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from random import Random

import helpers
from aiohttp.test_utils import TestClient, TestServer
from mock_civitai import MockCivitai

from lmp import downloader, routes, sidecar
from lmp.services import Services

BASES = ("SDXL 1.0", "Illustrious", "Pony", "Flux.1 D", "SD 1.5", "Qwen", "Wan Video", "ZImageTurbo")
results = []


def report(what, value, target, unit, digits=0):
    ok = value <= target
    results.append(ok)
    print(f"{'pass' if ok else 'FAIL'}  {what}: {value:.{digits}f} {unit} (target {target} {unit})", flush=True)


def note(what, text):
    print(f"  --  {what}: {text}", flush=True)


def fill(env, count):
    """`count` LoRAs with data like that of real ones, the 100 newest with a full-size picture."""
    from PIL import Image

    root = env.roots("loras")[0]
    pictures = []
    for i in range(10):
        # Coarse and fine noise together compress like a detailed drawing.
        image = Image.merge("RGB", [Image.effect_noise((26, 38), 90).resize((832, 1216), Image.BICUBIC) for _ in range(3)])
        path = os.path.join(env.data_dir, f"picture {i}.jpg")
        Image.blend(image, Image.effect_noise(image.size, 40).convert("RGB"), 0.25).save(path, quality=95)
        pictures.append(path)
    with open(os.path.join(env.data_dir, "small.webp"), "wb") as f:
        f.write(b"RIFF\0\0\0\0WEBPVP8 " + b"x" * 100)

    def one(i):
        rng = Random(i)
        folder = os.path.join(root, BASES[i % 8], f"作者 {i % 200}")
        path = helpers.make_model(os.path.join(folder, f"Detailed style model {i:05} 水彩 v1.safetensors"), seed=i)
        stem = os.path.splitext(path)[0]
        date = 1_300_000_000 + i * 400_000_000 // count
        os.utime(path, (date, date))
        if i % 10:
            sidecar.write_civitai_meta(path, {
                "model_id": i // 2 + 1, "version_id": i + 1, "model_name": f"Detailed style model {i // 2} 水彩風格 [SDXL]",
                "version_name": "v1.0", "base_model": BASES[i % 8], "creator": f"作者 {i % 200}", "content_type": "LORA",
                "tags": ["style", *(f"tag {rng.randrange(900)}" for _ in range(7))], "sha256": f"{rng.getrandbits(256):064x}",
                "trained_words": [f"trigger word {i}", "masterpiece style", "detailed background"], "nsfw_level": 1,
                "published_at": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(date))})
        if i >= count - 112:
            shutil.copyfile(pictures[i % 10], stem + ".preview.jpg")
        else:
            shutil.copyfile(os.path.join(env.data_dir, "small.webp"), stem + ".preview.webp")

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(one, range(count)))


class Browser:
    """One client of the real HTTP interface."""

    def __init__(self, services):
        self.services = services
        self._client = TestClient(TestServer(helpers.comfy_app(services)), auto_decompress=False)

    async def __aenter__(self):
        await self._client.start_server()
        return self

    async def __aexit__(self, *_):
        await self._client.close()
        await self.services.close()

    async def raw(self, path):
        """(milliseconds, bytes on the line)"""
        start = time.perf_counter()
        async with self._client.get(path, headers={"Accept-Encoding": "gzip, deflate"}) as response:
            body = await response.read()
            assert response.status == 200, (path, response.status)
        return (time.perf_counter() - start) * 1000, body

    async def json(self, path):
        async with self._client.get(f"/api/lmp/{path}", headers={"Accept-Encoding": "identity"}) as response:
            return json.loads(await response.read())

    async def post(self, path, body):
        headers = {"X-LMP": "1", "Accept-Encoding": "identity"}
        async with self._client.post(f"/api/lmp/{path}", json=body, headers=headers) as response:
            return json.loads(await response.read())


# ---------------------------------------------------------------- the parts

def start_cost(base):
    """Import and on_startup in a new Python that has loaded what ComfyUI loads itself."""
    environment = {**os.environ, "PYTHONPYCACHEPREFIX": os.path.join(base, "pycache")}
    environment.pop("PYTHONDONTWRITEBYTECODE", None)
    times = [float(subprocess.run([sys.executable, __file__, "--start-cost", base], env=environment, check=True,
                                  stdout=subprocess.PIPE).stdout) for _ in range(6)][1:]
    report("added to the start of ComfyUI (import and on_startup)", statistics.median(times), 100, "ms")


def measure_start(base):
    import concurrent.futures.thread  # noqa: F401
    import ctypes  # noqa: F401
    import sqlite3  # noqa: F401

    import aiohttp.web  # noqa: F401
    import PIL.Image  # noqa: F401
    import test_package

    for name in [name for name in sys.modules if name.partition(".")[0] == "lmp"]:
        del sys.modules[name]
    server, modules = test_package.stand_ins(base)
    sys.modules.update(modules)

    async def startup():
        for handler in server.app.on_startup:
            if handler.__name__ == "start":
                await handler(server.app)

    start = time.perf_counter()
    test_package.load_package()
    loaded = time.perf_counter() - start
    loop = asyncio.new_event_loop()
    start = time.perf_counter()
    loop.run_until_complete(startup())
    print((loaded + time.perf_counter() - start) * 1000, flush=True)
    os._exit(0)  # the start that goes on in the background is not measured here


async def library_3000(env):
    async with Browser(Services(env)) as browser:
        start, first = time.perf_counter(), None
        while True:
            listed = await browser.json("models?category=loras")
            first = first or (listed["total"] and time.perf_counter() - start)
            if not listed["scanning"]:
                break
            await asyncio.sleep(0.05)
        report("first scan ever, 3,000 models", time.perf_counter() - start, 10, "s", 1)
        report("  its first cards", first, 10, "s", 1)

    async with Browser(Services(env)) as browser:
        start = time.perf_counter()
        _, html = await browser.raw("/loras-plus")
        files = re.findall(r'(?:src|href)="loras-plus/static/v\w+/([^"]+)"', html.decode())
        await asyncio.gather(browser.raw("/api/lmp/config"), *(
            browser.raw(f"/loras-plus/static/{file}") for file in files if (routes.WEB / file).exists()))
        cards = (await browser.json("models?category=loras&page_size=100"))["items"]
        await browser.raw(f"/api/lmp/{cards[0]['preview']['url']}")
        report("everything for the first card with its cover, 3,000 models, new process (without drawing)",
               time.perf_counter() - start, 1, "s", 2)

        start = time.perf_counter()
        covers = await asyncio.gather(*(browser.raw(f"/api/lmp/{card['preview']['url']}") for card in cards))
        note("all 100 covers made for the first time", f"{time.perf_counter() - start:.1f} s")
        sizes = [len(body) for _, body in covers]
        assert min(sizes) > 1000
        _, page = await browser.raw("/api/lmp/models?category=loras&page_size=100")
        report("JSON of 100 cards, compressed", len(page) / 1000, 40, "KB", 1)
        report("covers of 100 cards", sum(sizes) / 1e6, 10, "MB", 1)
        report("  the largest one", max(sizes) / 1000, 200, "KB")


async def library_10000(env):
    longest = {}
    gc.collect()  # the garbage of the parts before is not what stops the loop here
    async with Browser(Services(env)) as browser:
        async with helpers.LoopWatch() as watch:
            await browser.json("models?category=loras")
            library = browser.services.library
            await library.scan("loras")
        longest["first scan"] = watch.longest
        async with helpers.LoopWatch() as watch:
            await library.scan("loras")
        longest["rescan"] = watch.longest
        start = time.perf_counter()
        await library.scan("loras")
        report("rescan with nothing changed, 10,000 models", time.perf_counter() - start, 1, "s", 2)

    del library, browser
    gc.collect()
    async with Browser(Services(env)) as browser:
        async with helpers.LoopWatch() as watch:
            await browser.services.ready()
        longest["start with an index"] = watch.longest
        times = []
        async with helpers.LoopWatch() as watch:
            for query in ("", "search=style 77 trigger", "tag=style&base_model=Pony&sort=name&order=asc", "missing_info=1",
                          "tag=style&tag=tag 5&tag_mode=any&sort=size", "outdated=1&search=水彩", "folder=Pony&page=5"):
                for _ in range(3):
                    times.append((await browser.raw(f"/api/lmp/models?category=loras&page_size=100&{query}"))[0])
        longest["lists"] = watch.longest
        report("slowest GET /models with search, filters and sort, 10,000 models", max(times), 100, "ms")
        async with helpers.LoopWatch() as watch:
            await browser.raw("/api/lmp/facets?category=loras")
            await browser.raw("/api/lmp/folders?category=loras")
        longest["facets and folders"] = watch.longest
        answers = [await browser.raw(f"/api/lmp/models?category=loras&page_size=50&search={text}")
                   for text in ("s", "st", "sty", "style", "style 1", "水彩")]
        report("picker answer while typing", max(ms for ms, _ in answers), 200, "ms")
        report("  its size, compressed", max(len(body) for _, body in answers) / 1000, 15, "KB", 1)
        note("longest stops of the event loop", ", ".join(f"{name} {ms:.0f} ms" for name, ms in longest.items()))
        report("longest stop of the event loop, 10,000 models", max(longest.values()), 100, "ms")


async def index_memory(env, count, target):
    gc.collect()
    tracemalloc.start()
    try:
        async with Browser(Services(env)) as browser:
            await browser.services.ready()
            gc.collect()
            assert len(browser.services.library.entries("loras")) == count
            report(f"memory of the index, {count:,} models", tracemalloc.get_traced_memory()[0] / 1e6, target, "MB")
    finally:
        tracemalloc.stop()


async def downloads(base):
    mock = await MockCivitai().start()
    env = helpers.FakeEnv(base)
    async with Browser(Services(env, base_url=mock.url, media_hosts=mock.media_hosts)) as browser:
        for model_id, images in ((1, 10), (2, 35)):
            mock.add_model(model_id, f"Model {model_id}")
            mock.add_version(model_id, model_id * 10)
            mock.add_file(model_id * 10, f"{model_id}.safetensors", data=Random(model_id).randbytes(1_200_000))
            mock.add_images(model_id * 10, min(images, 20))
            mock.add_images(model_id * 10, images - min(images, 20), listed=False)
            mock.requests.clear()
            id = (await browser.post("downloads/add", {"items": [{"model_id": model_id}]}))["added"][0]["id"]
            while not (row := await finished(browser, id)):
                await asyncio.sleep(0.05)
            assert row["examples"]["saved"] == images
            report(f"CivitAI requests for the list of {images} example images", mock.count("^/api/v1/images"),
                   0 if images <= 10 else 2, "extra")

        mock.speed = 60_000
        await browser.post("settings", {"patch": {"max_concurrent": 5}})
        for model_id in range(11, 16):
            mock.add_model(model_id, f"水彩風格 {model_id}")
            mock.add_version(model_id, model_id * 10)
            mock.add_file(model_id * 10, f"file {model_id}.safetensors", data=Random(model_id).randbytes(1_200_000))
        await browser.post("downloads/add", {"items": [{"model_id": model_id} for model_id in range(11, 16)]})
        while True:
            rev = (await browser.json("downloads"))["rev"]
            _, body = await browser.raw(f"/api/lmp/downloads?rev={rev}")
            answer = json.loads(body)
            if answer["rows"] is None and len([row for row in answer["active"] if row["received"]]) == 5:
                break
            await asyncio.sleep(0.05)
        report("progress answer with 5 active rows", len(body) / 1000, 1, "KB", 2)
        await browser.post("downloads/cancel-all", {})
    await mock.stop()


async def finished(browser, id):
    rows = (await browser.json("downloads"))["rows"]
    return next((row for row in rows if row["id"] == id and row["status"] == "done"), None)


async def small_things(base):
    services = Services(helpers.FakeEnv(base))
    path = os.path.join(base, "large.safetensors")
    times = []
    for i in range(5):
        with open(path, "wb") as f:
            f.write(Random(i).randbytes(2_000_000))
            f.truncate(3 * 1024 ** 3)
        start = time.perf_counter()
        assert len(downloader.quick_hash(path)) == 8
        times.append((time.perf_counter() - start) * 1000)
        os.unlink(path)
    report("identifying one local model of 3 GB", max(times), 20, "ms", 1)

    from PIL import Image
    original = os.path.join(base, "original.png")
    Image.effect_noise((960, 1360), 60).convert("RGB").quantize(200).save(original)
    size = os.path.getsize(original) / 1e6
    await services.ready()
    times = []
    for i in range(7):
        start = time.perf_counter()
        assert await services.thumbs.make(original, os.path.join(base, f"{i}.webp"))
        times.append((time.perf_counter() - start) * 1000)
    await services.close()
    report(f"one thumbnail from a {size:.1f} MB original", statistics.median(times), 150, "ms")


async def main(base):
    start_cost(os.path.join(base, "start"))
    small, large = (helpers.FakeEnv(os.path.join(base, name)) for name in ("3000", "10000"))
    begin = time.perf_counter()
    fill(small, 3000)
    fill(large, 10000)
    note("made 13,000 models", f"{time.perf_counter() - begin:.0f} s")
    await library_3000(small)
    await library_10000(large)
    await index_memory(small, 3000, 30)
    await index_memory(large, 10000, 80)
    await downloads(os.path.join(base, "downloads"))
    await small_things(os.path.join(base, "small"))
    note("200 cards build and layout (target 50 ms)", "needs a browser")
    note("generation slowdown while downloading (target 5 %)", "needs a real generation")
    print(f"{sum(results)} of {len(results)} passed")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--start-cost"]:
        measure_start(sys.argv[2])
    with tempfile.TemporaryDirectory(prefix="lora-manager-bench-", ignore_cleanup_errors=True) as folder:
        asyncio.run(main(folder))
    sys.exit(not all(results))
