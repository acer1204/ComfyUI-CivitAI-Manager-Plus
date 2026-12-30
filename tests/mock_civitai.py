"""A small CivitAI for tests and for the dev server. Needs Pillow; videos need PyAV.

    mock = MockCivitai()
    await mock.start()
    client = CivitaiClient(settings, base_url=mock.url, media_hosts=mock.media_hosts)
    ...
    await mock.stop()

Two real servers on 127.0.0.1, because the program must treat them differently:
`mock.url` is the website with its API, `mock.cdn_url` serves pictures and model files.

Content (ids are free numbers, everything can also be added while it runs):

    mock.add_model(100, "Name", type="LORA", creator="artist", tags=["style"])      creator=None: deleted account
        nsfw=False, minor=True hides it from every list, stats={"downloadCount": 5}, description="<p>…</p>"
    mock.add_version(100, 1001, "v1", base_model="SDXL 1.0", published_at="2026-01-01T00:00:00.000Z",
                     trained_words=["word"], description=None, paid=False)          newest version first in the answer
    mock.add_file(1001, "name.safetensors", data=b"...", type="Model", format="SafeTensor", fp="fp16",
                  pickle="Success", virus="Success")                                the first file is the primary one
    mock.add_images(1001, 7)              example pictures in the author's order; returns the MockImage objects
        kind="video", nsfw_level=4, meta={...} | None, width, height, data=b"..." (bytes of your own),
        listed=False: the author posted it, but /models does not list it (only /images knows it),
        username="somebody": a picture of another user, seen only when /images is asked without a username
    mock.remove_model(100), mock.remove_version(1001), mock.remove_image(image)
                                          gone from every answer
    image.missing = True                  still listed, but its file answers 404

Behaviour:

    mock.api_key = "secret"               the only accepted key; any other Bearer answers 401
    mock.login_required.add(1001)         downloading this version without the key redirects to /login
    mock.fail(r"/api/v1/images", 429, times=2, headers={"Retry-After": "1"}, body="", content_type="...")
                                          the next answers whose "/path?query" matches; times=None: always
    mock.speed = 200_000                  bytes per second of one model download, 0 = unlimited
    mock.cut_after(5000, times=1)         the next model downloads lose their connection after so many bytes
    mock.media_base = "http://127.0.0.1:8199/pictures"
                                          pictures get addresses on another server; that server routes
                                          /pictures/{token}/{uuid}/{options}/{file} to mock.serve_media
    mock.requests                         [Request(server "api"|"cdn", path, query (as sent), headers)];
    mock.count(r"^/api/v1/images")        how many of them had a matching "/path?query"

Copied from the real service (checked 2026-12-29): `types` and `baseModels` are repeated parameters (joined with a
comma: 400, or no items), a repeated `tag` is 400, `page` together with `query` is 400, an unknown `username` is
404, /models lists at most 20 pictures per version and without prompts, /model-versions the first 10 with prompts,
/images pages through all pictures of one username (only A-Z a-z 0-9 _ allowed), its answer for one imageId nests
the prompt data one level deeper, file names are the picture's id in the first two and its uuid in the third,
originals are PNG behind a .jpeg address, several files of one version can share one downloadUrl (only ?fileId=
is exact), and downloads are redirected to a signed address that refuses an Authorization header.
"""

import asyncio
import hashlib
import io
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from random import Random
from urllib.parse import quote

from aiohttp import web

TOKEN = "xG1nkqKTMzGDvpLrqFT7WA"
SIGNATURE = "a%2Fb%2Bc%3D"
WORDS = {1: "None", 2: "Soft", 4: "Mature"}
MODEL_TYPES = ["Checkpoint", "TextualInversion", "Hypernetwork", "LORA", "LoCon", "DoRA", "Controlnet", "Upscaler",
               "VAE", "TextEncoder", "UNet", "CLIPVision", "Poses", "Wildcards", "Workflows", "CLIP", "Other"]
BASE_MODELS = ["Flux.1 D", "Illustrious", "NoobAI", "Pony", "Qwen", "SD 1.5", "SDXL 1.0", "ZImageTurbo"]
DEFAULT_META = {
    "prompt": "a quiet harbour at dawn, <lora:sample:0.8>", "negativePrompt": "blurry", "steps": 28,
    "sampler": "DPM++ 2M Karras", "cfgScale": 5.5, "seed": 12345, "Size": "832x1216", "Model": "sampleXL",
}


@dataclass
class MockImage:
    id: int
    uuid: str
    kind: str
    width: int
    height: int
    nsfw_level: int
    meta: dict | None
    username: str | None
    post_id: int
    listed: bool
    data: bytes | None
    missing: bool = False


@dataclass
class MockFile:
    id: int
    name: str
    data: bytes
    type: str
    format: str
    fp: str | None
    pickle: str
    virus: str
    primary: bool

    @property
    def sha256(self):
        return hashlib.sha256(self.data).hexdigest().upper()

    @property
    def autov1(self):
        return hashlib.sha256(self.data[0x100000:0x110000]).hexdigest()[:8].upper()


@dataclass
class MockVersion:
    id: int
    name: str
    base_model: str
    published_at: str
    trained_words: list
    description: str | None
    paid: bool
    files: list = field(default_factory=list)
    images: list = field(default_factory=list)


@dataclass
class MockModel:
    id: int
    name: str
    type: str
    creator: str | None
    tags: list
    nsfw: bool
    minor: bool
    description: str
    stats: dict
    versions: list = field(default_factory=list)


@dataclass
class Request:
    server: str
    path: str
    query: str
    headers: dict

    @property
    def path_qs(self):
        return self.path + ("?" + self.query if self.query else "")


@dataclass
class _Fault:
    pattern: re.Pattern
    status: int
    times: int | None
    headers: dict
    body: str
    content_type: str


# ---------------------------------------------------------------- pictures

@lru_cache(maxsize=256)
def picture(seed, width=64, height=96):
    """A PNG that differs per seed: a two-colour gradient with a few discs."""
    from PIL import Image, ImageDraw

    rng = Random(seed)
    top, bottom, accent = (tuple(rng.randrange(30, 226) for _ in range(3)) for _ in range(3))
    mask = Image.linear_gradient("L").resize((width, height))
    image = Image.composite(Image.new("RGB", (width, height), bottom), Image.new("RGB", (width, height), top), mask)
    draw = ImageDraw.Draw(image)
    for _ in range(3):
        radius = rng.randrange(4, max(5, min(width, height) // 3))
        x, y = rng.randrange(width), rng.randrange(height)
        draw.ellipse((x - radius, y - radius, x + radius, y + radius), outline=accent, width=max(1, radius // 6))
    return _encode(image, "PNG")


@lru_cache(maxsize=32)
def video(seed, width=64, height=96):
    """A one-second mp4 of a moving bar."""
    import av
    from PIL import Image, ImageDraw

    rng = Random(seed)
    back, bar = (tuple(rng.randrange(30, 226) for _ in range(3)) for _ in range(2))
    width, height = width // 2 * 2, height // 2 * 2
    out = io.BytesIO()
    with av.open(out, "w", format="mp4") as target:
        codec = "libx264" if "libx264" in av.codecs_available else "mpeg4"
        stream = target.add_stream(codec, rate=12)
        stream.width, stream.height, stream.pix_fmt = width, height, "yuv420p"
        for i in range(12):
            frame = Image.new("RGB", (width, height), back)
            y = height * i // 12
            ImageDraw.Draw(frame).rectangle((0, y, width, y + height // 12), fill=bar)
            target.mux(stream.encode(av.VideoFrame.from_image(frame)))
        target.mux(stream.encode())
    return out.getvalue()


def _encode(image, kind, **options):
    out = io.BytesIO()
    image.save(out, kind, **options)
    return out.getvalue()


@lru_cache(maxsize=512)
def _small(data, width):
    from PIL import Image

    image = Image.open(io.BytesIO(data)).convert("RGB")
    image.thumbnail((width, width * 4))
    return _encode(image, "WEBP", quality=80)


# ---------------------------------------------------------------- the servers

class MockCivitai:
    def __init__(self, port=0, cdn_port=0):
        self._ports = (port, cdn_port)
        self._runners = []
        self._models = {}
        self._left = []  # images of removed models that are still served
        self.hold_media = None  # an asyncio.Event: originals wait until it is set
        self._next_id = 7000000
        self._faults = []
        self._cuts = []
        self.url = self.cdn_url = self.media_base = ""
        self.api_key = None
        self.login_required = set()
        self.speed = 0
        self.requests = []

    @property
    def media_hosts(self):
        """What a client needs as `media_hosts` to accept this server's pictures and downloads."""
        return [self.cdn_url]

    async def start(self):
        self.url = await self._serve("api", self._ports[0], [
            web.get("/api/v1/enums", self._enums),
            web.get("/api/v1/models", self._search),
            web.get("/api/v1/models/{id}", self._model),
            web.get("/api/v1/model-versions/by-hash/{hash}", self._by_hash),
            web.get("/api/v1/model-versions/{id}", self._version),
            web.get("/api/v1/images", self._images),
            web.get("/api/download/models/{id}", self._download),
            web.get("/login", self._login),
        ])
        self.cdn_url = await self._serve("cdn", self._ports[1], [
            web.get("/signed/{file_id}", self._signed),
            web.get("/{token}/{uuid}/{options}/{file}", self.serve_media),
        ])
        self.media_base = self.media_base or self.cdn_url
        return self

    async def stop(self):
        for runner in self._runners:
            await runner.cleanup()
        self._runners = []

    async def _serve(self, name, port, routes):
        @web.middleware
        async def record(request, handler):
            self.requests.append(Request(name, request.path, request.rel_url.raw_query_string, dict(request.headers)))
            fault = self._fault(request.path_qs)
            if fault:
                return web.Response(status=fault.status, headers=fault.headers, text=fault.body,
                                    content_type=fault.content_type)
            return await handler(request)

        app = web.Application(middlewares=[record])
        app.add_routes(routes)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=0.1)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", port).start()
        self._runners.append(runner)
        return f"http://127.0.0.1:{runner.addresses[0][1]}"

    # -- content

    def add_model(self, model_id, name, type="LORA", creator="artist", tags=(), nsfw=False, minor=False,
                  description="<p>A sample.</p>", stats=None):
        stats = {"downloadCount": 0, "thumbsUpCount": 0, "commentCount": 0, **(stats or {})}
        self._models[model_id] = MockModel(model_id, name, type, creator, list(tags), nsfw, minor, description, stats)
        return self._models[model_id]

    def add_version(self, model_id, version_id, name="v1", base_model="SDXL 1.0",
                    published_at="2026-01-01T00:00:00.000Z", trained_words=(), description=None, paid=False):
        version = MockVersion(version_id, name, base_model, published_at, list(trained_words), description, paid)
        versions = self._models[model_id].versions
        versions.append(version)
        versions.sort(key=lambda v: v.published_at, reverse=True)
        return version

    def add_file(self, version_id, name, data=b"model", type="Model", format=None, fp=None,
                 pickle="Success", virus="Success"):
        files = self.version(version_id).files
        if format is None:
            format = "SafeTensor" if name.endswith(".safetensors") else "PickleTensor"
        files.append(MockFile(self._new_id(), name, data, type, format, fp, pickle, virus, not files))
        return files[-1]

    def add_images(self, version_id, count=1, kind="image", width=64, height=96, nsfw_level=1, meta=DEFAULT_META,
                   listed=True, username=None, post_id=None, data=None):
        model = self._owner(version_id)
        post_id = post_id or self._new_id()
        added = []
        for _ in range(count):
            image_id = self._new_id()
            added.append(MockImage(
                image_id, str(uuid.uuid5(uuid.NAMESPACE_URL, f"mock/{image_id}")), kind, width, height, nsfw_level,
                dict(meta, seed=image_id) if meta else None, username or model.creator, post_id,
                listed and username is None, data))
        self.version(version_id).images.extend(added)
        return added

    def remove_model(self, model_id, keep_images=False):
        """keep_images: their addresses still work, as they often do on CivitAI."""
        model = self._models.pop(model_id)
        if keep_images:
            self._left += [image for version in model.versions for image in version.images]

    def remove_version(self, version_id):
        self._owner(version_id).versions.remove(self.version(version_id))

    def remove_image(self, image):
        for model in self._models.values():
            for version in model.versions:
                if image in version.images:
                    version.images.remove(image)

    def version(self, version_id):
        return next(v for v in self._owner(version_id).versions if v.id == version_id)

    # -- behaviour

    def fail(self, pattern, status, times=1, headers=None, body='{"error":"mock"}', content_type="application/json"):
        self._faults.append(_Fault(re.compile(pattern), status, times, headers or {}, body, content_type))

    def clear_faults(self):
        self._faults.clear()

    def cut_after(self, count, times=1):
        self._cuts += [count] * times

    def count(self, pattern):
        return sum(1 for r in self.requests if re.search(pattern, r.path_qs))

    # -- helpers

    def _new_id(self):
        self._next_id += 1
        return self._next_id

    def _owner(self, version_id):
        return next((m for m in self._models.values() if any(v.id == version_id for v in m.versions)), None)

    def _fault(self, path_qs):
        for fault in self._faults:
            if fault.pattern.search(path_qs):
                if fault.times is not None:
                    fault.times -= 1
                    if not fault.times:
                        self._faults.remove(fault)
                return fault
        return None

    def _wrong_key(self, request):
        given = request.headers.get("Authorization")
        return given is not None and self.api_key is not None and given != f"Bearer {self.api_key}"

    def media_url(self, image, name=None, options="original=true"):
        name = name or str(image.id)
        ext = "mp4" if image.kind == "video" else "jpeg"
        return f"{self.media_base}/{TOKEN}/{image.uuid}/{options}/{name}.{ext}"

    def _model_json(self, model):
        return {
            "id": model.id, "name": model.name, "description": model.description, "type": model.type,
            "minor": model.minor, "nsfw": model.nsfw, "stats": model.stats, "tags": model.tags,
            "nsfwLevel": _levels(i for v in model.versions for i in v.images),
            "creator": {"username": model.creator, "image": None} if model.creator else None,
            "modelVersions": [self._version_json(v, index) for index, v in enumerate(model.versions)],
        }

    def _version_json(self, version, index):
        listed = [i for i in version.images if i.listed][:20]
        return {
            "id": version.id, "index": index, "name": version.name, "baseModel": version.base_model,
            "publishedAt": version.published_at, "availability": "Public", "nsfwLevel": _levels(version.images),
            "description": version.description, "trainedWords": version.trained_words,
            "paidAccess": {"permanent": False, "endsAt": "2099-01-01T00:00:00.000Z"} if version.paid else None,
            "stats": {"downloadCount": 0, "thumbsUpCount": 0},
            "files": [self._file_json(version, f) for f in version.files],
            "images": [self._listed_json(i) for i in listed],
            "downloadUrl": f"{self.url}/api/download/models/{version.id}",
        }

    def _file_json(self, version, file):
        address = f"{self.url}/api/download/models/{version.id}"
        if not file.primary:
            address += f"?type={quote(file.type)}&format={file.format}" + (f"&fp={file.fp}" if file.fp else "")
        data = {
            "id": file.id, "sizeKB": len(file.data) / 1024, "name": file.name, "type": file.type,
            "pickleScanResult": file.pickle, "virusScanResult": file.virus,
            "metadata": {"format": file.format, "fp": file.fp, "size": None},
            "hashes": {"AutoV1": file.autov1, "AutoV2": file.sha256[:10], "SHA256": file.sha256},
            "downloadUrl": address,
        }
        return {**data, "primary": True} if file.primary else data

    def _listed_json(self, image):
        return {
            "id": image.id, "url": self.media_url(image), "nsfwLevel": image.nsfw_level, "width": image.width,
            "height": image.height, "type": image.kind, "hasMeta": image.meta is not None,
            "hasPositivePrompt": image.meta is not None,
        }

    # -- API

    async def _login(self, request):
        return web.Response(text="<html>sign in</html>", content_type="text/html")

    async def _enums(self, request):
        return web.json_response({"ModelType": MODEL_TYPES, "ActiveBaseModel": BASE_MODELS,
                                  "BaseModel": sorted([*BASE_MODELS, "SDXL 0.9", "SD 2.1"])})

    async def _search(self, request):
        query = request.query
        if self._wrong_key(request):
            return web.json_response({"error": "Unauthorized"}, status=401)
        if len(query.getall("tag", [])) > 1:
            return _zod("tag", "Invalid input: expected string, received array")
        types = query.getall("types", [])
        if any(t not in MODEL_TYPES for t in types):
            return _zod("types", "Invalid option")
        if query.get("query") and "page" in query:
            return web.json_response(
                {"error": "Cannot use page param with query search. Use cursor-based pagination."}, status=400)
        found = [m for m in self._models.values() if m.versions and not m.minor]
        if query.get("username"):
            found = [m for m in found if (m.creator or "").lower() == query["username"].lower()]
            if not found:
                return web.json_response({"message": "User not found"}, status=404)
        if query.get("nsfw") != "true":
            found = [m for m in found if not m.nsfw]
        if query.getall("ids", []):
            wanted = {int(i) for part in query.getall("ids") for i in part.split(",")}
            found = [m for m in found if m.id in wanted]
        if types:
            found = [m for m in found if m.type in types]
        if query.getall("baseModels", []):
            wanted = set(query.getall("baseModels"))
            found = [m for m in found if any(v.base_model in wanted for v in m.versions)]
        if query.get("tag"):
            found = [m for m in found if query["tag"].lower() in [t.lower() for t in m.tags]]
        if query.get("query"):
            found = [m for m in found if query["query"].lower() in m.name.lower()]
        key = {
            "Newest": lambda m: m.versions[0].published_at,
            "Most Downloaded": lambda m: m.stats["downloadCount"],
        }.get(query.get("sort"), lambda m: m.stats["thumbsUpCount"])
        found.sort(key=key, reverse=True)
        start, limit = int(query.get("cursor", 0)), int(query.get("limit", 100))
        meta = {"nextCursor": str(start + limit)} if len(found) > start + limit else {}
        return web.json_response({"items": [self._model_json(m) for m in found[start:start + limit]],
                                  "metadata": meta})

    async def _model(self, request):
        if self._wrong_key(request):
            return web.json_response({"error": "Unauthorized"}, status=401)
        model = self._models.get(int(request.match_info["id"]))
        if model is None:
            return web.json_response({"error": f"No model with id {request.match_info['id']}"}, status=404)
        return web.json_response(self._model_json(model))

    async def _version(self, request):
        version_id = int(request.match_info["id"])
        model = self._owner(version_id)
        return self._version_answer(model, version_id) if model else _not_found()

    async def _by_hash(self, request):
        wanted = request.match_info["hash"].upper()
        for model in self._models.values():
            for version in model.versions:
                if any(wanted in (f.autov1, f.sha256[:10], f.sha256) for f in version.files):
                    return self._version_answer(model, version.id)
        return _not_found()

    def _version_answer(self, model, version_id):
        version = self.version(version_id)
        data = self._version_json(version, model.versions.index(version))
        del data["index"]
        data["modelId"] = model.id
        data["model"] = {"name": model.name, "type": model.type, "nsfw": model.nsfw, "poi": False}
        listed = [i for i in version.images if i.listed][:10]
        data["images"] = [{**self._listed_json(i), "meta": i.meta} for i in listed]
        return web.json_response(data)

    async def _images(self, request):
        query = request.query
        username = query.get("username", "")
        if not re.fullmatch(r"[A-Za-z0-9_]*", username):
            return _zod("username", 'The "username" field can only contain letters, numbers, and _.')
        if int(query.get("limit", 100)) > 200:
            return _zod("limit", "Too big: expected number to be <=200")
        everything = [i for m in self._models.values() for v in m.versions for i in v.images]
        if "imageId" in query:
            found = [i for i in everything if i.id == int(query["imageId"])]
        else:
            found = []
            model = self._owner(int(query.get("modelVersionId", 0)))
            if model:
                found = [i for i in self.version(int(query["modelVersionId"])).images
                         if not username or (i.username or "").lower() == username.lower()]
            found.sort(key=lambda i: -i.post_id)
        if query.get("nsfw") != "X":
            found = [i for i in found if i.nsfw_level == 1]
        start, limit = int(query.get("cursor", 0)), int(query.get("limit", 100))
        items = []
        for image in found[start:start + limit]:
            meta = image.meta if query.get("withMeta") == "true" else None
            if meta and "imageId" in query:
                meta = {"id": image.id, "meta": meta}
            items.append({
                "id": image.id, "url": self.media_url(image, image.uuid), "width": image.width,
                "height": image.height, "nsfwLevel": WORDS.get(image.nsfw_level, "X"), "type": image.kind,
                "nsfw": image.nsfw_level > 1, "browsingLevel": image.nsfw_level, "postId": image.post_id,
                "meta": meta, "username": image.username, "modelVersionIds": [],
            })
        return web.json_response({
            "items": items, "metadata": {"nextCursor": str(start + limit)} if len(found) > start + limit else {}})

    # -- downloads

    async def _download(self, request):
        version_id = int(request.match_info["id"])
        model = self._owner(version_id)
        files = self.version(version_id).files if model else []
        query = request.query
        if "fileId" in query:
            files = [f for f in files if f.id == int(query["fileId"])]
        elif "type" in query:
            files = [f for f in files if f.type == query["type"] and f.format == query.get("format")
                     and f.fp == query.get("fp")]
        if not files:
            return _not_found()
        authorised = "Authorization" in request.headers and not self._wrong_key(request)
        if version_id in self.login_required and not authorised:
            return web.Response(status=307, headers={"Location": f"/login?returnUrl=/models/{model.id}"})
        expires = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y%m%dT%H%M%SZ")
        return web.Response(status=307, headers={
            "Location": f"{self.cdn_url}/signed/{files[0].id}?X-Amz-Date={expires}&X-Amz-Signature={SIGNATURE}"})

    async def _signed(self, request):
        if "Authorization" in request.headers:
            return web.Response(status=400, text="<Error>Only one auth mechanism allowed</Error>")
        if f"X-Amz-Signature={SIGNATURE}" not in request.raw_path:
            return web.Response(status=403, text="<Error>SignatureDoesNotMatch</Error>")
        file_id = int(request.match_info["file_id"])
        file = next((f for m in self._models.values() for v in m.versions for f in v.files if f.id == file_id), None)
        if file is None:
            return web.Response(status=404)
        total = len(file.data)
        etag = f'"{file.sha256[:32].lower()}"'
        headers = {"ETag": etag, "Accept-Ranges": "bytes", "Content-Type": "application/octet-stream",
                   "Content-Disposition": f"attachment; filename*=UTF-8''{quote(file.name)}"}
        start, status = 0, 200
        wanted = re.fullmatch(r"bytes=(\d+)-", request.headers.get("Range", ""))
        if wanted and request.headers.get("If-Range", etag) == etag:
            start, status = int(wanted[1]), 206
            if start >= total:
                return web.Response(status=416, headers={"Content-Range": f"bytes */{total}"})
            headers["Content-Range"] = f"bytes {start}-{total - 1}/{total}"
        response = web.StreamResponse(status=status, headers=headers)
        response.content_length = total - start
        await response.prepare(request)
        cut = self._cuts.pop(0) if self._cuts else None
        step = max(1024, self.speed // 20) if self.speed else 262144
        sent = 0
        while start + sent < total:
            size = min(step, cut - sent) if cut is not None else step
            if size <= 0:
                request.transport.close()
                break
            chunk = file.data[start + sent:start + sent + size]
            try:
                await response.write(chunk)
            except ConnectionResetError:  # the test stopped or killed the program that was downloading
                break
            sent += len(chunk)
            if self.speed:
                await asyncio.sleep(len(chunk) / self.speed)
        return response

    async def serve_media(self, request):
        wanted, options = request.match_info["uuid"], request.match_info["options"]
        served = [i for m in self._models.values() for v in m.versions for i in v.images] + self._left
        image = next((i for i in served if i.uuid == wanted), None)
        if image is None or image.missing:
            return web.Response(status=404)
        if self.hold_media and options.startswith("original"):
            await self.hold_media.wait()
        data = await asyncio.to_thread(self._media, image, options)
        # The type follows the address, as the real addresses do: only the bytes tell what the file is.
        named = "video/mp4" if request.match_info["file"].endswith(".mp4") else "image/jpeg"
        return web.Response(body=data, content_type=named, headers={"Cache-Control": "public, max-age=86400"})

    def _media(self, image, options):
        moving = image.kind == "video" and "anim=false" not in options
        if moving:
            return image.data or video(image.id, image.width, image.height)
        still = image.data if image.data and image.kind == "image" else picture(image.id, image.width, image.height)
        width = re.search(r"width=(\d+)", options)
        return _small(still, int(width[1])) if width else still


def _levels(images):
    level = 0
    for image in images:
        level |= image.nsfw_level
    return level


def _zod(name, message):
    return web.json_response(
        {"error": {"name": "ZodError", "message": json.dumps([{"path": [name], "message": message}])}}, status=400)


def _not_found():
    return web.json_response({"error": "Model not found"}, status=404)
