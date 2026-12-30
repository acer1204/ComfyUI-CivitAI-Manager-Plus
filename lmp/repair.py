"""Give models that are already on the disk their CivitAI data, a cover and all example images.

A run fetches only what is missing. It can be started again at any time, and that is also how it
continues after a restart: what is complete costs no request.
"""

import asyncio
import contextlib
import logging
import os
import tempfile
import time

from . import civitai, sidecar
from .activity import new_row
from .civitai import in_thread
from .downloader import (add_cover, cover_image, examples_error, files_like, find_version, quick_hash, save_cover,
                         was_cancelled)
from .util import LmpError, folder_after, path_key

log = logging.getLogger("lora_manager_plus")

WORKERS = 4
RECHECK_AFTER = 7 * 24 * 3600     # seconds until a file that CivitAI did not know is asked about again
TYPICAL_BYTES = 30 * 1024 * 1024  # example images of one version, until saved ones give a better number
# These hit every model alike: the run stops instead of listing each model as a problem.
STOPPING = {"offline", "rate_limited", "key_needed", "key_rejected"}
NO_ANSWER = {"timeout", "civitai_down"}  # these too, when it is not only one model that CivitAI cannot answer about


class _Run:
    def __init__(self, row, unknown):
        self.row = row
        self.unknown = unknown  # path key → (size, mtime_ns) of files that CivitAI does not know
        self.pending = {}       # version id → entries that wait for its example images
        self.refresh = False    # also fetch images that are new on CivitAI
        self.error = None       # why the only model of a run for one model failed
        self.silent = []        # (entry, error) of the models that CivitAI said nothing about since its last answer
        self.task = None


class Repair:
    def __init__(self, env, db, client, settings, library, examples, activity, hasher, fileops):
        self.env = env
        self.db = db
        self.client = client
        self.settings = settings
        self.library = library
        self.examples = examples
        self.activity = activity
        self.hasher = hasher
        self.fileops = fileops
        self._runs = {}  # row id → _Run
        self._places = asyncio.Semaphore(WORKERS)  # for the runs with one model, of which there can be many
        activity.owners["repair"] = self
        library.on_rename.append(self._folder_renamed)

    async def resume(self):
        """Continue the runs of the last session. Library and Examples must be started before."""
        for row in self.activity.rows():
            if row["kind"] == "repair" and (row["status"] == "running" or _is_paused(row)):
                await self._launch(row, await self._entries_of(row))

    async def close(self):
        tasks = [run.task for run in self._runs.values()]
        self._runs = {}
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------ what the page asks

    async def start(self, ids=None, category=None, folder=None, unmatched=False, full=False):
        """Repair the given models, or a category or folder with everything below it. Returns the row id.

        unmatched: of these only the models that unmatched() counts.
        """
        scope = {"ids": ids, "category": category, "folder": folder, "unmatched": unmatched, "full": full}
        entries = await self._entries(scope)
        self._check_wide(scope)
        for row in self.activity.rows():
            if row["status"] != "done" and self._present(row.get("_scope")) == scope:
                await self.retry(row["id"])
                return row["id"]
        if ids and not entries:
            raise LmpError("not_found", status=404)
        row = new_row("repair", _scope=scope, **(self._describe(entries[0]) if len(entries) == 1 else {}))
        self.activity.put(row)
        await self._launch(row, entries)
        return row["id"]

    async def retry(self, id):
        row = self.activity.get(id)
        if row is None:
            raise LmpError("not_found", status=404)
        if row["status"] != "attention":
            return
        entries = await self._entries_of(row)
        if id in self._runs:  # its images wait for space on the drive and go on by themselves
            return
        self._check_wide(row["_scope"])
        if entries:
            await self._launch(row, entries)
        else:  # the model with the problem is gone
            self.activity.remove(id)

    async def cancel(self, id):
        """Stop a run. What it has fetched stays; its example images that nobody else waits for stop too."""
        self.activity.remove(id)
        run = self._runs.pop(id, None)
        if run is None:
            return
        run.task.cancel()
        await asyncio.wait([run.task])
        wanted = self.waiting_versions()
        wanted.update(version_id for row in self.activity.rows() if row["status"] != "done"
                      for version_id in row.get("_versions", ()))
        for version_id in run.pending:
            if version_id not in wanted:
                await self.examples.cancel(version_id)

    def waiting_versions(self):
        """The versions whose example images a run waits for."""
        return {version_id for run in self._runs.values() for version_id in run.pending}

    async def estimate(self, ids=None, category=None, folder=None, unmatched=False, full=False):
        """What a run would do, without asking CivitAI. "others": the models that only a run without `unmatched` takes."""
        scope = {"ids": ids, "category": category, "folder": folder, "unmatched": False, "full": full}
        entries = await self._entries(scope)
        refresh = _asks_for_news(scope, entries)
        unknown = {} if ids else await self._unknown_files(time.time() - RECHECK_AFTER)
        models = sum(bool(refresh or self._lacks_something(entry) and not _is_listed(entry, unknown)) for entry in entries)
        chosen = len(await self._entries({**scope, "unmatched": True})) if unmatched else models
        usage = await self.examples.usage(set(), set())
        return {
            "models": chosen, "others": models - chosen,
            "known_bytes_per_model": usage["bytes"] // usage["versions"] if usage["versions"] else TYPICAL_BYTES,
            "free": usage["free"],
        }

    async def unmatched(self, category):
        """How many models of a category have no CivitAI data and were never asked about."""
        return len(await self._unmatched(self.library.entries(category)))

    async def _unmatched(self, entries):
        entries = [entry for entry in entries if not entry.meta["version_id"] and not entry.offline]
        asked = await self._unknown_files(0) if entries else {}
        if not asked:
            return entries
        return await in_thread(lambda: [entry for entry in entries if not _is_listed(entry, asked)])

    async def link(self, entry, ref):
        """The user says which CivitAI model a file is. Returns the new entry."""
        wanted = civitai.parse_ref(ref)
        if wanted is None:
            raise LmpError("bad_ref")
        model_id = wanted["model_id"] or (await self.client.version(wanted["version_id"]))["modelId"]
        model = await self.client.model(model_id)
        version = find_version(model, wanted["version_id"])
        if wanted["version_id"] is None:
            # An address without a version shows the newest one, but the file may tell which one it is.
            fitting = files_like(model, entry.size, await in_thread(quick_hash, entry.path))
            if len(fitting) == 1:
                version = fitting[0][0]
        # Without a mark nobody knows where a cover comes from. Perhaps the user has put it there.
        wrong_cover = entry.meta["version_id"] not in (None, version["id"]) \
            and entry.meta["user"].get("own_cover") is False
        favorites = self.library.favorites
        favorite = favorites and favorites.is_favorite(entry)
        entry, _ = await self._store(entry, model, version, await self._file_of(version, entry))
        if favorite:
            await in_thread(favorites.set, entry, True)
        if wrong_cover:
            entry = await self._replace_cover(entry, version)
        await self.db.run(_forget_unknown, path_key(entry.path))
        return entry

    def examples_changed(self, version_id):
        """Examples calls this (through its on_change) whenever a job of this version moves."""
        for run in list(self._runs.values()):
            if version_id in run.pending:
                self._settle(run, version_id)

    def _folder_renamed(self, category, folder, new_folder):
        """A run for this folder, or for one in it, goes on under the new name."""
        for row in self.activity.rows():
            scope = row.get("_scope")
            if scope and scope["category"] == category and scope["folder"]:
                self.activity.patch(row["id"], _scope={
                    **scope, "folder": folder_after(scope["folder"], folder, new_folder)})

    # ------------------------------------------------------------ one run

    def _check_wide(self, scope):
        if scope["ids"] is None and any(run.row["_scope"]["ids"] is None for run in self._runs.values()):
            raise LmpError("task_running", status=409, params={"kind": "repair"})

    async def _entries(self, scope):
        if scope["ids"] is not None:
            entries = [entry for entry in map(self._find, scope["ids"]) if entry]
        elif scope["category"]:
            entries = self.library.query(scope["category"], folder=scope["folder"] or "")
        else:
            entries = [entry for category in self.env.category_keys() for entry in self.library.entries(category)]
        if scope.get("unmatched"):
            return await self._unmatched(entries)
        return [entry for entry in entries if not entry.offline]

    async def _entries_of(self, row):
        """The models of a row that goes on."""
        scope = row["_scope"]
        entries = await self._entries(scope)
        if scope.get("unmatched"):
            # What the run has identified is unmatched no longer, but its images may still be on their way.
            entries += [entry for entry in await self._entries({**scope, "unmatched": False})
                        if _is_on_its_way(self.examples.state(entry.meta["version_id"]))]
        if not entries and row["installed_id"]:  # one model. After a restart its version leads to it, whatever its name
            entry = self._find(row["installed_id"])
            same = [entry] if entry else self.library.by_version(row["version_id"]) if row["version_id"] else []
            entries = [entry for entry in same[:1] if not entry.offline]
        return entries

    def _find(self, id):
        """The entry of a model, also when it was renamed or moved since; None when it is gone."""
        try:
            return self.library.find(id)
        except LmpError:
            return None

    def _present(self, scope):
        """The scope of a row with the ids that its models have now."""
        if not scope or scope["ids"] is None:
            return scope
        return {**scope, "ids": [getattr(self._find(id), "id", id) for id in scope["ids"]]}

    def _lacks_something(self, entry):
        examples = self.examples.state(entry.meta["version_id"])
        return not _has_data(entry) or examples is None or examples["state"] in ("partial", "paused")

    def _describe(self, entry):
        card = self.library.to_card(entry)
        return {
            "name": card["title"], "version_name": card["version_name"], "base_model": card["base_model"],
            "type": card["content_type"], "file_name": card["file_name"], "category": entry.category,
            "root_index": entry.root_index, "folder": entry.folder, "model_id": card["model_id"],
            "version_id": card["version_id"], "installed_id": entry.id, "nsfw_level": card["nsfw_level"],
            "thumb_url": card["preview"] and card["preview"]["url"],
        }

    async def _launch(self, row, entries):
        run = self._runs[row["id"]] = _Run(row, {})
        run.refresh = _asks_for_news(row["_scope"], entries)
        self.activity.patch(row["id"], status="running", phase="resolve", error=None, warning=None, examples=None,
                            count=len(entries), done=0, ok=0, failed=0, not_found=0)
        run.task = asyncio.create_task(self._work(run, entries))

    async def _work(self, run, entries):
        async def worker(queue):
            for entry in queue:
                if self._runs.get(run.row["id"]) is not run:
                    return  # before Python 3.12 asyncio.wait_for can lose a cancellation
                await self._one(run, entry)

        # Explicitly chosen models are always asked about again.
        if run.row["_scope"]["ids"] is None:
            run.unknown = await self._unknown_files(time.time() - RECHECK_AFTER)
        queue = iter(entries)
        workers = [asyncio.create_task(worker(queue)) for _ in range(WORKERS)]
        try:
            await asyncio.gather(*workers)
        except LmpError as error:
            return self._stop(run, error.as_dict())
        except Exception:
            log.exception("repair run failed")
            return self._stop(run, {"code": "internal", "params": {}})
        finally:
            for job in workers:
                job.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
        if run.silent and len(run.silent) == run.row["count"]:
            return self._stop(run, run.silent[0][1])
        self._hear(run)
        self.activity.patch(run.row["id"], phase="examples")
        return self._finish(run)

    def _stop(self, run, error):
        # Images that were queued already go on without the run; the next run finds them saved.
        self._runs.pop(run.row["id"], None)
        self.activity.patch(run.row["id"], status="attention", phase=None, error=error)

    async def _one(self, run, entry):
        error = None
        try:
            # Other runs have their own workers, which can be busy for minutes with a big file.
            async with self._places if run.row["count"] == 1 else contextlib.nullcontext():
                entry = self.library.find(entry.id)  # it may have been edited, renamed or moved since the start
                version_id = await self._fix(run, entry)
        except LmpError as caught:
            error = caught.as_dict()
            if caught.code in NO_ANSWER:
                run.silent.append((entry, error))
                if len(run.silent) < WORKERS:
                    return None
                raise
            if caught.code in STOPPING:
                raise
        except OSError as caught:
            log.warning("cannot repair %s: %s", entry.path, caught)
            error = {"code": "file_error", "params": {"name": entry.file_name}}
        except Exception:
            log.exception("cannot repair %s", entry.path)
            error = {"code": "internal", "params": {}}
        if error:
            async with self.library.locks.hold(entry.path):  # a move that has begun ends first
                present = self._find(entry.id)
            if present is None:  # deleted since the start
                return self._count(run, entry)
            if present.path != entry.path:
                return await self._one(run, present)
            return self._count(run, entry, "failed", error)
        if version_id is None:
            return self._count(run, entry, "not_found")
        run.pending.setdefault(version_id, []).append(entry)
        return self._settle(run, version_id)

    def _hear(self, run):
        """CivitAI answers, or nobody is left to ask about. So the silent models are the ones with a problem."""
        silent, run.silent = run.silent, []
        for entry, error in silent:
            self._count(run, entry, "failed", error)

    def _settle(self, run, version_id):
        """See how far the example images of one version of the run are."""
        id, examples = run.row["id"], self.examples.state(version_id)
        if run.row["count"] == 1:
            self.activity.patch(id, examples=examples)
        state = examples and examples["state"]
        if state in ("waiting", "running"):
            self.activity.patch(id, status="running", error=None)
            return
        if state == "paused" and not was_cancelled(examples):
            self.activity.patch(id, status="attention", error=examples_error(examples))
            return
        for entry in run.pending.pop(version_id):
            if state == "partial":
                self._count(run, entry, "failed", examples_error(examples))
            else:
                self._count(run, entry, "ok")

    def _count(self, run, entry, outcome=None, error=None):
        row = run.row
        self.activity.patch(row["id"], done=row["done"] + 1, **({outcome: row[outcome] + 1} if outcome else {}))
        if row["count"] == 1:
            run.error = error
        else:
            self._mark_problem(entry, error)
        self._finish(run)

    def _mark_problem(self, entry, error):
        """A model with a problem gets its own row in a long run, and loses it when the problem is solved."""
        entry = self._find(entry.id) or entry
        scope = {"ids": [entry.id], "category": None, "folder": None, "unmatched": False, "full": False}
        for row in self.activity.rows():
            if row["status"] == "attention" and self._present(row.get("_scope")) == scope:
                self.activity.remove(row["id"])
        if error:
            self.activity.put(new_row("repair", status="attention", error=error, count=1, done=1, failed=1,
                                      _scope=scope, **self._describe(entry)))

    def _finish(self, run):
        row = run.row
        if row["done"] < row["count"] or self._runs.get(row["id"]) is not run:
            return
        del self._runs[row["id"]]
        self.activity.patch(row["id"], status="attention" if run.error else "done", phase=None, error=run.error)

    # ------------------------------------------------------------ one model

    async def _fix(self, run, entry):
        """Fetch what a model lacks. Returns its version id, None when CivitAI does not know the file."""
        full = run.row["_scope"]["full"]
        if _has_data(entry) and not full:
            # Examples compares its list with the disk. When nothing is missing, no request is made.
            await self.examples.enqueue(entry.meta["model_id"], entry.meta["version_id"], "repair", run.refresh)
            return entry.meta["version_id"]
        if _is_listed(entry, run.unknown):
            return None
        try:
            match = await self._identify(entry, full)
        except LmpError as error:
            if error.code != "not_found":
                raise
            match = None
        self._hear(run)
        if match is None:
            await self.db.run(_remember_unknown, path_key(entry.path), entry.size, entry.mtime_ns)
            return None
        entry, warning = await self._store(entry, *match, refresh=run.refresh)
        if warning:
            self.activity.patch(run.row["id"], warning=warning)
        return entry.meta["version_id"]

    async def _identify(self, entry, full):
        """(model, version, file) on CivitAI, or None. full: trust only the whole content of the file."""
        meta = entry.meta
        if meta["version_id"] and not full:
            model_id = meta["model_id"] or (await self.client.version(meta["version_id"]))["modelId"]
            model = await self.client.model(model_id)
            version = find_version(model, meta["version_id"])
            return model, version, await self._file_of(version, entry)

        quick = None if full else await in_thread(quick_hash, entry.path)
        digest = quick or await self.hasher.sha256(entry.path)
        found = await self.client.version_by_hash(digest)
        if found is None:
            return None
        model = await self.client.model(found["modelId"])
        if quick:
            fitting = files_like(model, entry.size, quick)
            if len(fitting) < 2:
                return (model, *fitting[0]) if fitting else None
            digest = await self.hasher.sha256(entry.path)
        return next(((model, version, file) for version in model["modelVersions"]
                     for file in civitai.model_files(version) if civitai.file_json(file)["sha256"] == digest), None)

    async def _file_of(self, version, entry):
        """The file of this version that the entry is; None for a changed copy or when several fit."""
        files = {file["id"]: file for file in civitai.model_files(version)}
        about = [civitai.file_json(file) for file in files.values()]
        fitting = [file for file in about if file["size"] == entry.size]
        if len(fitting) > 1:
            digest = entry.meta["sha256"] or await self.hasher.sha256(entry.path)
            fitting = [file for file in fitting if file["sha256"] == digest.lower()]
        return files[fitting[0]["id"]] if len(fitting) == 1 else None

    async def _store(self, entry, model, version, file, refresh=False):
        """Write what is known about a model beside it and start its example images. → (entry, warning)"""
        warning = None
        async with self.library.locks.hold(entry.path):
            if not await in_thread(os.path.exists, entry.path):
                raise LmpError("not_found", status=404)
            fields = civitai.meta_fields(model, version, file or {"id": None})
            image = cover_image(version, self.settings.get("nsfw_mode"))
            if await in_thread(sidecar.find_preview, entry.path):
                known = await in_thread(sidecar.read_meta, entry.path)
                if "own_cover" in known["user"] and known["nsfw_level"] is not None:
                    fields["nsfw_level"] = known["nsfw_level"]  # that of the cover, which stays
            elif image:
                fields["nsfw_level"] = civitai.image_level(image)
                try:
                    await add_cover(self.client, image, entry.path)
                except (LmpError, OSError, asyncio.TimeoutError) as error:
                    log.warning("no cover for %s: %s", entry.path, getattr(error, "code", type(error).__name__))
                    warning = "cover_failed"
            await in_thread(sidecar.write_civitai_meta, entry.path, fields)
            entry = await self.library.refresh(entry)
        if self.library.favorites:
            await in_thread(self.library.favorites.linked, entry)
        await self.examples.save_info(model, "download")
        await self.examples.enqueue(model["id"], version["id"], "repair", refresh)
        return entry, warning

    async def _replace_cover(self, entry, version):
        """The old cover showed the wrong model. When the new one cannot be fetched, the old one stays."""
        image = cover_image(version, self.settings.get("nsfw_mode"))
        if image is None:
            return entry
        with tempfile.TemporaryDirectory(prefix="cover-", dir=self.env.data_dir) as folder:
            try:
                await save_cover(self.client, image, os.path.join(folder, "new"))
                return await self.fileops.set_cover(entry, os.path.join(folder, os.listdir(folder)[0]), by_user=False,
                                                    nsfw_level=civitai.image_level(image))
            except (LmpError, OSError, asyncio.TimeoutError) as error:
                log.warning("no cover for %s: %s", entry.path, getattr(error, "code", type(error).__name__))
                return entry

    async def _unknown_files(self, since):
        return await self.db.run(_load_unknown, since)


def _has_data(entry):
    # content_type is missing in the sidecars of older programs, which know less than ours.
    return entry.preview and all(entry.meta[key] for key in ("model_id", "version_id", "model_name", "content_type"))


def _asks_for_news(scope, entries):
    """New images cost requests even for complete models: only a full run looks for them, or one for a single model."""
    return bool(scope["full"] or scope["ids"] and len(entries) == 1)


def _is_paused(row):
    """Does the run wait for example images? Examples goes on with those by itself."""
    return row["status"] == "attention" and row["error"]["code"] in ("disk_full", "examples_missing")


def _is_on_its_way(examples):
    """Does Examples fetch these images, or go on as soon as the drive has room?"""
    return bool(examples) and (examples["state"] in ("waiting", "running")
                               or (examples["error"] or {}).get("code") == "disk_full")


def _is_listed(entry, files):
    return files.get(path_key(entry.path)) == (entry.size, entry.mtime_ns)


# ---------------------------------------------------------------- in the database thread

def _load_unknown(conn, since):
    rows = conn.execute("SELECT path_key, size, mtime_ns FROM lookups WHERE result = 'not_found' AND checked_at >= ?",
                        (since,))
    return {key: (size, mtime_ns) for key, size, mtime_ns in rows}


def _remember_unknown(conn, key, size, mtime_ns):
    conn.execute("INSERT OR REPLACE INTO lookups VALUES(?, ?, ?, 'not_found', ?)", (key, size, mtime_ns, time.time()))


def _forget_unknown(conn, key):
    conn.execute("DELETE FROM lookups WHERE path_key = ?", (key,))
