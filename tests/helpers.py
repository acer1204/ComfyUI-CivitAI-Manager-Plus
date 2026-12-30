"""Shared test helpers: a fake ComfyUI environment and tiny model, picture and video files."""

import asyncio
import json
import os
import random
import struct
import sys
import time
import zlib
from pathlib import Path

PROJECT = str(Path(__file__).resolve().parents[1])
if PROJECT not in sys.path:
    sys.path.insert(0, PROJECT)

CATEGORIES = ("loras", "checkpoints", "diffusion_models", "text_encoders", "vae", "embeddings",
              "controlnet", "upscale_models", "clip_vision", "hypernetworks")


class FakeEnv:
    """All `env` members of the spec, on folders below `base` (a temp folder of the test).

    <base>/data is data_dir, <base>/models/<category> is the first root of every category.
    Change `generating`, `client_ids`, `port`, `external_media_blocked` freely;
    look at `sent` [(event, data, sid)] and `invalidated` [category] afterwards.
    """

    def __init__(self, base):
        base = os.path.realpath(base)
        self.data_dir = os.path.join(base, "data")
        self.models_dir = os.path.join(base, "models")
        self.port = 8188
        self.external_media_blocked = False
        self.generating = False
        self.client_ids = []
        self.sent = []
        self.invalidated = []
        self.older_files = []  # settings.json of ComfyUI-Lora-Manager
        os.makedirs(self.data_dir, exist_ok=True)
        self._base = base
        self._roots = {}
        for key in CATEGORIES:
            self._roots[key] = [os.path.join(self.models_dir, key)]
            os.makedirs(self._roots[key][0], exist_ok=True)

    def add_root(self, category, name, create=True):
        """One more root <base>/<name> for a category. create=False gives an offline one."""
        path = os.path.join(self._base, name)
        if create:
            os.makedirs(path, exist_ok=True)
        self._roots[category].append(path)
        return path

    def category_keys(self):
        return list(CATEGORIES)

    def roots(self, category):
        return list(self._roots[category])

    def extensions(self, category):
        return {".safetensors", ".ckpt", ".pt", ".pt2", ".bin", ".pth", ".sft"}

    def invalidate(self, category):
        self.invalidated.append(category)

    def older_settings(self):
        return self.older_files

    def is_generating(self):
        return self.generating

    def clients(self):
        return list(self.client_ids)

    def send(self, event, data, sid):
        self.sent.append((event, data, sid))


def make_model(path, header=None, size=2048, seed=0):
    """Write a valid .safetensors file of exactly `size` bytes and return its path as str.

    header: extra entries of the JSON header, usually {"__metadata__": {...}} (values must be text).
    Same arguments → same bytes; another seed → same size, other content.
    """
    entries = dict(header or {})
    start = max((t["data_offsets"][1] for k, t in entries.items() if k != "__metadata__"), default=0)

    def encode(end):
        entries["filler"] = {"dtype": "U8", "shape": [end - start], "data_offsets": [start, end]}
        return json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    room = len(encode(start + size))
    data_len = size - 8 - room
    if data_len < start:
        raise ValueError(f"size must be at least {8 + room + start}")
    text = encode(data_len).ljust(room)
    block = random.Random(seed).randbytes(4096)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "wb") as f:
        f.write(struct.pack("<Q", room))
        f.write(text)
        f.write((block * (data_len // len(block) + 1))[:data_len])
    return os.fspath(path)


def make_png(path, w=64, h=64, color=(200, 120, 40), noise=False):
    """Write an RGB PNG without Pillow. noise=True does not compress: 3 bytes per pixel on disk."""
    rng = random.Random(0)
    rows = b"".join(b"\0" + (rng.randbytes(w * 3) if noise else bytes(color) * w) for _ in range(h))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n")
        f.write(chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)))
        f.write(chunk(b"IDAT", zlib.compress(rows, 1)))
        f.write(chunk(b"IEND", b""))
    return os.fspath(path)


def make_video(path, w=320, h=240, frames=5):
    """Write a small mp4 (needs PyAV). The first frame is red, the others are blue."""
    import av
    from PIL import Image

    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with av.open(os.fspath(path), "w", format="mp4") as out:
        stream = out.add_stream("mpeg4", rate=10)
        stream.width, stream.height, stream.pix_fmt = w, h, "yuv420p"
        for i in range(frames):
            picture = Image.new("RGB", (w, h), (255, 0, 0) if i == 0 else (0, 0, 255))
            out.mux(stream.encode(av.VideoFrame.from_image(picture)))
        out.mux(stream.encode())
    return os.fspath(path)


def comfy_app(services):
    """An aiohttp application with all routes the way ComfyUI adds them: each one also below /api."""
    from aiohttp import web
    from lmp import routes

    table, copies = web.RouteTableDef(), web.RouteTableDef()
    routes.register(table, services)
    for route in table:
        copies.route(route.method, "/api" + route.path)(route.handler, **route.kwargs)
    app = web.Application(client_max_size=100 * 1024 ** 2)
    app.add_routes(copies)
    app.add_routes(table)
    return app


class LoopWatch:
    """async with LoopWatch() as watch: … → watch.longest: milliseconds in which the event loop could not run anything."""

    async def __aenter__(self):
        self.longest = 0
        self._job = asyncio.create_task(self._watch())
        await asyncio.sleep(0)
        return self

    async def __aexit__(self, *_):
        await asyncio.sleep(0)
        self._job.cancel()

    async def _watch(self):
        last = time.perf_counter()
        while True:
            await asyncio.sleep(0)
            now = time.perf_counter()
            self.longest = max(self.longest, (now - last) * 1000)
            last = now
