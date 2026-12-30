"""The HTTP interface: the manager page, its files and the JSON API below /lmp/.

ComfyUI adds every route a second time below /api; that is the address the page uses.
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import re
from pathlib import Path

from aiohttp import web

from . import __version__
from .civitai import parse_ref
from .config import CATEGORIES
from .downloader import default_root_index
from .examples import free_space
from .library import GROUPS
from .util import MEDIA_MIME, LmpError, sniff_media, split_folder

log = logging.getLogger("lora_manager_plus")

WEB = Path(__file__).resolve().parents[1] / "web" / "manager"
STATIC_MIME = {".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml", ".png": "image/png",
               ".webp": "image/webp"}
_STATIC = re.compile(r"(?:(?P<stamp>v[0-9a-f]{12})/)?(?P<file>(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+(?P<ext>\.[a-z]+))")

CIVITAI_MEDIA = "https://*.civitai.com https://*.civitai.red https://*.civitai.green"
PAGE_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    f"img-src 'self' data: blob: {CIVITAI_MEDIA}; media-src 'self' blob: {CIVITAI_MEDIA}; connect-src 'self'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'self'")
FOREVER = "private, max-age=31536000, immutable"
NO_STORE = {"Cache-Control": "no-store"}
MEDIA_HEADERS = {"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox"}

COMPRESS_FROM = 2048
MAX_PAGE = 200
MAX_UPLOAD = 80 * 1024 * 1024
MAX_NOTES = 50_000
MAX_WORDS = 500
# Allowed for everybody who may look: these change no file and no setting.
_FOR_READERS = ("workflow/", "civitai/", "access/login", "access/logout")


def register(routes, services):
    """Add everything to an aiohttp RouteTableDef."""
    api = Api(services)
    routes.get("/loras-plus")(page)
    routes.get("/loras-plus/static/{path:.+}")(static)
    for method, path, handler in api.table():
        routes.route(method, f"/lmp/{path}")(api.wrap(path, handler))


# ---------------------------------------------------------------- the page

async def page(request):
    html = await asyncio.to_thread(_index_html)
    return web.Response(text=html, content_type="text/html", headers={
        "Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff", "Content-Security-Policy": PAGE_CSP})


def _index_html():
    # A new stamp after an update makes the browser fetch all files again; otherwise it asks for none.
    state = [f"{path.relative_to(WEB)}|{info.st_size}|{info.st_mtime_ns}"
             for path in sorted(WEB.rglob("*.*")) for info in (path.stat(),)]
    stamp = hashlib.sha256("\n".join(state).encode()).hexdigest()[:12]
    return (WEB / "index.html").read_text("utf-8").replace("{{V}}", stamp)


async def static(request):
    match = _STATIC.fullmatch(request.match_info["path"])
    mime = match and STATIC_MIME.get(match["ext"])
    path = WEB / match["file"] if mime else None
    if not path or not await asyncio.to_thread(path.is_file):
        return failure(LmpError("not_found", status=404))
    return web.FileResponse(path, headers={
        "Content-Type": f"{mime}; charset=utf-8" if mime.startswith("text/") else mime,
        "Cache-Control": FOREVER if match["stamp"] else "no-cache", "X-Content-Type-Options": "nosniff"})


# ---------------------------------------------------------------- answers

def success(data):
    body = json.dumps({"ok": True, **data}, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "replace")
    response = web.Response(body=body, content_type="application/json", charset="utf-8", headers=NO_STORE,
                            zlib_executor_size=16 * 1024)
    if len(body) > COMPRESS_FROM:
        response.enable_compression()
    return response


def failure(error):
    return web.json_response({"ok": False, "error": error.code, "message": error.message, "params": error.params},
                             status=error.status, headers=NO_STORE)


async def media(path, forever):
    """A picture or video from the disk. Never anything that a browser could run."""
    kind = await asyncio.to_thread(_kind_of, path)
    if kind is None:
        raise LmpError("not_found", status=404)
    return web.FileResponse(path, headers={
        **MEDIA_HEADERS, "Content-Type": MEDIA_MIME[kind], "Cache-Control": FOREVER if forever else "no-cache"})


def _kind_of(path):
    try:
        with open(path, "rb") as f:
            return sniff_media(f.read(32))
    except OSError:
        return None


# ---------------------------------------------------------------- questions

def bad_request(what):
    return LmpError("bad_request", f"{what} is missing or invalid", params={"field": what})


def flag(query, name, default=False):
    value = query.get(name, "")
    if value == "":
        return default
    if value.lower() not in ("1", "true", "0", "false"):
        raise bad_request(name)
    return value.lower() in ("1", "true")


def number(query, name, default, low, high):
    value = query.get(name, "")
    if value == "":
        return default
    if not re.fullmatch(r"\d{1,9}", value, re.ASCII):
        raise bad_request(name)
    return min(high, max(low, int(value)))


def field(body, name, kind, default=...):
    """body[name], checked. kind: int (an id or a number from 0), bool, str. A missing or null value is `default`."""
    value = body.get(name)
    if value is None and default is not ...:
        return default
    if type(value) is not kind or (kind is int and not 0 <= value < 2 ** 53):
        raise bad_request(name)
    return value


def many(body, name, kind, default=...):
    """A list with at least one item, each of the given kind."""
    value = body.get(name)
    if value is None and default is not ...:
        return default
    if not isinstance(value, list) or not value or any(type(item) is not kind for item in value):
        raise bad_request(name)
    return value


def strength(body, name):
    value = body.get(name)
    if value is not None and (type(value) not in (int, float) or not abs(value) <= 100):
        raise bad_request(name)
    return value


def words(body, name):
    """A list of texts without empty and repeated ones; None: as on CivitAI."""
    value = body.get(name)
    if value is None:
        return None
    if not isinstance(value, list) or len(value) > MAX_WORDS or any(type(item) is not str for item in value):
        raise bad_request(name)
    return list(dict.fromkeys(item.strip() for item in value if item.strip()))


class Api:
    def __init__(self, services):
        self.services = services

    def table(self):
        """(method, path below /lmp/, handler). A GET handler takes the request, a POST handler also its JSON."""
        model, page_of = "models/{id:[0-9a-f]{24}}", "info/{mid:[0-9]{1,15}}"
        return [
            ("GET", "config", self.config),
            ("POST", "access/login", self.login),
            ("POST", "access/logout", self.logout),
            ("POST", "access/password", self.password),
            ("POST", "settings", self.settings),

            ("GET", "models", self.models),
            ("GET", "models/ids", self.model_ids),
            ("GET", "models/cards", self.model_cards),
            ("POST", "models/bulk", self.bulk),
            ("POST", "models/delete-info", self.delete_info),
            ("POST", "models/delete", self.delete),
            ("POST", "models/move", self.move),
            ("GET", model, self.model),
            ("GET", f"{model}/preview", self.preview),
            ("POST", f"{model}/update", self.update),
            ("POST", f"{model}/rename", self.rename),
            ("POST", f"{model}/link", self.link),
            ("POST", f"{model}/cover", self.cover),
            ("GET", "folders", self.folders),
            ("POST", "folders/create", self.create_folder),
            ("POST", "folders/rename", self.rename_folder),
            ("POST", "folders/remove", self.remove_folder),
            ("GET", "facets", self.facets),
            ("POST", "scan", self.scan),

            ("POST", "repair", self.repair),
            ("POST", "repair/estimate", self.estimate),
            ("POST", "updates/check", self.check_updates),
            ("POST", "duplicates/scan", self.scan_duplicates),
            ("GET", "duplicates", self.duplicates),
            ("GET", "tasks", self.tasks),
            ("POST", "tasks/{id}/cancel", self.cancel_task),

            ("GET", "civitai/enums", self.enums),
            ("GET", "civitai/search", self.search),
            ("POST", "civitai/parse", self.parse),
            ("GET", page_of, self.info),
            ("GET", f"{page_of}/images/{{vid:[0-9]{{1,15}}}}", self.images),
            ("GET", f"{page_of}/media/{{vid}}/{{file}}", self.example),
            ("GET", f"{page_of}/media/{{vid}}/thumbs/{{file}}", self.example_thumb),
            ("GET", f"{page_of}/desc/{{file}}", self.description_picture),
            ("POST", f"{page_of}/save", self.save),
            ("POST", f"{page_of}/delete-local", self.delete_local),

            ("GET", "favorites", self.favorites),
            ("POST", "favorites/set", self.set_favorite),
            ("GET", "downloads", self.downloads),
            ("POST", "downloads/resolve", self.resolve),
            ("POST", "downloads/add", self.add_downloads),
            ("POST", "downloads/retry-all", self.retry_all),
            ("POST", "downloads/clear-done", self.clear_done),
            ("POST", "downloads/cancel-all", self.cancel_all),
            ("POST", "downloads/{id}/retry", self.retry),
            ("POST", "downloads/{id}/cancel", self.cancel),
            ("GET", "storage", self.storage),
            ("POST", "storage/cleanup", self.clean_up),

            ("POST", "workflow/active", self.active),
            ("POST", "workflow/send-loras", self.send_loras),
            ("POST", "workflow/send-prompt", self.send_prompt),
            ("POST", "workflow/ack", self.ack),
            ("*", "{path:.*}", self.unknown),
        ]

    def wrap(self, path, handler):
        """What every call has in common: who may do it, reading the body, and the shape of the answer."""
        async def handle(request):
            try:
                await self.services.ready()
                self._admit(request, path)
                if request.method == "POST":
                    answer = await handler(request, await self._body(request))
                else:
                    answer = await handler(request)
                return answer if isinstance(answer, web.StreamResponse) else success(answer or {})
            except LmpError as error:
                return failure(error)
            except web.HTTPRequestEntityTooLarge:
                return failure(LmpError("file_too_large", status=413))
            except Exception:
                log.exception("%s /lmp/%s failed", request.method, path)
                return failure(LmpError("internal", status=500))

        return handle

    def _admit(self, request, path):
        state = self.services.access.state(request)
        reading = request.method in ("GET", "HEAD")
        if not reading:
            # Other web pages can send neither this header nor JSON without asking the server first.
            kind = "multipart/form-data" if path.endswith("/cover") else "application/json"
            if request.headers.get("X-LMP") != "1" or request.content_type not in ("application/json", kind):
                raise LmpError("bad_origin", status=403)
        if state == "login" and path not in ("config", "access/login"):
            raise LmpError("login_needed", status=401)
        if reading or path.startswith(_FOR_READERS):
            return
        if state == "readonly":
            raise LmpError("read_only", status=403)
        if not self.services.owner:
            raise LmpError("another_instance", status=409)

    async def _body(self, request):
        if request.content_type != "application/json":
            return {}
        try:
            body = await request.json()
        except ValueError:
            raise LmpError("bad_request", "the body is not JSON") from None
        if not isinstance(body, dict):
            raise LmpError("bad_request", "the body is not a JSON object")
        return body

    async def unknown(self, request, body=None):
        raise LmpError("not_found", "no such address", status=404)

    # ------------------------------------------------------------ program

    async def config(self, request):
        services, env = self.services, self.services.env
        state = services.access.state(request)
        if state == "login":
            return {"version": __version__, "access": state}
        settings = services.settings.public()
        if state != "full":
            settings["proxy"] = ""  # its address may hold a password

        def look_at_disk():
            return services.examples.dir(), free_space(env.models_dir)

        examples_dir, free = await asyncio.to_thread(look_at_disk)
        source = services.settings.api_key()[1]
        return {
            "version": __version__, "access": state, "has_password": bool(services.settings.access),
            "port": env.port, "settings": settings, "has_api_key": source is not None, "api_key_source": source,
            "categories": [self._category(key) for key in env.category_keys()],
            "external_media_blocked": env.external_media_blocked, "comfy_open": bool(env.clients()),
            "models_dir_free": free, "examples_dir": examples_dir,
        }

    def _category(self, key):
        roots = self.services.env.roots(key)
        label, english = CATEGORIES[key]
        return {
            "key": key, "label": label, "label_en": english, "default_root": default_root_index(roots, key),
            "roots": [{"index": i, "name": os.path.basename(root), "path": root} for i, root in enumerate(roots)],
        }

    async def login(self, request, body):
        access = self.services.access
        token = await access.login(body.get("password"), request)
        response = success({})
        access.set_cookie(response, request, token)
        return response

    async def logout(self, request, body):
        access = self.services.access
        await access.logout(request.cookies.get(access.cookie))
        response = success({})
        response.del_cookie(access.cookie, path="/")
        return response

    async def password(self, request, body):
        """The other browsers have to sign in again; this one stays signed in."""
        access = self.services.access
        token = await access.set_password(body.get("new"), body.get("current"))
        response = success({})
        if token:
            access.set_cookie(response, request, token)
        else:
            response.del_cookie(access.cookie, path="/")
        return response

    async def settings(self, request, body):
        await self.services.change_settings(field(body, "patch", dict))
        source = self.services.settings.api_key()[1]
        return {"settings": self.services.settings.public(), "has_api_key": source is not None,
                "api_key_source": source}

    # ------------------------------------------------------------ library

    def _filters(self, query):
        return {
            "folder": query.get("folder", ""), "by": self._by(query), "recursive": flag(query, "recursive", True),
            "search": query.get("search", ""), "stem": query.get("stem", ""),
            "base_models": query.getall("base_model", ()), "tags": query.getall("tag", ()),
            "tag_mode": query.get("tag_mode", "all"),
            **{name: flag(query, name)
               for name in ("favorites", "updates", "outdated", "examples_missing", "missing_info")},
        }

    def _by(self, query):
        """What the paths in `folder` are: folders, or authors or kinds below base models."""
        by = query.get("by", "folder")
        if by not in ("folder", *GROUPS):
            raise bad_request("by")
        return by

    async def _find(self, request):
        """(category, matching entries in order) of GET models and GET models/ids."""
        library, query = self.services.library, request.query
        category = query.get("category")
        await library.ensure(category)
        return category, library.query(category, sort=query.get("sort", "published"), order=query.get("order", "desc"),
                                       **self._filters(query))

    async def models(self, request):
        library, query = self.services.library, request.query
        category, entries = await self._find(request)
        size = number(query, "page_size", self.services.settings.get("page_size"), 1, MAX_PAGE)
        pages = max(1, math.ceil(len(entries) / size))
        page = number(query, "page", 1, 1, pages)
        return {
            "items": [library.to_card(entry) for entry in entries[(page - 1) * size:page * size]],
            "total": len(entries), "page": page, "pages": pages, "scanning": library.scanning(category),
            **await self._incomplete(category),
        }

    async def model_ids(self, request):
        _, entries = await self._find(request)
        return {"ids": [entry.id for entry in entries]}

    async def model_cards(self, request):
        """The cards of a list that is shown already, in its order."""
        return {"items": [self.services.library.to_card(entry) for entry in self._known(request.query.getall("id", ()))],
                **await self._incomplete(request.query.get("category"))}

    async def _incomplete(self, category):
        """How many models of a category the page offers to complete."""
        repair = self.services.repair
        return {"unmatched": await repair.unmatched(category), "to_import": repair.to_import(category)}

    def _entry(self, request):
        """The page may still show a model as it was before another window renamed or moved it."""
        return self.services.library.find(request.match_info["id"])

    def _known(self, ids):
        """The entries of these models. Those that were deleted since are left out."""
        found = {}
        for id in ids:
            with contextlib.suppress(LmpError):
                entry = self.services.library.find(id)
                found[entry.id] = entry
        return list(found.values())

    def _entries(self, body):
        """The chosen models of a request, at least one."""
        entries = self._known(many(body, "ids", str))
        if not entries:
            raise LmpError("not_found", status=404)
        return entries

    def _scope(self, body):
        """{"ids": […]} or {"category", "folder"} of the things to work on."""
        if body.get("ids") is not None:
            return {"ids": [entry.id for entry in self._entries(body)]}
        return {"category": field(body, "category", str), "folder": field(body, "folder", str, "")}

    async def _detail(self, entry):
        return {"model": await asyncio.to_thread(self.services.library.detail, entry)}

    async def model(self, request):
        return await self._detail(self._entry(request))

    async def preview(self, request):
        """A small picture, also for a video; with full=1 the file itself."""
        path = self._entry(request).preview
        if path and not flag(request.query, "full"):
            path = await self.services.thumbs.cover(path)
        if not path:
            raise LmpError("not_found", status=404)
        return await media(path, forever="v" in request.query)

    async def update(self, request, body):
        entry = self._entry(request)
        patch = {}
        for name in ("tags", "trigger_words"):
            if name in body:
                patch["trained_words" if name == "trigger_words" else name] = words(body, name)
        for name in ("strength_model", "strength_clip"):
            if name in body:
                patch[name] = strength(body, name)
        if "base_model" in body:
            patch["base_model"] = field(body, "base_model", str, "").strip()[:100] or None
        if "notes" in body:
            patch["notes"] = field(body, "notes", str, None)
            if len(patch["notes"] or "") > MAX_NOTES:
                raise bad_request("notes")
        favorite = field(body, "favorite", bool, None)
        if patch:
            entry = await self.services.fileops.edit(entry, lambda meta: patch)
        if favorite is not None:
            await asyncio.to_thread(self.services.favorites.set, entry, favorite)
        return await self._detail(entry)

    async def rename(self, request, body):
        return await self._detail(await self.services.fileops.rename(self._entry(request), field(body, "name", str)))

    async def link(self, request, body):
        return await self._detail(await self.services.repair.link(self._entry(request), field(body, "ref", str)))

    async def cover(self, request, body):
        entry = self._entry(request)
        if request.content_type == "application/json":
            entry = await self.services.set_example_as_cover(
                entry, field(body, "version_id", int), field(body, "image_id", int))
        else:
            with self.services.temp_folder() as folder:
                path = os.path.join(folder, "cover")
                await _receive_file(request, path)
                entry = await self.services.fileops.set_cover(entry, path)
        return await self._detail(entry)

    async def bulk(self, request, body):
        entries = self._entries(body)
        patch = {}
        if "base_model" in body:
            patch["base_model"] = field(body, "base_model", str, "").strip()[:100] or None
        return await self.services.edit_many(
            entries, patch, words(body, "add_tags") or [], words(body, "remove_tags") or [],
            field(body, "favorite", bool, None))

    async def delete_info(self, request, body):
        return await self.services.delete_info(self._entries(body))

    async def delete(self, request, body):
        services, entries = self.services, self._entries(body)
        permanent = set(many(body, "permanent", str) if body.get("permanent") else ())
        versions = set(many(body, "examples", int) if body.get("examples") else ())
        keep = field(body, "keep", str, None)
        keep = keep and services.library.find(keep)
        # Several at once are fine: FileOps does them one after the other.
        task = services.tasks.start(
            "delete", lambda task: services.delete(entries, permanent, versions, task, keep), exclusive=False)
        return {"task": task.as_dict()}

    async def move(self, request, body):
        services, entries = self.services, self._entries(body)
        root_index, folder = field(body, "root_index", int), field(body, "folder", str, "")
        use_template = field(body, "use_template", bool, False)
        split_folder(folder)  # a bad name is an answer now, not a problem of every file later
        task = services.tasks.start("file_ops", lambda task: services.fileops.move(
            entries, root_index, folder, use_template, task=task))
        return {"task": task.as_dict()}

    async def folders(self, request):
        category = request.query.get("category")
        await self.services.library.ensure(category)
        return self.services.library.folders(category, self._by(request.query))

    async def create_folder(self, request, body):
        return {"folder": await self.services.fileops.create_folder(
            self._known_category(body), field(body, "root_index", int), field(body, "folder", str))}

    async def rename_folder(self, request, body):
        folder, moved = await self.services.fileops.rename_folder(
            self._known_category(body), field(body, "folder", str), field(body, "name", str))
        return {"folder": folder, "moved": moved}

    async def remove_folder(self, request, body):
        await self.services.fileops.remove_folder(self._known_category(body), field(body, "folder", str))
        return {}

    async def facets(self, request):
        return self.services.library.facets(request.query.get("category"), **self._filters(request.query))

    async def scan(self, request, body):
        library, category = self.services.library, self._known_category(body)
        task = self.services.tasks.start(
            "scan", lambda task: library.scan(category, force=True, task=task), exclusive=False)
        return {"task": task.as_dict()}

    def _known_category(self, body, default=...):
        category = field(body, "category", str, default)
        if category is not default and category not in self.services.env.category_keys():
            raise LmpError("unknown_category", params={"category": category[:40]})
        return category

    # ------------------------------------------------------------ long work

    async def repair(self, request, body):
        return {"row_id": await self.services.repair.start(**self._scope(body), **self._choice(body))}

    async def estimate(self, request, body):
        found = await self.services.repair.estimate(**self._scope(body), **self._choice(body))
        return {"models": found["models"], "others": found["others"], "in_work": found["in_work"],
                "waits_for": found["waits_for"],
                "bytes_per_model": found["known_bytes_per_model"], "free": found["free"]}

    def _choice(self, body):
        """Which models of the scope, and how."""
        return {name: field(body, name, bool, False) for name in ("unmatched", "to_import", "full")}

    async def check_updates(self, request, body):
        return {"task": self.services.check_updates(**self._scope(body)).as_dict()}

    async def scan_duplicates(self, request, body):
        return {"task": self.services.fileops.duplicates_scan(self._known_category(body)).as_dict()}

    async def duplicates(self, request):
        return {"groups": await self.services.fileops.duplicates(request.query.get("category"))}

    async def tasks(self, request):
        return {"tasks": [task.as_dict() for task in self.services.tasks.list()]}

    async def cancel_task(self, request, body):
        self.services.tasks.cancel(request.match_info["id"])

    # ------------------------------------------------------------ CivitAI

    async def enums(self, request):
        return await self.services.client.enums()

    async def search(self, request):
        query = request.query
        by = query.get("by", "name")
        if by not in ("name", "user", "tag"):
            raise bad_request("by")
        return await self.services.search(
            query=query.get("query", ""), by=by, types=query.getall("type", ()),
            base_models=query.getall("base_model", ()), category=query.get("category", ""), sort=query.get("sort", ""),
            period=query.get("period", ""), cursor=query.get("cursor"), limit=number(query, "limit", 50, 1, 100))

    async def parse(self, request, body):
        return await self._reference(field(body, "text", str))

    async def _reference(self, text):
        found = parse_ref(text)
        if found is None:
            raise LmpError("bad_ref")
        return await self.services.find(found)

    async def info(self, request):
        version = request.query.get("version", "")
        if version and not re.fullmatch(r"[0-9]{1,15}", version):
            raise bad_request("version")
        return await self.services.model_page(
            int(request.match_info["mid"]), int(version) if version else None, flag(request.query, "refresh"),
            save=self.services.access.state(request) == "full")

    async def images(self, request):
        return await self.services.model_images(int(request.match_info["mid"]), int(request.match_info["vid"]))

    async def example(self, request, thumb=False):
        info = request.match_info
        path = await asyncio.to_thread(self.services.examples.media_path, info["mid"], info["vid"], info["file"], thumb)
        return await media(path, forever=True)

    async def example_thumb(self, request):
        return await self.example(request, thumb=True)

    async def description_picture(self, request):
        info = request.match_info
        path = await asyncio.to_thread(self.services.examples.desc_path, info["mid"], info["file"])
        return await media(path, forever=True)

    async def save(self, request, body):
        versions = body.get("versions")
        if versions != "all":
            versions = many(body, "versions", int)
        return {"row_id": await self.services.downloads.save(int(request.match_info["mid"]), versions)}

    async def delete_local(self, request, body):
        await self.services.examples.delete_version(int(request.match_info["mid"]), field(body, "version_id", int))

    # ------------------------------------------------------------ favourites

    async def favorites(self, request):
        return {"items": await self.services.favorite_items()}

    async def set_favorite(self, request, body):
        """The page sends the state it wants: a heart that is out of date must not turn the present one around."""
        info = {"model_id": field(body, "model_id", int), "nsfw_level": field(body, "nsfw_level", int, 0),
                **{name: field(body, name, str, None) for name in ("name", "type", "creator", "base_model", "thumb_url")}}
        value = field(body, "favorite", bool)
        await asyncio.to_thread(self.services.favorites.set, info, value)
        return {"favorite": value}

    # ------------------------------------------------------------ downloads

    async def downloads(self, request):
        rev = request.query.get("rev", "")
        return self.services.download_rows(int(rev) if re.fullmatch(r"[0-9]{1,15}", rev) else None)

    async def resolve(self, request, body):
        if "ref" in body:
            wanted = await self._reference(field(body, "ref", str))
        else:
            wanted = {"model_id": field(body, "model_id", int), "version_id": field(body, "version_id", int, None)}
        return await self.services.downloads.resolve(
            **wanted, file_id=field(body, "file_id", int, None), category=field(body, "category", str, None))

    async def add_downloads(self, request, body):
        items = [{
            "model_id": field(item, "model_id", int), "version_id": field(item, "version_id", int, None),
            "file_id": field(item, "file_id", int, None), "confirm_unsafe": field(item, "confirm_unsafe", bool, False),
        } for item in many(body, "items", dict)]
        return await self.services.downloads.add(
            items, field(body, "category", str, None), field(body, "root_index", int, None),
            field(body, "folder", str, None))

    async def retry(self, request, body):
        await self.services.downloads.retry(request.match_info["id"])

    async def cancel(self, request, body):
        await self.services.downloads.cancel(request.match_info["id"])

    async def retry_all(self, request, body):
        await self.services.downloads.retry_all()

    async def clear_done(self, request, body):
        await self.services.downloads.clear_done()

    async def cancel_all(self, request, body):
        await self.services.downloads.cancel_all()

    # ------------------------------------------------------------ storage

    async def storage(self, request):
        return await self.services.storage()

    async def clean_up(self, request, body):
        return await self.services.clean_up({
            (field(item, "model_id", int), field(item, "version_id", int)) for item in many(body, "versions", dict)})

    # ------------------------------------------------------------ the open workflow

    async def active(self, request, body):
        return {"messages": self.services.workflow.active(body.get("client_id"))}

    async def ack(self, request, body):
        return {"in_time": self.services.workflow.ack(field(body, "request_id", str), body)}

    async def send_loras(self, request, body):
        mode = field(body, "mode", str, "append")
        if mode not in ("append", "replace"):
            raise bad_request("mode")
        entries = [self._lora(item) for item in many(body, "items", dict)]
        return await self.services.workflow.send(
            "lmp.loras", {"mode": mode, "node_id": _node_id(body), "entries": entries})

    def _lora(self, item):
        """One line of the node's list. Without a strength in the request the saved one counts, else 1."""
        entry = self.services.library.find(field(item, "id", str))
        if entry.category != "loras":
            raise LmpError("bad_category", params={"category": entry.category})
        if entry.offline:
            raise LmpError("root_offline", status=409, params={"name": entry.root})
        model, clip = strength(item, "strength_model"), strength(item, "strength_clip")
        if model is None:
            model, clip = entry.meta["strength_model"], entry.meta["strength_clip"]
        model = 1 if model is None else model
        return {"name": self.services.library.syntax_name(entry), "strength_model": model,
                "strength_clip": model if clip is None else clip, "title": entry.meta["model_name"] or entry.stem}

    async def send_prompt(self, request, body):
        """Prompt and parameters first. The LoRAs follow when that worked or waits for the tab; their answer is "loras"."""
        workflow = self.services.workflow
        loras = [self._lora({"id": id}) for id in field(body, "lora_ids", list, [])]
        answer = await workflow.send("lmp.prompt", {
            "prompt": field(body, "prompt", str, ""), "negative_prompt": field(body, "negative_prompt", str, ""),
            "params": field(body, "params", dict, {}), "node_id": _node_id(body)})
        added = None
        if loras and answer["status"] in ("done", "waiting"):
            added = await workflow.send("lmp.loras", {"mode": "append", "node_id": None, "entries": loras},
                                        patient=answer["status"] == "done")
        return {**answer, "loras": added}


def _node_id(body):
    """The id that lmp.js gave a candidate: a text or a number."""
    value = body.get("node_id")
    if value is not None and type(value) not in (str, int):
        raise bad_request("node_id")
    return value


async def _receive_file(request, path):
    """Write the first file of a multipart form."""
    form = await request.multipart()
    part = await form.next()
    while part is not None and not part.filename:
        part = await form.next()
    if part is None:
        raise bad_request("file")
    size = 0
    with open(path, "wb") as f:
        while chunk := await part.read_chunk(256 * 1024):
            size += len(chunk)
            if size > MAX_UPLOAD:
                raise LmpError("file_too_large", status=413, params={"max": MAX_UPLOAD})
            await asyncio.to_thread(f.write, chunk)
