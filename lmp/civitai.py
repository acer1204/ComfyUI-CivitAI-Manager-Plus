"""CivitAI: the HTTP client, and pure functions that turn its answers into the shapes of the page."""

import asyncio
import ipaddress
import json
import logging
import math
import os
import re
import time
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import aiohttp
from yarl import URL

from . import __version__
from .sanitize import is_civitai_host, sanitize_html
from .util import LmpError, is_model_file, sniff_media

log = logging.getLogger("lora_manager_plus")

BASE_URL = "https://civitai.red"
KEY_HOSTS = {"civitai.com", "civitai.red", "civitai.green"}
MAX_HOPS = 5
TRIES = 3
RETRIED = {"offline", "timeout", "rate_limited", "civitai_down"}
MAX_RETRY_AFTER = 30     # a longer wait is for the caller to decide
DEFAULT_RETRY_AFTER = 60
CACHE_SECONDS = 300
CACHE_ENTRIES = 200
ENUMS_SECONDS = 24 * 3600
IDS_PER_REQUEST = 50
IMAGES_PER_PAGE = 200
API_TIMEOUT = aiohttp.ClientTimeout(total=60, sock_connect=10, sock_read=30)
MEDIA_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=60)

SORTS = ("Highest Rated", "Most Downloaded", "Most Liked", "Most Discussed", "Most Collected", "Most Images", "Newest")
PERIODS = ("AllTime", "Year", "Month", "Week", "Day")
CATEGORIES = (
    ("action", "動作", "Action"), ("animal", "動物", "Animal"), ("assets", "素材", "Assets"),
    ("background", "背景", "Background"), ("base model", "基礎模型", "Base Model"), ("buildings", "建築", "Buildings"),
    ("celebrity", "名人", "Celebrity"), ("character", "角色", "Character"), ("clothing", "服裝", "Clothing"),
    ("concept", "概念", "Concept"), ("objects", "物件", "Objects"), ("poses", "姿勢", "Poses"),
    ("style", "風格", "Style"), ("tool", "工具", "Tool"), ("vehicle", "載具", "Vehicle"),
)
TYPE_TO_CATEGORY = {
    "LORA": "loras", "LoCon": "loras", "DoRA": "loras", "Checkpoint": "checkpoints", "UNet": "diffusion_models",
    "TextEncoder": "text_encoders", "CLIP": "text_encoders", "VAE": "vae", "TextualInversion": "embeddings",
    "Controlnet": "controlnet", "Upscaler": "upscale_models", "CLIPVision": "clip_vision",
    "Hypernetwork": "hypernetworks",
}
# Used until CivitAI answers with its own lists.
FALLBACK_TYPES = [*TYPE_TO_CATEGORY, "MotionModule", "Poses", "Wildcards", "Workflows", "Other"]
FALLBACK_BASE_MODELS = [
    "Anima", "Flux.1 D", "Flux.1 S", "Flux.1 Krea", "Flux.1 Kontext", "Flux.2 D", "HiDream", "Hunyuan Video",
    "Illustrious", "Kolors", "Krea 2", "LTXV", "MiniMax H3", "NoobAI", "Pony", "Pony V7", "Qwen", "SD 1.4", "SD 1.5",
    "SD 2.1", "SD 3.5", "SDXL 1.0", "SDXL Lightning", "SDXL Hyper", "Wan Video", "Wan Video 2.2 I2V-A14B",
    "Wan Video 2.2 T2V-A14B", "ZImageTurbo", "ZImageBase", "Other",
]

_USERNAME = re.compile(r"[A-Za-z0-9_]+")


def usable_username(name):
    """The image endpoint refuses every other character in a user name."""
    return isinstance(name, str) and bool(_USERNAME.fullmatch(name))


# ---------------------------------------------------------------- client

class CivitaiClient:
    """Raw answers of CivitAI. Every failure is an LmpError; no address or key ever gets into one.

    base_url and media_hosts are for tests only: these origins ("http://127.0.0.1:9001") are trusted without https,
    base_url like CivitAI itself, media_hosts for pictures and as the place where downloads are redirected to.
    """

    def __init__(self, settings, base_url=BASE_URL, media_hosts=None):
        self._settings = settings
        self._base = URL(base_url)
        self._extra = {self._base.origin(), *(URL(host).origin() for host in media_hosts or ())}
        self._session = None
        self._cache = OrderedDict()  # (path, params) -> (time, body); the body, because callers may change the objects
        self._enums = (0, None)
        self.backoff = 1

    async def close(self):
        if self._session is not None:
            await self._session.close()
            self._session = None

    # -- API

    async def enums(self):
        """The choices of the browse filters. Without a connection a built-in list."""
        until, value = self._enums
        if time.monotonic() < until:
            return value
        try:
            raw = await self._json("/api/v1/enums", cache=False)
            types = raw["ModelType"]
            base_models = list(dict.fromkeys([*raw["ActiveBaseModel"], *raw["BaseModel"]]))
            seconds = ENUMS_SECONDS
        except (LmpError, KeyError, TypeError):
            types, base_models, seconds = FALLBACK_TYPES, FALLBACK_BASE_MODELS, CACHE_SECONDS
        value = {
            "base_models": base_models, "types": types, "sorts": list(SORTS), "periods": list(PERIODS),
            "categories": [{"tag": tag, "label": label, "label_en": english} for tag, label, english in CATEGORIES],
        }
        self._enums = (time.monotonic() + seconds, value)
        return value

    async def search(self, query="", by="name", types=(), base_models=(), category="", username="",
                     sort=SORTS[0], period=PERIODS[0], cursor=None, limit=50):
        """One page of models. by: "name", "user" or "tag". A pasted CivitAI address finds exactly that model."""
        query = query.strip()
        ref = None if query.isdigit() else parse_ref(query)
        if ref:
            # The list endpoint hides models that are flagged as "minor", even when asked for their id.
            return {"items": await self._by_ref(ref), "next_cursor": None}
        category = category.lower()
        tag = category
        if by == "user" and query:
            username, query = query, ""
        elif by == "tag" and query:
            tag, query = query.lower(), ""
        if query.lower() == username.lower():
            query = ""  # `query` searches model names: both together would find almost nothing
        params = [
            ("limit", min(100, max(1, limit))),
            ("sort", sort if sort in SORTS else SORTS[0]),
            ("nsfw", "false" if self._settings.get("nsfw_mode") == "hide" else "true"),
            *(("types", value) for value in types), *(("baseModels", value) for value in base_models),
        ]
        if period in PERIODS[1:]:
            params.append(("period", period))
        params += [(name, value) for name, value in
                   (("query", query), ("username", username), ("tag", tag), ("cursor", cursor)) if value]
        try:
            data = await self._json("/api/v1/models", params, cache=False)
        except LmpError as error:
            if error.code == "not_found":  # there is no such user
                return {"items": [], "next_cursor": None}
            raise
        items = _list(data, "items")
        if category and tag != category:  # the API takes one tag only
            items = [model for model in items if category in (t.lower() for t in model.get("tags") or [])]
        return {"items": items, "next_cursor": _cursor(data)}

    async def _by_ref(self, ref):
        try:
            model_id = ref["model_id"] or (await self.version(ref["version_id"]))["modelId"]
            model = await self.model(model_id)
        except LmpError as error:
            if error.code == "not_found":
                return []
            raise
        # The version of the address first: it is the one that the card shows.
        model["modelVersions"].sort(key=lambda version: version["id"] != ref["version_id"])
        return [model]

    async def model(self, id, fresh=False):
        data = await self._json(f"/api/v1/models/{int(id)}", [("nsfw", "true")], fresh=fresh)
        _list(data, "modelVersions")
        return data

    async def version(self, id, fresh=False):
        return _version(await self._json(f"/api/v1/model-versions/{int(id)}", fresh=fresh))

    async def version_by_hash(self, h):
        """The version that has a file with this SHA256 or AutoV1, or None."""
        try:
            return _version(await self._json(f"/api/v1/model-versions/by-hash/{h.upper()}"))
        except LmpError as error:
            if error.code == "not_found":
                return None
            raise

    async def models_by_ids(self, ids):
        """Models in any order. Deleted ones and those flagged as "minor" are missing: ask model() for them."""
        ids = list(dict.fromkeys(ids))
        found = []
        for start in range(0, len(ids), IDS_PER_REQUEST):
            part = ids[start:start + IDS_PER_REQUEST]
            params = [("limit", 100), ("nsfw", "true"), *(("ids", int(id)) for id in part)]
            found += _list(await self._json("/api/v1/models", params, cache=False), "items")
        return found

    async def images(self, version_id, username, cursor=None, fresh=False):
        """Everything that one user posted for a version, with prompts."""
        if not usable_username(username):
            # Without a user name this endpoint answers with other people's pictures.
            raise ValueError("a valid user name is needed")
        params = [("modelVersionId", int(version_id)), ("username", username), ("limit", IMAGES_PER_PAGE),
                  ("withMeta", "true"), ("nsfw", "X"), *([("cursor", cursor)] if cursor else [])]
        data = await self._json("/api/v1/images", params, fresh=fresh)
        return {"items": _list(data, "items"), "next_cursor": _cursor(data)}

    async def image(self, image_id):
        params = [("imageId", int(image_id)), ("withMeta", "true"), ("nsfw", "X")]
        items = _list(await self._json("/api/v1/images", params), "items")
        return items[0] if items else None

    # -- files

    def is_media_url(self, url):
        """May pictures come from this address?"""
        try:
            return self._is_media(URL(url))
        except ValueError:
            return False

    async def open_media(self, url):
        """`async with await client.open_media(url) as response`: a picture or video of CivitAI."""
        response = await self._open(url, self._is_media, MEDIA_TIMEOUT, with_key=False)
        if response.status != 200:
            response.close()
            raise _status_error(response)
        return response

    async def fetch_media(self, url, dest, max_bytes):
        """Write a picture or video to exactly `dest` and return the extension that its bytes tell.

        A failure or a cancellation leaves no file behind.
        """
        file = None

        def create():
            nonlocal file  # known even when the caller is cancelled in this moment
            file = open(dest, "wb")

        async with await self.open_media(url) as response:
            if (response.content_length or 0) > max_bytes:
                raise _error("file_too_large", max=max_bytes)
            try:
                await in_thread(create)
                head, size = b"", 0
                with _network_errors():
                    async for chunk in response.content.iter_any():
                        head, size = (head + chunk)[:32], size + len(chunk)
                        if size > max_bytes:
                            raise _error("file_too_large", max=max_bytes)
                        await in_thread(file.write, chunk)
                ext = sniff_media(head)
                if ext is None:
                    raise _error("bad_response", reason="no picture")
                await in_thread(file.close)
                return ext
            except BaseException:
                if file:
                    await in_thread(_discard, file, dest)
                raise

    async def open_download(self, url, headers=None):
        """`async with await client.open_download(url, headers) as response`: status 200, 206 or 416.

        The address must be CivitAI's; it redirects to a signed address of any public host, which never sees the key.
        """
        headers = {"Accept-Encoding": "identity", **(headers or {})}
        response = await self._open(url, self._is_public, MEDIA_TIMEOUT, headers=headers, first=self._is_civitai)
        if response.status not in (200, 206, 416):
            response.close()
            raise _status_error(response)
        if response.content_type == "text/html":
            response.close()
            raise _error("bad_response", reason="html")
        return response

    # -- requests

    async def _json(self, path, params=(), cache=True, fresh=False):
        key = (path, tuple(params))
        body = self._cached(key) if cache and not fresh else None
        if body is None:
            body = await self._get(path, params)
            if cache:
                self._remember(key, body)
        try:
            return await asyncio.to_thread(json.loads, body)
        except (ValueError, RecursionError):
            self._cache.pop(key, None)
            raise _error("bad_response") from None

    async def _get(self, path, params):
        for attempt in range(TRIES):
            wait = None
            try:
                response = await self._open(self._base.with_path(path), self._is_civitai, API_TIMEOUT, params=params)
                async with response:
                    if response.status == 200:
                        with _network_errors():
                            return await response.read()
                    error, wait = _status_error(response), _retry_after(response)
            except LmpError as caught:
                error = caught
            if error.code not in RETRIED or attempt == TRIES - 1 or (wait or 0) > MAX_RETRY_AFTER:
                raise error
            await asyncio.sleep(self.backoff * 2 ** attempt if wait is None else wait)

    async def _open(self, url, allowed, timeout, params=None, headers=None, with_key=True, first=None):
        """GET. Redirects are followed by hand, so that every address is checked and the key stays with CivitAI.

        first: a stricter check for the first address.
        """
        if self._session is None:
            self._session = aiohttp.ClientSession(
                headers={"User-Agent": f"ComfyUI-LoRA-Manager-Plus/{__version__}"}, cookie_jar=aiohttp.DummyCookieJar())
        try:
            url = URL(url)
            for hop in range(MAX_HOPS + 1):
                if not (first if first and hop == 0 else allowed)(url):
                    raise _error("forbidden", reason="host")
                key = self._settings.api_key()[0] if with_key and self._is_civitai(url) else ""
                hop_headers = {**(headers or {}), **({"Authorization": f"Bearer {key}"} if key else {})}
                with _network_errors():
                    response = await self._session.get(
                        url, params=params, headers=hop_headers, timeout=timeout, allow_redirects=False,
                        proxy=self._settings.get("proxy") or None)
                location = response.headers.get("Location")
                if response.status not in (301, 302, 303, 307, 308) or not location:
                    return response
                response.release()
                # encoded=True: any other spelling of a signed address breaks its signature.
                url, params = url.join(URL(location, encoded=True)), None
                if self._is_civitai(url) and url.path.startswith("/login"):
                    raise _error("key_rejected" if key else "key_needed")
        except ValueError:
            raise _error("bad_response", reason="address") from None
        raise _error("bad_response", reason="redirects")

    def _is_civitai(self, url):
        return (url.scheme == "https" and url.host in KEY_HOSTS) or url.origin() == self._base.origin()

    def _is_media(self, url):
        return (url.scheme == "https" and is_civitai_host(url.host)) or url.origin() in self._extra

    def _is_public(self, url):
        return (url.scheme == "https" and is_public_host(url.host)) or url.origin() in self._extra

    def _cached(self, key):
        since, body = self._cache.get(key, (0, None))
        if body is None or time.monotonic() - since > CACHE_SECONDS:
            return None
        self._cache.move_to_end(key)
        return body

    def _remember(self, key, body):
        now = time.monotonic()
        for old in [k for k, (since, _) in self._cache.items() if now - since > CACHE_SECONDS]:
            del self._cache[old]
        self._cache[key] = (now, body)
        self._cache.move_to_end(key)
        if len(self._cache) > CACHE_ENTRIES:
            self._cache.popitem(last=False)


async def in_thread(fn, *args):
    """asyncio.to_thread for file work: a cancellation takes effect after the call has ended."""
    return await unbroken(asyncio.to_thread(fn, *args))


async def unbroken(work):
    """Await something that must not be left half done, even when the caller is cancelled."""
    task = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait([task])
        if not task.cancelled():
            task.exception()  # marks it as seen
        raise


def is_public_host(host):
    """A name on the internet: no address literal, nothing local."""
    host = (host or "").rstrip(".").lower()
    last = host.rpartition(".")[2]
    if "." not in host or last in ("local", "localhost", "internal", "lan", "home", "arpa", "test"):
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        return not re.fullmatch(r"\d+|0x[0-9a-f]*", last)  # "127.1" is an address too


@contextmanager
def _network_errors():
    # `from None`: the text of these errors can hold a signed address.
    try:
        yield
    except asyncio.TimeoutError:
        raise _error("timeout") from None
    except aiohttp.ClientError as error:
        log.debug("request failed: %s", type(error).__name__)
        raise _error("offline") from None


def _error(code, **params):
    return LmpError(code, status={"not_found": 404, "timeout": 504}.get(code, 502), params=params)


def _status_error(response):
    status = response.status
    with_key = "Authorization" in response.request_info.headers
    if status == 401:
        return _error("key_rejected" if with_key else "key_needed")
    if status == 403:
        return _error("key_rejected" if with_key else "forbidden")
    if status in (404, 410):
        return _error("not_found")
    if status == 429:
        return _error("rate_limited", retry_after=_retry_after(response) or DEFAULT_RETRY_AFTER)
    if status >= 500:
        return _error("civitai_down", status=status)
    return _error("bad_response", status=status)


def _retry_after(response):
    """Seconds of a Retry-After header (a number or a date), or None."""
    value = response.headers.get("Retry-After", "")
    if value.isdigit():
        return int(value)
    try:
        return max(0, round((parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()))
    except (TypeError, ValueError):
        return None


def _list(data, key):
    if not isinstance(data, dict) or not isinstance(data.get(key), list):
        raise _error("bad_response")
    return data[key]


def _version(data):
    if not isinstance(data, dict) or "modelId" not in data:
        raise _error("bad_response")
    return data


def _cursor(data):
    cursor = (data.get("metadata") or {}).get("nextCursor")
    return None if cursor is None else str(cursor)


def _discard(file, path):
    file.close()
    try:
        os.unlink(path)
    except OSError:
        pass


# ---------------------------------------------------------------- addresses

# Longer numbers are no ids, and Python refuses to read those with thousands of digits.
_REF_URL = re.compile(
    r"(?:https?://)?(?:www\.)?civitai\.(?:com|red|green)/(?:"
    r"api/download/models/(?P<file_version>\d{1,15})(?!\d)|(?:api/v1/)?model-versions/(?P<version>\d{1,15})(?!\d)|"
    r"(?:api/v1/)?models/(?P<model>\d{1,15})(?!\d)(?P<rest>.*))", re.IGNORECASE | re.DOTALL)
_REF_SHORT = re.compile(r"(?:(?:urn:)?(?:air:)?(?:[\w.-]+:)*civitai:\s*)?(?P<model>\d{1,15})"
                        r"(?:\s*@\s*(?P<version>\d{1,15}))?", re.IGNORECASE)
_UUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
_MEDIA_URL = re.compile(rf"(?P<base>https?://[^?#]+/{_UUID})/(?:[^/]+/)?(?P<stem>[^/?#]*?)(?:\.\w+)?",
                        re.IGNORECASE)


def parse_ref(text):
    """{"model_id", "version_id"} (one may be None) of an address, an AIR, "123" or "123@456"; else None."""
    text = (text or "").strip()
    match = _REF_URL.match(text)
    if match:
        version = match["file_version"] or match["version"]
        if version:
            return {"model_id": None, "version_id": int(version)}
        wanted = re.search(r"[?&]modelVersionId=(\d{1,15})(?!\d)", match["rest"])
        return {"model_id": int(match["model"]), "version_id": int(wanted[1]) if wanted else None}
    match = _REF_SHORT.fullmatch(text)
    if match:
        return {"model_id": int(match["model"]), "version_id": int(match["version"]) if match["version"] else None}
    return None


def image_uuid(url):
    """What identifies a picture in every answer; the file name differs between them."""
    match = re.search(rf"/({_UUID})(?:/|$)", url or "", re.IGNORECASE)
    return match[1].lower() if match else None


def media_urls(image):
    """{"url", "thumb_url", "type"} of a raw image. url: the original picture, or a small video that plays anywhere."""
    url = image.get("url") or ""
    if image.get("type") == "video":
        return {"url": _variant(url, "transcode=true,width=450", "mp4"), "type": "video",
                "thumb_url": _variant(url, "anim=false,transcode=true,width=450,optimized=true", "jpeg")}
    return {"url": original_url(url), "thumb_url": _variant(url, "anim=false,width=450,optimized=true"),
            "type": "image"}


def original_url(url):
    """The address of the file as the author uploaded it, from any variant of it."""
    return _variant(url, "original=true")


def _variant(url, options, ext=None):
    match = _MEDIA_URL.fullmatch(url)
    if not match:
        return url
    name = url[match.start("stem"):] if ext is None else f"{match['stem']}.{ext}"
    return f"{match['base']}/{options}/{name}"


# ---------------------------------------------------------------- models and files

MAIN_FILE_TYPES = {"Model", "Pruned Model", "UNet", "Diffusion Model"}
NO_MODEL_TYPES = {"Training Data", "Config", "Archive", "Workflow"}
# Formats that cannot run code when they are loaded.
SAFE_EXTS = (".safetensors", ".sft", ".gguf")


def category_for_type(type):
    return TYPE_TO_CATEGORY.get(type)


def model_files(raw_version):
    """The raw files that can be installed, the author's default first.

    Their downloadUrl is exact: CivitAI often gives several files of a version the same address.
    """
    files = [file for file in raw_version.get("files") or []
             if is_model_file(file.get("name") or "") and file.get("type") not in NO_MODEL_TYPES]
    files = [file for file in files if file.get("type") in MAIN_FILE_TYPES] or files
    files.sort(key=lambda file: not file.get("primary"))
    return [{**file, "downloadUrl": f"{(file.get('downloadUrl') or '').partition('?')[0]}?fileId={file['id']}"}
            for file in files]


def file_safety(raw_file):
    """"danger": a scan found something. "unscanned": a format that can hold code, without a clean scan. Else "ok"."""
    results = {raw_file.get("pickleScanResult"), raw_file.get("virusScanResult")}
    if "Danger" in results:
        return "danger"
    if results != {"Success"} and not (raw_file.get("name") or "").lower().endswith(SAFE_EXTS):
        return "unscanned"
    return "ok"


def file_json(raw_file):
    metadata, hashes = raw_file.get("metadata") or {}, raw_file.get("hashes") or {}
    return {
        "id": raw_file["id"], "name": raw_file.get("name") or "", "size": round((raw_file.get("sizeKB") or 0) * 1024),
        "type": raw_file.get("type"), "format": metadata.get("format"), "fp": metadata.get("fp"),
        "sha256": (hashes.get("SHA256") or "").lower() or None, "autov1": (hashes.get("AutoV1") or "").lower() or None,
        "primary": bool(raw_file.get("primary")), "safety": file_safety(raw_file),
    }


def browse_cards(models, base_models=()):
    """BrowseCard list: every version of a chosen base model, otherwise the newest version of each model."""
    cards = []
    for model in models:
        versions = model.get("modelVersions") or []
        chosen = [version for version in versions if version.get("baseModel") in base_models] or versions[:1]
        cards += [_browse_card(model, version) for version in chosen]
    return cards


def _browse_card(model, version):
    image = next((image for image in version.get("images") or [] if image.get("url")), None)
    preview = image and {**media_urls(image), "width": image.get("width"), "height": image.get("height")}
    return {
        "model_id": model["id"], "version_id": version["id"], "name": model.get("name") or "",
        "version_name": version.get("name") or "", "base_model": version.get("baseModel"), "type": model.get("type"),
        "category": category_for_type(model.get("type")), "creator": _creator(model),
        "nsfw_level": cover_level(version), "stats": _stats(model), "published_at": version.get("publishedAt"),
        "tags": model.get("tags") or [], "trained_words": _words(version), "preview": preview,
        "files": [{key: file[key] for key in ("id", "name", "size", "format", "fp", "primary", "safety")}
                  for file in map(file_json, model_files(version))],
        "versions_count": len(model["modelVersions"]), "paid": _paid(version),
    }


def model_info(raw, rewrite_img=None):
    """ModelInfo of a raw model. rewrite_img: see sanitize_html."""
    return {
        "id": raw["id"], "name": raw.get("name") or "", "type": raw.get("type"),
        "category": category_for_type(raw.get("type")), "creator": _creator(raw), "nsfw": bool(raw.get("nsfw")),
        "nsfw_level": raw.get("nsfwLevel") or 0, "tags": raw.get("tags") or [],
        "description_html": sanitize_html(raw.get("description"), rewrite_img),
        "url": f"{BASE_URL}/models/{raw['id']}", "stats": _stats(raw), "gone": None,
        "versions": [{
            "id": version["id"], "name": version.get("name") or "", "base_model": version.get("baseModel"),
            "published_at": version.get("publishedAt"), "trained_words": _words(version),
            "description_html": sanitize_html(version.get("description"), rewrite_img), "paid": _paid(version),
            "images_count": len(version.get("images") or []), "nsfw_level": version.get("nsfwLevel") or 0,
            "files": [file_json(file) for file in version.get("files") or []],
        } for version in raw.get("modelVersions") or []],
    }


def meta_fields(raw_model, raw_version, raw_file):
    """What sidecar.write_civitai_meta stores beside an installed file."""
    return {
        "sha256": file_json(raw_file)["sha256"], "model_id": raw_model["id"], "version_id": raw_version["id"],
        "model_name": raw_model.get("name"), "version_name": raw_version.get("name"),
        "published_at": raw_version.get("publishedAt"), "trained_words": _words(raw_version),
        "tags": raw_model.get("tags") or [], "base_model": raw_version.get("baseModel"),
        "content_type": raw_model.get("type"), "creator": _creator(raw_model),
        "nsfw_level": cover_level(raw_version), "file_id": raw_file["id"],
    }


def cover_level(raw_version):
    """Level of the first picture, because that one is shown. The level of a version is the sum of all its pictures."""
    images = raw_version.get("images") or []
    return image_level(images[0]) if images else raw_version.get("nsfwLevel") or 0


def _creator(model):
    return (model.get("creator") or {}).get("username")


def _stats(model):
    stats = model.get("stats") or {}
    return {"downloads": stats.get("downloadCount") or 0, "likes": stats.get("thumbsUpCount") or 0}


def _words(version):
    words = (word.strip(" ,\r\n\t") for word in version.get("trainedWords") or [] if isinstance(word, str))
    return list(dict.fromkeys(word for word in words if word))


def _paid(version):
    return bool(version.get("paidAccess")) or version.get("availability") == "EarlyAccess"


# ---------------------------------------------------------------- example images

_LEVELS = {"None": 1, "Soft": 2, "Mature": 4, "X": 8}


def image_level(raw):
    """1 = for everyone, 2, 4 = adult, 8, 16. The image endpoint has the number under another name."""
    level = raw.get("browsingLevel", raw.get("nsfwLevel"))
    return level if isinstance(level, int) else _LEVELS.get(level, 0)


def image_json(raw):
    """ImageJSON of a raw image of any endpoint."""
    url = raw.get("url") or ""
    image_id = raw.get("id")
    if image_id is None:
        named = re.search(r"/(\d{1,15})\.\w+$", url)  # /model-versions has the id only as file name
        image_id = int(named[1]) if named else None
    meta = image_meta(raw.get("meta"))
    return {
        "image_id": image_id, "uuid": image_uuid(url), **media_urls(raw), "width": raw.get("width"),
        "height": raw.get("height"), "nsfw_level": image_level(raw),
        "has_meta": meta is not None or bool(raw.get("hasMeta")), "online": True, "saved": False, "meta": meta,
    }


def image_meta(raw):
    """The prompt data of an image in one shape, or None when there is nothing useful in it."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, RecursionError):
            return None
    if isinstance(raw, dict) and isinstance(raw.get("meta"), dict):
        raw = raw["meta"]  # the answer for one imageId: {"id", "meta": {…}}
    if not isinstance(raw, dict):
        return None
    low = {key.lower().replace(" ", ""): value for key, value in raw.items()}

    def text(*names):
        value = next((low[name] for name in names if low.get(name)), None)
        return value.strip() or None if isinstance(value, str) else None

    def number(kind, *names):
        for name in names:
            value = low.get(name)
            if isinstance(value, (int, float, str)) and not isinstance(value, bool):
                try:
                    value = kind(value)
                    if math.isfinite(value):
                        return value
                except (ValueError, OverflowError):
                    pass
        return None

    size = re.fullmatch(r"\s*(\d{1,6})\s*x\s*(\d{1,6})\s*", low["size"]) if isinstance(low.get("size"), str) else None
    sampler = text("sampler", "samplername")
    comfy_sampler, comfy_scheduler = comfy_names(sampler, text("scheduletype", "scheduler"))
    meta = {
        "prompt": text("prompt"), "negative_prompt": text("negativeprompt"), "steps": number(int, "steps"),
        "sampler": sampler, "comfy_sampler": comfy_sampler, "comfy_scheduler": comfy_scheduler,
        "cfg_scale": number(float, "cfgscale", "cfg"), "seed": number(int, "seed"),
        "width": int(size[1]) if size else number(int, "width"),
        "height": int(size[2]) if size else number(int, "height"),
        "model": text("model"), "clip_skip": number(int, "clipskip"),
        "denoise": number(float, "denoisingstrength", "denoise", "hiresdenoising"),
        "hires_upscaler": text("hiresupscaler"), "hires_upscale": number(float, "hiresupscale", "hiresupscaleby"),
        "hires_steps": number(int, "hiressteps"),
    }
    return meta if any(meta[key] is not None for key in ("prompt", "negative_prompt", "steps", "sampler", "seed")) \
        else None


# Names of A1111 and of CivitAI's own generator → ids of ComfyUI (comfy/samplers.py).
_SAMPLERS = {
    "euler": "euler", "euler a": "euler_ancestral", "lms": "lms", "heun": "heun", "dpm2": "dpm_2",
    "dpm2 a": "dpm_2_ancestral", "dpm++ 2s a": "dpmpp_2s_ancestral", "dpm++ 2m": "dpmpp_2m", "dpm++ sde": "dpmpp_sde",
    "dpm++ 2m sde": "dpmpp_2m_sde", "dpm++ 2m sde heun": "dpmpp_2m_sde_heun", "dpm++ 3m sde": "dpmpp_3m_sde",
    "dpm fast": "dpm_fast", "dpm adaptive": "dpm_adaptive", "ddim": "ddim", "unipc": "uni_pc", "lcm": "lcm",
    "deis": "deis", "ddpm": "ddpm", "er sde": "er_sde", "res multistep": "res_multistep",
}
_SAMPLER_IDS = {*_SAMPLERS.values(), "euler_cfg_pp", "euler_ancestral_cfg_pp", "heunpp2", "exp_heun_2_x0",
                "exp_heun_2_x0_sde", "dpmpp_2s_ancestral_cfg_pp", "dpmpp_sde_gpu", "dpmpp_2m_cfg_pp",
                "dpmpp_2m_sde_gpu", "dpmpp_2m_sde_heun_gpu", "dpmpp_3m_sde_gpu", "ipndm", "ipndm_v",
                "res_multistep_cfg_pp", "res_multistep_ancestral", "res_multistep_ancestral_cfg_pp",
                "gradient_estimation", "gradient_estimation_cfg_pp", "seeds_2", "seeds_3", "sa_solver",
                "sa_solver_pece", "uni_pc_bh2"}
_SCHEDULERS = {"karras": "karras", "exponential": "exponential", "sgm uniform": "sgm_uniform", "simple": "simple",
               "normal": "normal", "uniform": "normal", "ddim": "ddim_uniform", "beta": "beta",
               "kl optimal": "kl_optimal", "linear quadratic": "linear_quadratic"}
_SCHEDULER_IDS = {*_SCHEDULERS.values()}


def comfy_names(sampler, scheduler=None):
    """("DPM++ 2M Karras", None) → ("dpmpp_2m", "karras"). None for a name that ComfyUI does not have."""
    name = (sampler or "").strip().lower()
    schedule = (scheduler or "").strip().lower()
    if name in _SAMPLER_IDS:
        comfy = name
    else:
        if name not in _SAMPLERS:
            stem, _, last = name.rpartition(" ")
            if last in ("karras", "exponential"):
                name, schedule = stem, schedule or last
        comfy = _SAMPLERS.get(name)
    return comfy, schedule if schedule in _SCHEDULER_IDS else _SCHEDULERS.get(schedule)
