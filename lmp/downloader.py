"""Model downloads: from one click to a registered model with all its example images.

Every step is stored in the activity row when it happens, so nothing depends on a clean shutdown:
unfinished rows continue at the next start, from the size of their .lmp-part file.
"""

import asyncio
import contextlib
import errno
import functools
import hashlib
import itertools
import logging
import os
import re
import shutil
import time
from types import SimpleNamespace

import aiohttp

from . import civitai, sidecar
from .activity import new_row
from .civitai import in_thread, unbroken
from .fileops import template_parts
from .hashing import autov1
from .util import (LmpError, MAX_COMPONENT, MAX_WINDOWS_PATH, PART_SUFFIX, TMP_SUFFIX, check_new_path, entry_id,
                   folder_after, in_folder, is_model_file, join_inside, no_overwrite_rename, now_str, replace_retry,
                   safe_component, split_folder)

log = logging.getLogger("lora_manager_plus")

BLOCK = 4 * 1024 * 1024
RESERVE = 1024 ** 3                # free space that a download leaves on the drive
MAX_TRIES = 5                      # in a row without getting farther
WAITS = (2, 5, 15, 30)             # seconds before try 2, 3, 4, 5
COVER_TIMEOUT = 30
MAX_COVER = 80 * 1024 * 1024
NETWORK_ERRORS = {"offline", "timeout", "civitai_down", "rate_limited"}


class Downloads:
    def __init__(self, env, db, client, settings, library, examples, activity, hasher):
        self.env = env
        self.db = db
        self.client = client
        self.settings = settings
        self.library = library
        self.examples = examples
        self.activity = activity
        self.hasher = hasher
        self._tasks = {}               # row id → task that works on it
        self._parts = {}               # row id → its _Part, while bytes arrive
        self._made = set()             # folders that downloads made since the start and that hold no model of theirs yet
        self._busy = set()             # row ids that use one of the max_concurrent places
        self._enqueuing = set()        # row ids whose versions do not all have a job yet
        self._adding = asyncio.Lock()  # one add() at a time, so two never reserve the same path
        self._running = False          # between start() and close()
        self._timer = None
        activity.owners["download"] = activity.owners["save"] = self
        library.before_rename.append(self._close_parts)
        library.on_rename.append(self._folder_renamed)

    async def start(self):
        """Continue the unfinished rows. Activity, Library and Examples must be started before."""
        rows = [row for row in self.activity.rows() if row["kind"] in ("download", "save") and row["status"] != "done"]
        sizes = await asyncio.to_thread(lambda: {row["id"]: _size(row["_part"]) for row in rows if row["_part"]})
        for row in rows:
            if row["installed_id"] or row["kind"] == "save":
                self._launch(row, self._fetch_examples)
                continue
            self.activity.patch(row["id"], received=sizes[row["id"]], speed=0, eta=None)
            if row["status"] == "running":
                self.activity.patch(row["id"], status="queued", phase=None)
        self._running = True
        self._schedule()

    async def close(self):
        self._running = False
        self._schedule()
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------ what the page asks

    async def resolve(self, model_id, version_id=None, file_id=None, category=None):
        """Where a version would go and what its files are, for the panel "other folder"."""
        model = await self.client.model(model_id)
        version = find_version(model, version_id)
        category = self._category(model, category)
        files = await self._describe_files(model, version, category)
        chosen = next((f for f in files if f["id"] == file_id), files[0])
        roots = self.env.roots(category)
        return {
            "model_id": model["id"], "version_id": version["id"], "name": model["name"],
            "version_name": version["name"], "type": model["type"], "category": category,
            "roots": [{"index": i, "name": os.path.basename(root), "path": root} for i, root in enumerate(roots)],
            "root_index": default_root_index(roots, category),
            "folder": self._auto_folder(model, version),
            "files": files, "file_id": chosen["id"],
        }

    async def add(self, items, category=None, root_index=None, folder=None):
        """Queue versions. One item with several files and no file_id comes back under "choose"."""
        result = {"added": [], "skipped": [], "multi_file": [], "choose": []}
        models = {}
        if len(items) > 1:
            found = await self.client.models_by_ids(sorted({item["model_id"] for item in items}))
            models = {model["id"]: model for model in found}
        async with self._adding:
            for item in items:
                try:
                    model = models.get(item["model_id"]) or await self.client.model(item["model_id"])
                    version = find_version(model, item.get("version_id"))
                    await self._add_one(result, item, len(items) == 1, model, version, category, root_index, folder)
                except LmpError as error:
                    # One bad item does not stop the others.
                    if len(items) == 1 and error.code not in ("not_found", "unsupported_type", "path_too_long"):
                        raise
                    result["skipped"].append({"model_id": item["model_id"], "version_id": item.get("version_id"),
                                              "name": models.get(item["model_id"], {}).get("name", ""),
                                              "code": error.code})
        return result

    async def _add_one(self, result, item, alone, model, version, category, root_index, folder):
        def skip(code):
            result["skipped"].append({"model_id": model["id"], "version_id": version["id"],
                                      "name": model["name"], "code": code})

        category = self._category(model, category)
        files = civitai.model_files(version)
        if not files:
            return skip("unsupported_type")
        file_id = item.get("file_id")
        if file_id is None and alone and len(files) > 1:
            result["choose"].append({"model_id": model["id"], "version_id": version["id"], "name": model["name"],
                                     "files": await self._describe_files(model, version, category)})
            return None
        file = files[0] if file_id is None else _file(version, file_id)

        waiting = next((row for row in self.activity.rows()
                        if row["file_id"] == file["id"] and row["status"] != "done"), None)
        if waiting and waiting["status"] == "attention":
            await self.retry(waiting["id"])
            result["added"].append({key: waiting[key] for key in ("id", "version_id", "file_name")})
            return None
        if waiting:
            return skip("queued")
        if await self._installed(model, version, file, category):
            return skip("installed")
        if _card(model, version)["paid"]:
            return skip("paid")
        safety = civitai.file_safety(file)
        if safety == "danger":
            return skip("unsafe_file")
        if safety == "unscanned" and not item.get("confirm_unsafe"):
            return skip("needs_confirm")

        row = await self._new_row(model, version, file, category, root_index, folder)
        self.activity.put(row)
        self._schedule()
        result["added"].append({key: row[key] for key in ("id", "version_id", "file_name")})
        if file_id is None and len(files) > 1:
            result["multi_file"].append({"name": model["name"], "file_name": row["file_name"]})
        return None

    async def save(self, model_id, versions):
        """Keep the data and example images of a model that is not installed. versions: ids or "all"."""
        model = await self.client.model(model_id, fresh=True)
        chosen = model["modelVersions"] if versions == "all" else [find_version(model, id) for id in versions]
        if not chosen:
            raise LmpError("not_found", status=404)
        ids = [version["id"] for version in chosen]
        await self.examples.save_info(model, "user")
        for row in self.activity.rows():
            if row["kind"] == "save" and row["status"] != "done" and row["_versions"] == ids:
                await self.retry(row["id"])
                return row["id"]
        about = _about(model, chosen[0])
        if len(chosen) > 1:
            about.update(version_id=None, version_name="")
        row = new_row("save", status="running", phase="examples", **about,
                      category=civitai.category_for_type(model["type"]), _part=None, _versions=ids)
        self.activity.put(row)
        self._launch(row, functools.partial(self._fetch_examples, refresh=True))
        return row["id"]

    async def retry(self, id):
        row = self._row(id)
        if row["kind"] == "repair":
            await self.activity.owners["repair"].retry(id)
        elif row["status"] == "attention" and id not in self._tasks:
            if row["installed_id"] or row["kind"] == "save":
                self.activity.patch(id, status="running", phase="examples", error=None)
                self._launch(row, self._fetch_examples)
            else:
                self.activity.patch(id, status="queued", phase=None, error=None, warning=None, attempt=1)
                self._schedule()

    async def cancel(self, id):
        """Stop a row and take it off the list. A model that is already in place stays."""
        category = await self._cancel(id)
        if category:
            await self.library.scan(category)

    async def _cancel(self, id):
        """Returns the category when a folder went too. The library may have seen it meanwhile and has to look again."""
        row = self._row(id)
        if row["kind"] == "repair":
            await self.activity.owners["repair"].cancel(id)
            return None
        self.activity.remove(id)
        task = self._tasks.get(id)
        if task:
            task.cancel()
            await asyncio.wait([task])
        if row["status"] == "done":
            return None
        if row["installed_id"] or row["kind"] == "save":
            followed = {version for other in self.activity.rows() for version in other.get("_versions", ())
                        if other["status"] != "done"}
            repair = self.activity.owners.get("repair")
            if repair:
                followed |= repair.waiting_versions()
            for version_id in row["_versions"]:
                if version_id not in followed:
                    await self.examples.cancel(version_id)
        else:
            try:
                await in_thread(_remove, row["_part"])
            except OSError as error:  # in use: the row goes all the same
                log.warning("left-over file: %s", error)
            if await in_thread(_remove_made, os.path.dirname(row["_part"]), self._made):
                return row["category"]
        return None

    async def retry_all(self):
        for row in self.activity.rows():
            if row["status"] == "attention":
                with contextlib.suppress(LmpError):  # a repair run may have to wait for another one
                    await self.retry(row["id"])

    async def cancel_all(self):
        categories = set()
        # Waiting rows first: otherwise each stopped download would let the next one start.
        for row in sorted(self.activity.rows(), key=lambda row: row["status"] == "running"):
            if row["status"] != "done":
                with contextlib.suppress(LmpError):  # somebody else has just taken it off
                    categories.add(await self._cancel(row["id"]))
        for category in categories - {None}:  # a scan takes a while: not before everything is stopped
            await self.library.scan(category)

    async def clear_done(self):
        for row in self.activity.rows():
            if row["status"] == "done":
                self.activity.remove(row["id"])

    def queued_versions(self):
        """{version id: row id} of the downloads that are not finished, for the browse cards."""
        return {row["version_id"]: row["id"] for row in self.activity.rows()
                if row["kind"] == "download" and row["status"] != "done"}

    def examples_changed(self, version_id):
        """Examples calls this (through its on_change) whenever a job of this version moves."""
        for row in self.activity.rows():
            if row["status"] != "done" and version_id in row.get("_versions", ()) \
                    and (row["installed_id"] or row["kind"] == "save"):
                self._follow_examples(row)

    # ------------------------------------------------------------ planning

    def _row(self, id):
        row = self.activity.get(id)
        if row is None:
            raise LmpError("not_found", status=404)
        return row

    def _category(self, model, wanted):
        category = civitai.category_for_type(model["type"])
        if category is None:
            raise LmpError("unsupported_type", params={"type": model["type"]})
        if wanted and wanted not in self.env.category_keys():
            raise LmpError("bad_category", params={"category": str(wanted)[:40]})
        return wanted or category

    async def _describe_files(self, model, version, category):
        files = civitai.model_files(version)
        if not files:
            raise LmpError("unsupported_type", params={"type": model["type"]})
        return [{**civitai.file_json(file), "file_name": _file_name(file),
                 "installed": await self._installed(model, version, file, category)} for file in files]

    async def _installed(self, model, version, file, category):
        """Is this very file on the disk? Known by its ids, by a computed SHA256, or by size and AutoV1."""
        alone = len(civitai.model_files(version)) == 1
        about = civitai.file_json(file)
        sha256, quick, size = about["sha256"], about["autov1"], about["size"]
        candidates = [entry.path for entry in self.library.by_version(version["id"])
                      if alone or entry.meta["file_id"] == file["id"]
                      or (sha256 and (entry.meta["sha256"] or "").lower() == sha256)]
        if await asyncio.to_thread(lambda: any(os.path.exists(path) for path in candidates)):
            return True
        if sha256:
            twins = await self.db.run(_paths_with_hash, sha256)
            if sha256 in (await self.hasher.cached_many(twins)).values():
                return True
        if len(files_like(model, size, quick)) != 1:
            return False
        unknown = [entry.path for entry in self.library.entries(category)
                   if entry.size == size and not entry.meta["version_id"] and not entry.offline]
        return await asyncio.to_thread(lambda: any(quick_hash(path) == quick for path in unknown))

    async def _new_row(self, model, version, file, category, root_index, folder):
        roots = self.env.roots(category)
        if root_index is None:
            root_index = default_root_index(roots, category)
        if not isinstance(root_index, int) or not 0 <= root_index < len(roots):
            raise LmpError("bad_root", params={"root_index": str(root_index)[:20]})
        parts = split_folder(self._auto_folder(model, version) if folder is None else folder)
        if any(part.startswith(".") for part in parts):  # the library skips hidden folders
            raise LmpError("bad_name", params={"reason": "edges", "name": folder[:80]})
        row = new_row(
            "download", **_about(model, version), file_id=file["id"], category=category, root_index=root_index,
            folder="/".join(parts), total=civitai.file_json(file)["size"],
            _etag=None, _sha256=None, _versions=[version["id"]])
        links = self.library.links(category, root_index)
        target = await asyncio.to_thread(join_inside, roots[root_index], parts, links)
        path = await asyncio.to_thread(
            _free_path, target, _file_name(file), version["id"], self._reserved(), row["id"], self._known(category))
        row.update(file_name=os.path.basename(path), _path=path, _part=_part_path(path, row["id"]))
        return row

    def _auto_folder(self, model, version):
        fields = civitai.meta_fields(model, version, civitai.model_files(version)[0])
        return template_folder(self.settings.get("path_template"), fields)

    def _reserved(self, but=None):
        """Stems that unfinished downloads will use."""
        return {_stem_key(row["_path"]) for row in self.activity.rows()
                if row["kind"] == "download" and row["status"] != "done" and row["id"] != but}

    def _known(self, category):
        """Does a model in any folder have this stem? <lora:stem> in a workflow has to go on meaning that file."""
        entries = self.library.entries(category)

        def known(stem):
            wanted = stem.casefold()
            return any(entry.stem.casefold() == wanted and (entry.offline or os.path.exists(entry.path))
                       for entry in entries)
        return known

    # ------------------------------------------------------------ folders that get another name

    def _in_place(self, row):
        """The folder of a download keeps its name meanwhile. Until then row["_path"] and row["_part"] can change."""
        return self.library.places.alone(lambda: [row["_path"]])

    async def _on_disk(self, row, fn, *args):
        """One step of a transfer in its folder."""
        async with self._in_place(row):
            return await in_thread(fn, *args)

    async def _close_parts(self, category, folder):
        """Windows renames no folder with an open file in it. The next step opens the part file again."""
        for part in list(self._parts.values()):
            if part.row["category"] == category and in_folder(part.row["folder"], folder):
                await in_thread(part.release)

    def _folder_renamed(self, category, folder, new_folder):
        """What still goes into the folder goes there under its new name."""
        for row in [*self.activity.rows(), *(part.row for part in self._parts.values())]:
            if row["kind"] == "download" and row["category"] == category and in_folder(row["folder"], folder):
                now = folder_after(row["folder"], folder, new_folder)
                root = os.path.dirname(row["_path"])[:-len(row["folder"])]
                changes = {"folder": now, **{key: os.path.join(root, *now.split("/"), os.path.basename(row[key]))
                                             for key in ("_path", "_part")}}
                self.activity.patch(row["id"], **changes)
                row.update(changes)  # one that is just being cancelled is no longer listed, but its part file must go

    # ------------------------------------------------------------ running rows

    def _schedule(self):
        """Give the free places to waiting rows."""
        if self._timer:
            self._timer.cancel()
            self._timer = None
        if not self._running:
            return
        for row in self.activity.rows():
            if row["status"] != "queued" or row["id"] in self._tasks:
                continue
            if len(self._busy) >= self.settings.get("max_concurrent"):
                # The setting may change while rows wait: look again every second.
                self._timer = asyncio.get_running_loop().call_later(1, self._schedule)
                break
            self._busy.add(row["id"])
            self._launch(row, self._download)

    def _launch(self, row, work):
        def ended(_):
            del self._tasks[row["id"]]
            self._release(row)

        task = self._tasks[row["id"]] = asyncio.create_task(self._guard(row, work))
        task.add_done_callback(ended)

    async def _guard(self, row, work):
        """Run the work of a row; every error becomes a row that needs attention."""
        try:
            await work(row)
        except LmpError as error:
            self._attention(row, error.code, error.params)
        except OSError as error:
            if error.errno == errno.ENOSPC or getattr(error, "winerror", None) == 112:
                self._attention(row, "disk_full", {"needed": max(row["total"] - row["received"], 0) + RESERVE,
                                                   "free": await self._on_disk(row, _free_space, row)})
            else:
                log.warning("download of %s failed: %s", row["file_name"], error)
                self._attention(row, "write_failed", {"name": row["file_name"]})
        except Exception:
            log.exception("download of %s failed", row["file_name"])
            self._attention(row, "internal", {})

    def _attention(self, row, code, params):
        self.activity.patch(row["id"], status="attention", phase=None, speed=0, eta=None,
                            error={"code": code, "params": params})

    def _release(self, row):
        self._busy.discard(row["id"])
        self._schedule()

    async def _download(self, row):
        self.activity.patch(row["id"], status="running", phase="resolve", error=None)
        model = await self.client.model(row["model_id"])
        # Killed between the rename and the registration: the model is in place already.
        placed = row["_sha256"] and await asyncio.to_thread(
            lambda: os.path.exists(row["_path"]) and not os.path.exists(row["_part"]))
        if not placed:
            model, sha256 = await self._transfer(row, model)
            self.activity.patch(row["id"], phase="verify", speed=0, eta=None, _sha256=sha256)
        async with self._in_place(row):
            await unbroken(self._install(row, model, placed))
        await self._fetch_examples(row)

    # ------------------------------------------------------------ transfer

    async def _transfer(self, row, model):
        """Fill the part file until it is the file that CivitAI describes. Returns (model, sha256)."""
        file = _file(find_version(model, row["version_id"]), row["file_id"])
        part = self._parts[row["id"]] = _Part(row, self._made)
        failures = mismatches = 0
        try:
            await self._on_disk(row, part.open)
            await self._hash_existing(row, part)
            farthest = part.size
            while not _is_complete(part, file):
                try:
                    await self._fetch(row, file, part)
                except LmpError as error:
                    if not _is_passing(error):
                        raise
                    # A server that cannot resume starts again each time: only getting farther counts.
                    failures = 1 if part.size > farthest else failures + 1
                    farthest = max(farthest, part.size)
                    if failures == MAX_TRIES:
                        raise
                    self.activity.patch(row["id"], attempt=failures + 1, received=part.size, speed=0, eta=None)
                    await asyncio.sleep(max(WAITS[failures - 1], min(error.params.get("retry_after") or 0, 60)))
                    continue
                if _is_complete(part, file):
                    break
                await self._on_disk(row, part.clear)
                farthest = 0
                mismatches += 1
                if mismatches == 2:
                    raise LmpError("hash_mismatch")
                # Perhaps the author replaced the file and what we knew about it is old.
                model = await self.client.model(row["model_id"], fresh=True)
                file = _file(find_version(model, row["version_id"]), row["file_id"])
            await self._on_disk(row, part.sync)
            return model, part.sha256.hexdigest()
        finally:
            await self._on_disk(row, part.close)
            del self._parts[row["id"]]

    async def _hash_existing(self, row, part):
        self.activity.patch(row["id"], phase="verify")
        while True:
            started = time.monotonic()
            if not await self._on_disk(row, part.hash_next):
                break
            if self.env.is_generating():
                await asyncio.sleep(3 * (time.monotonic() - started))
        self.activity.patch(row["id"], phase="download", received=part.size)

    async def _fetch(self, row, file, part):
        """One request: from the end of the part file to the end of the file. Fewer bytes → LmpError "offline"."""
        if part.size and not row["_etag"] and not civitai.file_json(file)["sha256"]:
            await self._on_disk(row, part.clear)  # nothing could tell us that the old part fits the rest
        headers = {}
        if part.size:
            headers["Range"] = f"bytes={part.size}-"
            if row["_etag"]:
                headers["If-Range"] = row["_etag"]
        async with await self.client.open_download(file["downloadUrl"], headers) as response:
            if response.status == 416 or (response.status == 206 and _range_start(response) != part.size):
                await self._on_disk(row, part.clear)
                raise LmpError("offline")
            if response.status == 200:
                await self._on_disk(row, part.clear)
            total = part.size + (response.content_length or max(row["total"] - part.size, 0))
            await self._check_space(row, total - part.size)
            etag = response.headers.get("ETag", "")
            self.activity.patch(row["id"], total=total, received=part.size,
                                _etag=None if etag.startswith("W/") else etag or None)
            try:
                await self._receive(row, response, part, total)
            except asyncio.TimeoutError:
                raise LmpError("timeout") from None
            except aiohttp.ClientError:
                # The text of these errors can hold the signed address: it is not kept.
                raise LmpError("offline") from None
            finally:
                response.close()

    async def _receive(self, row, response, part, total):
        block = bytearray()
        meter = _Meter(part.size)
        try:
            async for chunk in response.content.iter_any():
                block += chunk
                if len(block) >= BLOCK:
                    full, block = block, bytearray()
                    await self._on_disk(row, part.append, full)
                if meter.due():
                    received = part.size + len(block)
                    speed = meter.speed(received)
                    self.activity.patch(row["id"], received=received, speed=speed,
                                        eta=round((total - received) / speed) if speed else None)
        finally:
            if block:
                await self._on_disk(row, part.append, block)
        self.activity.patch(row["id"], received=part.size, attempt=1)

    async def _check_space(self, row, needed):
        free = await self._on_disk(row, _free_space, row)
        if free < needed + RESERVE:
            raise LmpError("disk_full", params={"needed": needed + RESERVE, "free": free})

    # ------------------------------------------------------------ after the transfer

    async def _install(self, row, model, placed):
        """Put the file into the library. From the rename on, nothing makes the download fail any more."""
        version = find_version(model, row["version_id"])
        file = _file(version, row["file_id"])
        path = row["_path"]
        while not placed:
            path = await asyncio.to_thread(_free_path, os.path.dirname(row["_path"]), row["file_name"],
                                           row["version_id"], self._reserved(but=row["id"]), row["id"],
                                           self._known(row["category"]))
            self.activity.patch(row["id"], file_name=os.path.basename(path), _path=path)
            async with self.library.locks.hold(path):
                try:
                    await asyncio.to_thread(_patient, no_overwrite_rename, row["_part"], path)
                except LmpError:
                    continue  # somebody was faster with this name
            placed = True
        self._release(row)
        self._keep_folder(os.path.dirname(path))
        async with self.library.locks.hold(path):
            fields = {**civitai.meta_fields(model, version, file), "download_date": now_str()}
            image = cover_image(version, self.settings.get("nsfw_mode"))
            if image and not await asyncio.to_thread(sidecar.find_preview, path):
                fields["nsfw_level"] = civitai.image_level(image)
                await self._extra(row, "cover_failed", add_cover(self.client, image, path))
            await self._extra(row, "info_failed", asyncio.to_thread(sidecar.write_civitai_meta, path, fields))
            await self._extra(row, "info_failed", self.hasher.remember(path, row["_sha256"]))
            await self._extra(row, "info_failed", self.library.register_file(row["category"], path))
        await self._extra(row, "info_failed", self.examples.save_info(model, "download"))
        self.activity.patch(row["id"], installed_id=entry_id(path), received=row["total"])

    def _keep_folder(self, folder):
        """A model has arrived there: from now on the folder belongs to the library."""
        while os.path.normcase(folder) in self._made:
            self._made.discard(os.path.normcase(folder))
            folder = os.path.dirname(folder)

    async def _extra(self, row, code, work):
        try:
            await work
        except Exception as error:
            log.warning("%s for %s: %s", code, row["file_name"], getattr(error, "code", type(error).__name__))
            self.activity.patch(row["id"], warning=code)

    async def _fetch_examples(self, row, refresh=False):
        """Have Examples complete every version of the row, then let the row follow its jobs."""
        self.activity.patch(row["id"], status="running", phase="examples", error=None)
        self._enqueuing.add(row["id"])
        try:
            for version_id in row["_versions"]:
                await self.examples.enqueue(
                    row["model_id"], version_id, "user" if row["kind"] == "save" else "download", refresh)
        finally:
            self._enqueuing.discard(row["id"])
        self._follow_examples(row)

    def _follow_examples(self, row):
        if row["id"] in self._enqueuing:
            return
        states = [state for state in map(self.examples.state, row["_versions"]) if state and not was_cancelled(state)]
        if not states:
            self.activity.remove(row["id"])
            return
        examples = combine_states(states)
        state = examples["state"]
        if state in ("waiting", "running"):
            self.activity.patch(row["id"], status="running", phase="examples", examples=examples, error=None)
        elif state in ("done", "none"):
            self.activity.patch(row["id"], status="done", phase=None, examples=examples, error=None)
        else:
            self.activity.patch(row["id"], status="attention", phase=None, examples=examples,
                                error=examples_error(examples))


# ---------------------------------------------------------------- shared with repair.py

def combine_states(states):
    """One Examples state for several versions: the least finished state, the numbers added up."""
    order = ("running", "waiting", "paused", "partial", "done", "none")
    worst = min(states, key=lambda state: order.index(state["state"]))
    return {**worst, **{key: sum(state[key] for state in states) for key in ("expected", "saved", "removed", "failed")}}


def examples_error(examples):
    """The error of a row whose example images are not complete."""
    error = examples["error"] or {"code": None}
    if error["code"] == "disk_full":
        return error
    return {"code": "examples_missing", "params": {
        "missing": examples["expected"] - examples["saved"] - examples["removed"],
        "expected": examples["expected"], "reason": error["code"]}}


def was_cancelled(examples):
    """Somebody stopped the job on purpose, for example because the model is being deleted."""
    return examples["state"] == "paused" and (examples["error"] or {}).get("code") == "cancelled"


def find_version(model, version_id):
    """A version of a raw model; without an id the newest one."""
    versions = model["modelVersions"]
    found = versions[0] if versions and version_id is None else \
        next((version for version in versions if version["id"] == version_id), None)
    if found is None:
        raise LmpError("not_found", status=404)
    return found


def files_like(model, size, quick):
    """All (version, file) of a model with this byte size and AutoV1."""
    return [(version, file) for version in model["modelVersions"] for file in civitai.model_files(version)
            if quick and (civitai.file_json(file)["size"], civitai.file_json(file)["autov1"]) == (size, quick)]


def quick_hash(path):
    try:
        return autov1(path)
    except OSError:
        return None


def cover_image(version, nsfw_mode):
    """The author's first picture; when adult pictures are hidden and it is one, the mildest instead."""
    images = [image for image in version.get("images") or [] if image.get("url")]
    if images and nsfw_mode == "hide" and civitai.image_level(images[0]) >= 4:
        return min(images, key=civitai.image_level)
    return images[0] if images else None


async def save_cover(client, image, model_path):
    """Store a raw image as the cover beside a model: a small picture, or the video itself."""
    urls = civitai.media_urls(image)
    stem = os.path.splitext(model_path)[0]
    temp = f"{stem}.cover{TMP_SUFFIX}"
    url = urls["url"] if urls["type"] == "video" else urls["thumb_url"]
    ext = await asyncio.wait_for(client.fetch_media(url, temp, MAX_COVER), COVER_TIMEOUT)
    await in_thread(replace_retry, temp, f"{stem}.preview.{ext}")


async def add_cover(client, image, model_path):
    """save_cover for a model without one. The mark says that it is ours: another version may bring another cover."""
    await save_cover(client, image, model_path)
    await in_thread(sidecar.write_user_meta, model_path, {"own_cover": False})


# ---------------------------------------------------------------- CivitAI data

def _about(model, version):
    """What a row shows of a model."""
    card = _card(model, version)
    return {
        **{key: card[key] for key in ("model_id", "version_id", "name", "version_name", "base_model", "type",
                                      "nsfw_level")},
        "thumb_url": card["preview"] and card["preview"]["thumb_url"],
    }


def _card(model, version):
    return civitai.browse_cards([{**model, "modelVersions": [version]}])[0]


def _file(version, file_id):
    file = next((file for file in civitai.model_files(version) if file["id"] == file_id), None)
    if file is None:
        raise LmpError("not_found", status=404)
    return file


def _file_name(file):
    return safe_component(file["name"].replace("\\", "/").rsplit("/", 1)[-1], keep_ext=True)


def _is_passing(error):
    """Can the next try work? A signed address that the file server refuses is replaced by asking CivitAI again."""
    refused = (error.code == "forbidden" and not error.params) or error.params.get("status") == 400
    return error.code in NETWORK_ERRORS or refused


# ---------------------------------------------------------------- paths

def default_root_index(roots, category):
    return next((i for i, root in enumerate(roots) if os.path.basename(root) == category), 0)


def template_folder(template, fields):
    """The automatic folder, "a/b": the same one that sorting by template gives a model in the library."""
    try:
        return "/".join(template_parts(template, SimpleNamespace(meta=fields, path="")))
    except LmpError:
        return ""  # none of its values is known


def _part_path(path, row_id):
    return f"{os.path.splitext(path)[0]}.{row_id}{PART_SUFFIX}"


def _stem_key(path):
    return os.path.normcase(os.path.splitext(os.path.abspath(path))[0])


def _free_path(folder, file_name, version_id, reserved, row_id, known=lambda stem: False):
    """A path in the folder whose stem no other model, download or left-over sidecar uses. `known` tells which stems
    the models in other folders have."""
    stem, ext = os.path.splitext(file_name)
    if os.name == "nt":
        room = MAX_WINDOWS_PATH - len(os.path.abspath(_part_path(os.path.join(folder, ext), row_id))) - 12
        stem = safe_component(stem, max_len=min(MAX_COMPONENT, max(room, 20)))
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        names = []
    models = {os.path.normcase(os.path.splitext(name)[0]) for name in names if is_model_file(name)}
    for number in itertools.count():
        name = (stem, f"{stem}_v{version_id}", f"{stem}_v{version_id}_{number}")[min(number, 2)]
        path = os.path.join(folder, name + ext)
        if os.path.normcase(name) not in models and _stem_key(path) not in reserved and not known(name) \
                and not _left_over(path, names, version_id):
            check_new_path(_part_path(path, row_id))
            return path


def _left_over(path, names, version_id):
    """Are there files beside `path` that belong to another model that is gone?"""
    if not sidecar.companion_files(path, names):
        return False
    return sidecar.read_meta(path, names)["version_id"] != version_id


def _patient(fn, *args):
    # Virus scanners on Windows hold a new file for a moment.
    for wait in (0.1, 0.2, 0.5, 1, 2, None):
        try:
            return fn(*args)
        except PermissionError:
            if wait is None:
                raise
        time.sleep(wait)


def _remove(path):
    with contextlib.suppress(FileNotFoundError):
        _patient(os.unlink, path)


def _make_folder(folder, made):
    """Make a folder with those above it, and note in `made` which of them are new."""
    missing = []
    while not os.path.isdir(folder) and os.path.dirname(folder) != folder:
        missing.append(folder)
        folder = os.path.dirname(folder)
    for path in reversed(missing):
        try:
            os.mkdir(path)
        except FileExistsError:  # another download was faster
            continue
        made.add(os.path.normcase(path))


def _remove_made(folder, made):
    """Remove a folder and those above it, as far as they are in `made` and empty. True when one was removed."""
    removed = False
    while os.path.normcase(folder) in made:
        try:
            os.rmdir(folder)
        except FileNotFoundError:
            pass
        except OSError:  # something is in it
            break
        else:
            removed = True
        made.discard(os.path.normcase(folder))
        folder = os.path.dirname(folder)
    return removed


def _size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _free_space(row):
    folder = os.path.dirname(row["_path"])
    while not os.path.isdir(folder) and os.path.dirname(folder) != folder:  # taken away again after a failure
        folder = os.path.dirname(folder)
    return shutil.disk_usage(folder).free


# ---------------------------------------------------------------- transfer

class _Part:
    """The temp file of a download and the SHA256 of what is in it. Blocking: use it in a thread."""

    def __init__(self, row, made):
        self.row = row  # its "_part" changes when the folder gets another name
        self._made = made
        self._open_file = None
        self._forget()

    def open(self):
        for last in (False, False, True):
            try:
                _make_folder(os.path.dirname(self.row["_part"]), self._made)
                self._open_file = open(self.row["_part"], "a+b")
                break
            except FileNotFoundError:  # another download has just taken the empty folder away
                if last:
                    raise
        self._open_file.seek(0)

    @property
    def _file(self):
        if self._open_file is None:  # released since the last step
            os.stat(self.row["_part"])  # never a new one: `sha256` would tell of bytes that it lacks
            self._open_file = open(self.row["_part"], "a+b")
            self._open_file.seek(self.size)
        return self._open_file

    def release(self):
        if self._open_file:
            self._open_file.close()
            self._open_file = None

    def _forget(self):
        self.sha256 = hashlib.sha256()
        self.size = 0

    def hash_next(self):
        """Take in the next block an earlier run left in the file. False at its end."""
        block = self._file.read(BLOCK)
        self.sha256.update(block)
        self.size += len(block)
        return bool(block)

    def append(self, block):
        self._file.write(block)
        self._file.flush()
        self.sha256.update(block)
        self.size += len(block)

    def clear(self):
        self._file.truncate(0)
        self._forget()

    def sync(self):
        os.fsync(self._file.fileno())  # else a power cut after the rename can leave a model full of zeros

    def close(self):
        if self._open_file:
            self.release()
            if not _size(self.row["_part"]):
                _remove(self.row["_part"])
                _remove_made(os.path.dirname(self.row["_part"]), self._made)


class _Meter:
    """Speed over the last few seconds."""

    def __init__(self, received):
        self._points = [(time.monotonic(), received)]

    def due(self):
        return time.monotonic() - self._points[-1][0] >= 0.5

    def speed(self, received):
        now = time.monotonic()
        self._points = [*self._points[-9:], (now, received)]
        since, before = self._points[0]
        return round((received - before) / (now - since))


def _is_complete(part, file):
    about = civitai.file_json(file)
    if about["sha256"]:
        return part.sha256.hexdigest() == about["sha256"]
    return part.size > 0 and part.size == about["size"]


def _range_start(response):
    match = re.match(r"bytes (\d+)-", response.headers.get("Content-Range", ""))
    return int(match[1]) if match else None


# ---------------------------------------------------------------- in the database thread

def _paths_with_hash(conn, sha256):
    return [row[0] for row in conn.execute("SELECT path_key FROM hashes WHERE sha256 = ?", (sha256,))]
