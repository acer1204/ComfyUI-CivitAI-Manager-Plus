"""Builds and connects all parts of the manager, and holds what needs several of them at once."""

import asyncio
import logging
import os
import tempfile
import time

from . import civitai
from .access import Access
from .activity import Activity
from .civitai import CivitaiClient
from .config import Settings
from .db import MEMORY, Database
from .downloader import Downloads
from .examples import Examples
from .favorites import Favorites, file_key
from .fileops import FileOps
from .hashing import Hasher
from .library import Library
from .repair import Repair
from .tasks import TaskManager
from .thumbs import Thumbs
from .updates import Updates
from .util import InstanceLock, LmpError
from .workflow import WorkflowLink

log = logging.getLogger("lora_manager_plus")

STALE_SECONDS = 24 * 3600         # saved texts older than this are worth a question to CivitAI
MAX_COVER = 80 * 1024 * 1024
TAKE_OVER_SECONDS = 5


class Services:
    """Every request awaits ready() first; the first call starts everything.

    Two ComfyUIs can run with the same user folder. Only one of them, the owner, may change things. The
    others get an empty database of their own, so that the same download never continues twice, and take
    over when the owner is gone.
    """

    def __init__(self, env, **addresses):
        """addresses: base_url and media_hosts of CivitaiClient, for tests."""
        self.env = env
        self.workflow = WorkflowLink(env)
        self.owner = False
        self._addresses = addresses
        self._lock = InstanceLock(os.path.join(env.data_dir, "lmp.lock"))
        self._turn = asyncio.Lock()
        self._built = False    # the parts exist, so there is something to close
        self._running = False  # and all of them have started
        self._starting = None

    # ------------------------------------------------------------ life

    async def claim(self):
        """Take the data folder at once. A second copy of this pack in the same ComfyUI would lock out the page."""
        try:
            await asyncio.to_thread(self._lock.acquire)
        except OSError:
            pass  # ready() tries again and says why

    def start_soon(self):
        """Start in the background. Unfinished downloads continue without anybody opening the page."""
        async def start():
            try:
                await self.ready()
                while not self.owner:  # another ComfyUI is running, or the last one has only just ended
                    await asyncio.sleep(TAKE_OVER_SECONDS)
                    await self.ready()
            except Exception:
                log.exception("the LoRA manager could not start; it tries again with the next request")

        self._starting = asyncio.create_task(start())

    async def ready(self):
        if self._running and self.owner:
            return
        async with self._turn:
            if self._running and self.owner:
                return
            owner = await asyncio.to_thread(self._lock.acquire)
            if self._running:
                if not owner:
                    # The password of the owner counts here too, from the moment it is set.
                    if await asyncio.to_thread(self.settings.reload):
                        self.access.end_sessions()
                    return
                await self._stop()
            self.owner = owner
            try:
                await self._start()
            except BaseException:
                await self._give_up()
                raise

    async def close(self):
        """Unfinished work stays in the database and continues at the next start."""
        if self._starting:
            self._starting.cancel()
            await asyncio.gather(self._starting, return_exceptions=True)
        await self._give_up()

    async def _give_up(self):
        await self._stop()
        self._lock.release()
        self.owner = False

    async def _start(self):
        env = self.env

        def read():
            for category in env.category_keys():
                env.roots(category)  # looks at the disk only once, and network drives can be slow
            return Settings(env.data_dir), Favorites(env.data_dir)

        self.settings, self.favorites = await asyncio.to_thread(read)
        self.db = Database(os.path.join(env.data_dir, "lmp.db") if self.owner else MEMORY)
        self.access = Access(self.settings, self.db, env.port)
        self.client = CivitaiClient(self.settings, **self._addresses)
        self.thumbs = Thumbs(os.path.join(env.data_dir, "thumbs"))
        self.tasks = TaskManager()
        self.activity = Activity(self.db)
        self.hasher = Hasher(self.db, env)
        self.examples = Examples(env, self.db, self.client, self.settings, self.thumbs, self._examples_changed)
        self.examples.older = self._older_pictures
        self.library = Library(env, self.db, self.settings, self.thumbs, self.tasks, self.examples.dir)
        self.updates = Updates(self.db, self.client, self.library, self.tasks)
        self.library.favorites = self.favorites
        self.library.updates_for = self.updates.for_version
        self.library.examples_for = self.examples.state
        self.fileops = FileOps(env, self.library, self.hasher, self.favorites, self.tasks, self.settings, self.thumbs)
        self.downloads = Downloads(env, self.db, self.client, self.settings, self.library, self.examples,
                                   self.activity, self.hasher)
        self.repair = Repair(env, self.db, self.client, self.settings, self.library, self.examples,
                             self.activity, self.hasher, self.fileops)
        self._built = True
        await self.db.open()
        await self.access.start()
        await self.activity.start()
        await self.library.start()
        await self.fileops.recover()
        await self.updates.start()
        await asyncio.to_thread(self.examples.dir)  # the first call tries whether the folder can be written
        await self.examples.start()
        await self.downloads.start()
        await self.repair.resume()
        self._running = True

    async def _stop(self):
        self._running = False
        if not self._built:
            return
        self._built = False
        for part in (self.downloads, self.repair, self.examples, self.client, self.tasks, self.library):
            await part.close()
        self.thumbs.close()
        await self.db.close()

    async def _older_pictures(self, version_id):
        return await self.repair.older_pictures(version_id)

    def _examples_changed(self, version_id):
        self.downloads.examples_changed(version_id)
        self.repair.examples_changed(version_id)

    # ------------------------------------------------------------ settings

    async def change_settings(self, patch):
        folder = patch.get("examples_dir")
        if isinstance(folder, str) and folder.strip():
            patch = {**patch, "examples_dir": await asyncio.to_thread(self.examples.check_dir, folder.strip())}
        async with self._turn:  # each change writes the whole file
            before = self.examples.dir()
            await asyncio.to_thread(self.settings.update, patch)
            if await asyncio.to_thread(self.examples.dir) != before:
                await self.examples.restart()

    # ------------------------------------------------------------ library

    async def edit_many(self, entries, patch, add_tags, remove_tags, favorite):
        """Change user data of several models. patch: for sidecar.write_user_meta."""
        def change(meta):
            if not add_tags and not remove_tags:
                return patch
            tags = [tag for tag in dict.fromkeys([*meta["tags"], *add_tags]) if tag not in remove_tags]
            return {**patch, "tags": tags}

        result = {"updated": [entry.id for entry in entries], "errors": []}
        if patch or add_tags or remove_tags:
            result = await self.fileops.edit_many(entries, change)
        if favorite is not None:
            await asyncio.to_thread(self.favorites.set_many, entries, favorite)
        return result

    def check_updates(self, ids=None, category=None, folder=None):
        """Look for newer versions, and then complete what an older manager has left. Returns the running Task."""
        def then():
            return self.repair.take_over(ids, category, folder)

        return self.updates.check(ids, category, folder, then if self.settings.get("import_on_check") else None)

    async def _look_everywhere(self):
        """What is installed can be in every category. The answer of this moment may still miss new files."""
        for category in self.env.category_keys():
            await self.library.ensure(category, max_age=300)

    async def favorite_items(self):
        """The favourites, newest first, with the files that are installed of them."""
        await self._look_everywhere()
        files = {file_key(entry): entry for category in self.env.category_keys()
                 for entry in self.library.entries(category)}
        items = self.favorites.list()
        for item in items:
            if item["model_id"]:
                entries = self.library.by_model(item["model_id"])
            else:
                entries = [files[item["key"]]] if item["key"] in files else []
            cards = map(self.library.to_card, entries)
            item["installed"] = [_place(entry) for entry in entries]
            shown = next((card for card in cards if card["preview"]), None)
            item["preview"] = shown and shown["preview"]
            if shown and shown["nsfw_level"]:
                item["nsfw_level"] = shown["nsfw_level"]  # the level saved with the favourite is that of thumb_url
        return items

    def download_rows(self, rev):
        """Activity.snapshot, with the present ids of models that were renamed or moved since.

        "nsfw_mode": the present setting. Pages that are open elsewhere learn of a change through this answer.
        """
        snapshot = {**self.activity.snapshot(rev), "nsfw_mode": self.settings.get("nsfw_mode")}
        for row in snapshot["rows"] or ():
            if row["installed_id"]:
                row["installed_id"] = self._present_id(row)
        return snapshot

    def _present_id(self, row):
        try:
            return self.library.find(row["installed_id"]).id
        except LmpError:
            return next((entry.id for entry in self.library.by_version(row["version_id"])), None)

    # ------------------------------------------------------------ deleting

    async def delete_info(self, entries):
        """What the delete dialog shows. Example images are offered when no other file has the same version."""
        going = {entry.id for entry in entries}
        versions = {
            entry.meta["version_id"]: entry for entry in entries
            if entry.meta["version_id"] and entry.meta["model_id"]
            and all(other.id in going for other in self.library.by_version(entry.meta["version_id"]))}
        saved = await self.examples.saved({id: entry.meta["model_id"] for id, entry in versions.items()})
        examples = [{
            "model_id": versions[id].meta["model_id"], "version_id": id, "name": _full_name(versions[id]),
            "count": found["count"], "bytes": found["bytes"], "default": not found["keep"],
        } for id, found in saved.items()]
        return {**await self.fileops.delete_preview(entries), "examples": examples}

    async def delete(self, entries, permanent, versions, task, keep=None):
        """Delete models, each with its example images when its version is in `versions` and no other file has it.

        permanent, keep: see FileOps.delete. task.result: that of FileOps.delete, and
        "kept_examples" [{"version_id", "name", "code", "params"}]: images that could not be deleted.
        """
        kept = []

        async def forget_examples(entry):
            version_id, model_id = entry.meta["version_id"], entry.meta["model_id"]
            if version_id not in versions or not model_id or self.library.by_version(version_id):
                return
            try:
                await self.examples.delete_version(model_id, version_id, entry.id in permanent)
                return
            except LmpError as error:
                problem = error.as_dict()
            except OSError as error:
                log.warning("example images of version %s: %s", version_id, error)
                problem = {"code": "file_error", "params": {"name": _full_name(entry)}}
            except Exception:  # the other models must go all the same
                log.exception("example images of version %s", version_id)
                problem = {"code": "internal", "params": {}}
            kept.append({"version_id": version_id, "name": _full_name(entry), **problem})

        await self.fileops.delete(entries, permanent, task, deleted=forget_examples, keep=keep)
        task.result["kept_examples"] = kept

    # ------------------------------------------------------------ storage

    async def storage(self):
        """Examples.usage, and "blocked": the error because of which nobody can say what is left over, or None."""
        categories = self.env.category_keys()
        # A model that nobody has seen yet must not lose its images.
        await asyncio.gather(*(self.library.scan(category) for category in categories))
        entries = [entry for category in categories for entry in self.library.entries(category)]
        usage = await self.examples.usage(
            {entry.meta["version_id"] for entry in entries},
            {item["model_id"] for item in self.favorites.list()})
        away = await asyncio.to_thread(self._unreachable_root)
        if away:
            return {**usage, "orphans": [], "blocked": LmpError("root_offline", params={"name": away}).as_dict()}
        return {**usage, "blocked": None}

    def _unreachable_root(self):
        """A model folder on a drive that is not there. ComfyUI also lists folders that were never created."""
        for category in self.env.category_keys():
            for root in self.env.roots(category):
                if not os.path.isdir(root) and not os.path.isdir(os.path.dirname(root)):
                    return root
        return None

    async def clean_up(self, pairs):
        """Move example images to the recycle bin, but only those that are left over at this moment."""
        usage = await self.storage()
        if usage["blocked"]:
            raise LmpError(status=409, **usage["blocked"])
        result = {"deleted": [], "errors": []}
        for item in usage["orphans"]:
            model_id, version_id = item["model_id"], item["version_id"]
            if (model_id, version_id) not in pairs or self._is_wanted_again(model_id, version_id):
                continue
            try:
                await self.examples.delete_version(model_id, version_id)
                result["deleted"].append(version_id)
            except LmpError as error:
                result["errors"].append({"version_id": version_id, "name": item["name"], **error.as_dict()})
            except OSError as error:
                log.warning("example images of version %s: %s", version_id, error)
                result["errors"].append({"version_id": version_id, "name": item["name"], "code": "file_error",
                                         "params": {"name": item["name"]}})
        if result["errors"] and not result["deleted"]:
            raise LmpError(status=409, **{key: result["errors"][0][key] for key in ("code", "params")})
        return result

    def _is_wanted_again(self, model_id, version_id):
        """Has somebody downloaded or marked the model since the list was made? A long clean-up takes minutes."""
        examples = self.examples.state(version_id)
        return bool(self.library.by_version(version_id) or self.favorites.is_favorite(model_id)
                    or examples and examples["state"] in ("waiting", "running"))

    # ------------------------------------------------------------ one CivitAI model

    async def model_page(self, model_id, version_id=None, refresh=False, save=True):
        """What the model window shows: the saved texts when there are some, else those of CivitAI.

        "stale": the saved texts are old, or CivitAI could not be asked. refresh asks it and merges the answer.
        save: False for a device that may only read. It sees the merged texts, but causes no write.
        """
        await self._look_everywhere()
        info = await self.examples.load_info(model_id)
        if info is None:
            raw = await self.client.model(model_id, fresh=refresh)
            model = civitai.model_info(raw, lambda src: src if self.client.is_media_url(src) else None)
            return self._with_state("online", {**model, "gone": None}, stale=False)

        unreachable = False
        if refresh or not _has_version(info["model"], version_id):
            save, raw = save and self.owner, None
            try:
                raw = await self.client.model(model_id, fresh=True)
                if save:
                    await self.examples.save_info(raw, None)
            except LmpError as error:
                unreachable = error.code != "not_found"
                if not unreachable and save:
                    await self.examples.mark_gone(model_id)
            info = await self.examples.load_info(model_id, raw)
        yesterday = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - STALE_SECONDS))
        stale = unreachable or (info["saved_at"] < yesterday and not info["gone"])
        return self._with_state("local", info["model"], stale)

    def _with_state(self, source, model, stale):
        for version in model["versions"]:
            version.setdefault("saved_by", None)
            version.setdefault("gone", None)
            version["installed"] = [_place(entry) for entry in self.library.by_version(version["id"])]
            version["examples"] = self.examples.state(version["id"])
        return {"source": source, "model": model, "favorite": self.favorites.is_favorite(model["id"]), "stale": stale}

    async def model_images(self, model_id, version_id):
        images = await self.examples.load_images(model_id, version_id)
        state = self.examples.state(version_id)
        if images is None or (not images and state and state["state"] not in ("done", "none")):
            images = await self.examples.online_images(model_id, version_id)
        return {"images": images, "state": state}

    async def set_example_as_cover(self, entry, version_id, image_id):
        model_id = entry.meta["model_id"]
        if not model_id:
            raise LmpError("no_model_info", status=409, params={"name": entry.file_name})
        images = (await self.model_images(model_id, version_id))["images"]
        image = next((image for image in images if image["image_id"] == image_id), None)
        if image is None:
            raise LmpError("not_found", status=404)
        if image["saved"]:
            file = image["url"].rpartition("/")[2]
            path = await asyncio.to_thread(self.examples.media_path, model_id, version_id, file)
            return await self.fileops.set_cover(entry, path, nsfw_level=image["nsfw_level"])
        with self.temp_folder() as folder:
            path = os.path.join(folder, "cover")
            await self.client.fetch_media(image["url"], path, MAX_COVER)
            return await self.fileops.set_cover(entry, path, nsfw_level=image["nsfw_level"])

    def temp_folder(self):
        return tempfile.TemporaryDirectory(prefix="cover-", dir=self.env.data_dir, ignore_cleanup_errors=True)

    # ------------------------------------------------------------ browsing

    async def search(self, **filters):
        """A page of browse cards that know what is installed."""
        await self._look_everywhere()
        found = await self.client.search(**filters)
        cards = civitai.browse_cards(found["items"], filters["base_models"])
        rows = self.downloads.queued_versions()
        for card in cards:
            entries = self.library.by_version(card["version_id"])
            card.update(
                installed_version=bool(entries), installed_model=bool(self.library.by_model(card["model_id"])),
                maybe_installed=not entries and self._has_same_name(card),
                installed_ids=[entry.id for entry in entries],
                favorite=self.favorites.is_favorite(card["model_id"]), row_id=rows.get(card["version_id"]))
        return {"items": cards, "next_cursor": found["next_cursor"]}

    def _has_same_name(self, card):
        """Is there a file of this name that CivitAI has not been asked about?"""
        return any(not entry.meta["version_id"] for file in card["files"] for entry in self.library.by_filename(file["name"]))

    async def find(self, ref):
        """{"model_id", "version_id"} of an address. The version id is None when the address names none."""
        if ref["model_id"] is None:
            return {**ref, "model_id": (await self.client.version(ref["version_id"]))["modelId"]}
        return ref


def _place(entry):
    return {"id": entry.id, "category": entry.category, "name": entry.stem}


def _full_name(entry):
    return " ".join(filter(None, (entry.meta["model_name"] or entry.stem, entry.meta["version_name"])))


def _has_version(model, version_id):
    return version_id is None or any(version["id"] == version_id for version in model["versions"])
