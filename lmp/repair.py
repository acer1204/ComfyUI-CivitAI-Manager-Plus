"""Give models that are already on the disk their CivitAI data, a cover and all example images.

A run fetches only what is missing. It can be started again at any time, and that is also how it
continues after a restart: what is complete costs no request.

Models that ComfyUI-Lora-Manager knew also get what only that program has: trigger words and tags of the user, the
favourites, and copies of example images that CivitAI no longer has (see older.py). That happens once per model.
"""

import asyncio
import contextlib
import logging
import os
import tempfile
import time

from . import civitai, older, sidecar
from .activity import new_row
from .civitai import in_thread
from .downloader import (MAX_COVER, add_cover, cover_image, examples_error, files_like, find_version, quick_hash,
                         save_cover, was_cancelled)
from .examples import image_key
from .util import LmpError, folder_after, in_folder, path_key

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
        self.ids = set()        # of the models that it takes
        self.ended = set()      # of those that it is through with
        self.unknown = unknown  # path key → (size, mtime_ns) of files that CivitAI does not know
        self.pending = {}       # version id → entries that wait for its example images
        self.refresh = False    # also fetch images that are new on CivitAI
        self.error = None       # why the only model of a run for one model failed
        self.coverless = set()  # ids of the models whose cover could not be fetched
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
        self._ends = set()  # tasks with the last steps for models whose images have come
        self._coverless = set()  # ids of the models for which no saved picture could be made a cover in this session
        self._places = asyncio.Semaphore(WORKERS)  # for the runs with one model, of which there can be many
        activity.owners["repair"] = self
        library.on_rename.append(self._folder_renamed)

    async def resume(self):
        """Continue the runs of the last session. Library and Examples must be started before."""
        for row in self.activity.rows():
            if row["kind"] == "repair" and (row["status"] == "running" or _is_paused(row)):
                await self._launch(row, await self._entries_of(row), resumed=True)

    async def close(self):
        tasks = [run.task for run in self._runs.values()]
        self._runs = {}
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, *self._ends, return_exceptions=True)

    # ------------------------------------------------------------ what the page asks

    async def start(self, ids=None, category=None, folder=None, unmatched=False, to_import=False, full=False):
        """Repair the given models, or what a category or folder with everything below it lacks. Returns the row id.

        unmatched, to_import: of these only the models that the function of that name counts.
        full: all of them, also those that lack nothing.
        """
        scope = _scope(ids, category, folder, unmatched, to_import, full)
        entries = await self._entries(scope)
        if ids is None and not full:
            wide = self._wide_run()
            left = self._not_in_work(entries)
            in_work = not left and (wide or entries)
            alone = wide or len(left) == 1  # these need not wait for its end; a single model has a row with its name
            self._forget_stopped(scope, bool(in_work or alone))
            if in_work:
                asked = {entry.id for entry in entries}
                return next((run for run in self._runs.values() if self._in_work(run) & asked), wide).row["id"]
            if alone:
                return await self.start([entry.id for entry in left])
            entries = left
        self._check_wide(scope)
        for row in self.activity.rows():
            if row["status"] != "done" and self._present(row.get("_scope")) == scope:
                if entries and row["status"] == "attention" and row["id"] not in self._runs:
                    await self._launch(row, entries)  # not only those that it had when it stopped
                else:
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
        # Its images wait for space on the drive and go on by themselves, or the row was removed meanwhile.
        if id in self._runs or self.activity.get(id) is not row:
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

    async def take_over(self, ids=None, category=None, folder=None):
        """Complete the models of ComfyUI-Lora-Manager in a scope, in the background.

        Returns {"importing": how many}, without those that a run is busy with, or {} when there are none.
        """
        entries = self._not_in_work(await self._entries(_scope(ids, category, folder, to_import=True)))
        if not entries:
            return {}
        if ids is None:
            await self.start(category=category, folder=folder, to_import=True)
        else:
            await self.start([entry.id for entry in entries])
        return {"importing": len(entries)}

    async def estimate(self, ids=None, category=None, folder=None, unmatched=False, to_import=False, full=False):
        """What a run would do, without asking CivitAI.

        "others": the models that only a run without the choice takes. "in_work": those that a run is busy with, and
        "waits_for": the error that such a run has to wait for, or None.
        """
        scope = _scope(ids, category, folder, full=full)
        entries = await self._entries(scope)
        if ids and not _asks_for_news(scope, entries):
            entries = await self._lacking(entries, {})
        chosen = entries
        if unmatched or to_import:
            chosen = await self._entries({**scope, "unmatched": unmatched, "to_import": to_import})
        models, left = len(chosen), len(chosen) if ids or full else len(self._not_in_work(chosen))
        usage = await self.examples.usage(set(), set())
        return {
            "models": left, "others": len(entries) - models, "in_work": models - left,
            "waits_for": self._waits_for(chosen) if models > left else None,
            "known_bytes_per_model": usage["bytes"] // usage["versions"] if usage["versions"] else TYPICAL_BYTES,
            "free": usage["free"],
        }

    async def unmatched(self, category):
        """How many models of a category have no CivitAI data and were never asked about."""
        return len(await self._unmatched(self.library.entries(category)))

    def to_import(self, category):
        """How many models of a category ComfyUI-Lora-Manager knew, and nobody has taken over completely."""
        return sum(bool(entry.meta["to_import"]) and not entry.offline for entry in self.library.entries(category))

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
        if _is_import(entry):  # no run waits for its images
            await self._mark_imported(entry, None)
            entry = self._find(entry.id) or entry
        return entry

    async def older_pictures(self, version_id, paths=None):
        """What ComfyUI-Lora-Manager has saved of an installed version, or None. Examples asks before it makes a list."""
        if paths is None:
            paths = [entry.path for entry in self.library.by_version(version_id) if not entry.offline]
        return paths and await in_thread(self._saved_by_older, paths, version_id) or None

    def _saved_by_older(self, paths, version_id):
        try:
            return older.saved(paths, version_id, self.env.older_settings(), self.client.is_media_url)
        except Exception:  # data of another program; the images of CivitAI do not depend on it
            log.exception("cannot use what the older manager has saved of version %s", version_id)
            return None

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
        if scope["ids"] is None and self._wide_run():
            raise LmpError("task_running", status=409, params={"kind": "repair"})

    def _wide_run(self):
        """The run over a category or folder: there is only one at a time. None without one."""
        return next((run for run in self._runs.values() if run.row["_scope"]["ids"] is None), None)

    def _in_work(self, run):
        """The ids that the models of a run have now, without those that it is through with."""
        return self._present_ids(run.ids) - self._present_ids(run.ended)

    def _not_in_work(self, entries):
        busy = {id for run in self._runs.values() for id in self._in_work(run)}
        return [entry for entry in entries if entry.id not in busy]

    def _waits_for(self, entries):
        asked = {entry.id for entry in entries}
        return next((run.row["error"] for run in self._runs.values()
                     if run.row["status"] == "attention" and self._in_work(run) & asked), None)

    async def _entries(self, scope):
        """The models that a run with this scope takes."""
        entries = self._in_scope(scope)
        if scope["to_import"]:
            back = await self._pictures_are_back(entries)
            entries = [entry for entry in entries if entry.meta["to_import"] or entry.id in back]
        if scope["unmatched"]:
            return await self._unmatched(entries)
        if scope["ids"] is None and not scope["full"] and not scope["to_import"]:
            return await self._lacking(entries, await self._unknown_files(time.time() - RECHECK_AFTER))
        return entries

    async def _lacking(self, entries, unknown):
        """Without those that are complete, and those that CivitAI did not know a short while ago."""
        chosen, finished = await self._pictures_are_back(entries), {}
        for entry in entries:
            if entry.meta["to_import"] or self._lacks_something(entry, unknown):
                chosen.add(entry.id)
            elif _is_described(entry) and self.examples.state(entry.meta["version_id"])["state"] in ("done", "none"):
                finished[entry.meta["version_id"]] = entry.meta["model_id"]
        damaged = await self.examples.incomplete(finished)
        return [entry for entry in entries if entry.id in chosen or entry.meta["version_id"] in damaged]

    def _in_scope(self, scope):
        if scope["ids"] is not None:
            entries = [entry for entry in map(self._find, scope["ids"]) if entry]
        elif scope["category"]:
            entries = self.library.query(scope["category"], folder=scope["folder"] or "")
        else:
            entries = [entry for category in self.env.category_keys() for entry in self.library.entries(category)]
        return [entry for entry in entries if not entry.offline]

    async def _entries_of(self, row):
        """The models of a row that goes on: never more than it had, for nobody has been asked about others."""
        scope = self._present(row["_scope"])
        entries = await self._entries(scope)
        if scope["ids"] is None and not scope["full"]:
            # What the run has identified no longer counts as such, but its images may still be on their way.
            there = {entry.id for entry in entries}
            entries += [entry for entry in self._in_scope(scope)
                        if entry.id not in there and _is_on_its_way(self.examples.state(entry.meta["version_id"]))]
            if row.get("_ids") is not None:
                had, files = self._present_ids(row["_ids"]), set(map(tuple, row["_ids"].values()))
                # After a restart nobody knows the new id of a file that got another name.
                entries = [entry for entry in entries if entry.id in had or (entry.size, entry.mtime_ns) in files]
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

    async def _pictures_are_back(self, entries):
        """The ids of those whose pictures ComfyUI-Lora-Manager has saved on a drive that was away until now."""
        def is_waiting(entry):
            how = entry.meta["user"].get("imported")
            # No state: the user has deleted the example images since.
            return not entry.offline and (how == older.NO_PICTURES and self.examples.state(entry.meta["version_id"])
                                          or how == older.UNKNOWN and not entry.preview
                                          and entry.id not in self._coverless)

        waiting = [entry for entry in entries if is_waiting(entry)]

        def look():
            settings = self.env.older_settings()
            if not older.example_folders(settings):
                return set()
            return {entry.id for entry in waiting if older.has_pictures(entry.path, settings)
                    and (entry.meta["user"]["imported"] != older.UNKNOWN or self._saved_by_older([entry.path], None))}

        return await in_thread(look) if waiting else set()

    def _present(self, scope):
        """The scope of a row with the ids that its models have now."""
        if scope:
            scope = {"to_import": False, **scope}  # a row of an earlier version of this program
        if not scope or scope["ids"] is None:
            return scope
        return {**scope, "ids": [getattr(self._find(id), "id", id) for id in scope["ids"]]}

    def _present_ids(self, ids):
        return {getattr(self._find(id), "id", id) for id in ids}

    def _lacks_something(self, entry, unknown):
        if not _is_described(entry):
            return not _is_listed(entry, unknown)
        examples = self.examples.state(entry.meta["version_id"])
        if examples is None or examples["state"] in ("partial", "paused"):
            return True
        # Where the author gives no images, or none can be fetched, there is nothing to make a cover of.
        return not entry.preview and entry.id not in self._coverless \
            and (examples["saved"] > 0 or examples["state"] in ("waiting", "running"))

    def _describe(self, entry):
        card = self.library.to_card(entry)
        return {
            "name": card["title"], "version_name": card["version_name"], "base_model": card["base_model"],
            "type": card["content_type"], "file_name": card["file_name"], "category": entry.category,
            "root_index": entry.root_index, "folder": entry.folder, "model_id": card["model_id"],
            "version_id": card["version_id"], "installed_id": entry.id, "nsfw_level": card["nsfw_level"],
            "thumb_url": card["preview"] and card["preview"]["url"],
        }

    async def _launch(self, row, entries, resumed=False):
        """resumed: the run goes on where the last session has left it."""
        run = self._runs[row["id"]] = _Run(row, {})
        run.ids = {entry.id for entry in entries}
        run.refresh = _asks_for_news(row["_scope"], entries)
        self.activity.patch(row["id"], status="running", phase="resolve", error=None, warning=None, examples=None,
                            count=len(entries), done=0, ok=0, failed=0, not_found=0,
                            _ids={entry.id: [entry.size, entry.mtime_ns] for entry in entries}
                            if row["_scope"]["ids"] is None else None,
                            _began=resumed and row.get("_began") or time.time())
        run.task = asyncio.create_task(self._work(run, entries))

    async def _work(self, run, entries):
        async def worker(queue):
            for entry in queue:
                if self._runs.get(run.row["id"]) is not run:
                    return  # before Python 3.12 asyncio.wait_for can lose a cancellation
                await self._one(run, entry)

        # Explicitly chosen models are always asked about again, but only once.
        run.unknown = await self._unknown_files(
            time.time() - RECHECK_AFTER if run.row["_scope"]["ids"] is None else run.row["_began"])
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
        self._forget_solved(run)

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
        outcome = ("failed", examples_error(examples)) if state == "partial" else ("ok",)
        entries = run.pending.pop(version_id)
        unfinished = [entry for entry in entries
                      if _is_import(entry) or not getattr(self._find(entry.id), "preview", True)]
        for entry in entries:
            if entry not in unfinished:
                self._count(run, entry, *outcome)
        if unfinished:
            job = asyncio.create_task(self._end(run, unfinished, examples, outcome))
            self._ends.add(job)
            job.add_done_callback(self._ends.discard)

    async def _end(self, run, entries, examples, outcome):
        """The last steps for models whose images have come.

        Only now they count as taken over from ComfyUI-Lora-Manager: a run that ends early is repeated.
        """
        for entry in entries:
            try:
                await self._cover_of_examples(run, entry)
                if _is_import(entry) and await self._mark_imported(entry, examples):
                    self.activity.patch(run.row["id"], warning="older_examples_away")
            except (LmpError, OSError) as error:  # the next run or check for updates does it again
                log.warning("cannot finish %s: %s", entry.path, error)
            except Exception:
                log.exception("cannot finish %s", entry.path)
            if self._runs.get(run.row["id"]) is run:
                self._count(run, entry, *outcome)

    async def _cover_of_examples(self, run, entry):
        """A model that CivitAI has given no cover gets one of its example images."""
        entry = self._find(entry.id)
        if entry is None or entry.preview:
            return
        saved = await self.examples.saved_files(entry.meta["model_id"], entry.meta["version_id"])
        entry = await self._take_cover(entry, [(image["nsfw_level"] or None, file) for image, file in saved])
        if not entry.preview and entry.id in run.coverless and not run.row["warning"]:
            self.activity.patch(run.row["id"], warning="cover_failed")

    async def _mark_imported(self, entry, examples):
        """Returns whether pictures are missing because their folder is not there now."""
        entry = self._find(entry.id)
        if entry is None:
            return False

        def look():
            settings = self.env.older_settings()
            away = bool(older.away(settings))  # then nobody knows what is in it
            missing = away or bool(examples and examples["removed"]) or older.has_own(entry.path)
            missing = missing and not older.has_pictures(entry.path, settings)
            return missing, missing and away

        missing, away = await in_thread(look)
        await self._note_import(entry, older.NO_PICTURES if missing else True)
        return away

    async def _note_import(self, entry, how, patch=None):
        async with self.library.locks.hold(entry.path):
            if await in_thread(os.path.exists, entry.path):
                await in_thread(sidecar.write_user_meta, entry.path, {**(patch or {}), "imported": how})
                await self.library.refresh(entry)

    def _count(self, run, entry, outcome=None, error=None):
        row = run.row
        run.ended.add(entry.id)
        self.activity.patch(row["id"], done=row["done"] + 1, **({outcome: row[outcome] + 1} if outcome else {}))
        if row["count"] == 1:
            run.error = error
        self._mark_problem(row, entry, error)
        self._finish(run)

    def _mark_problem(self, run_row, entry, error):
        """A model with a problem gets its own row in a long run, and loses it when the problem is solved."""
        entry = self._find(entry.id) or entry
        scope = _scope([entry.id])
        self._forget_problem(scope, run_row)
        if error and run_row["count"] > 1:
            self.activity.put(new_row("repair", status="attention", error=error, count=1, done=1, failed=1,
                                      _scope=scope, **self._describe(entry)))

    def _forget_stopped(self, scope, itself):
        """Remove the rows of stopped runs whose models a new run over a scope takes. itself: also that of the scope."""
        chosen = scope["unmatched"] or scope["to_import"]
        for row in self.activity.rows():
            other = self._present(row.get("_scope"))
            if row["status"] != "attention" or row["id"] in self._runs or not other \
                    or other["ids"] is not None or other["full"]:
                continue
            within = not chosen and scope["category"] in (None, other["category"]) \
                and (not scope["folder"] or in_folder(other["folder"] or "", scope["folder"]))
            if itself if other == scope else within:
                self.activity.remove(row["id"])

    def _forget_problem(self, scope, but=None):
        for row in self.activity.rows():
            if row["status"] == "attention" and row is not but and self._present(row.get("_scope")) == scope:
                self.activity.remove(row["id"])

    def _forget_solved(self, run):
        """Stopped runs for chosen models lose those that this run is through with."""
        for row in self.activity.rows():
            scope = row.get("_scope")
            if row["status"] != "attention" or row is run.row or row["id"] in self._runs or not scope \
                    or scope["full"] or len(scope["ids"] or ()) < 2:
                continue
            left = self._present_ids(scope["ids"]) - self._present_ids(run.ended)
            if not left:
                self.activity.remove(row["id"])
            elif len(left) < len(scope["ids"]):
                self.activity.patch(row["id"], _scope={**scope, "ids": list(left)})

    def _finish(self, run):
        row = run.row
        if row["done"] < row["count"] or self._runs.get(row["id"]) is not run:
            return
        del self._runs[row["id"]]
        self.activity.patch(row["id"], status="attention" if run.error else "done", phase=None, error=run.error)
        self._forget_solved(run)

    # ------------------------------------------------------------ one model

    async def _fix(self, run, entry):
        """Fetch what a model lacks. Returns its version id, None when CivitAI does not know the file."""
        full = run.row["_scope"]["full"]
        importing = entry.meta["to_import"]
        back = not full and bool(await self._pictures_are_back([entry]))
        if back and not entry.preview:
            entry = await self._older_cover(entry, entry.meta["version_id"])
        if back and entry.meta["user"]["imported"] == older.UNKNOWN:
            return None
        described = _is_described(entry) and not full and not importing
        unknown = _is_listed(entry, run.unknown) and not importing
        if back or described and (entry.preview or unknown):
            return await self._fetch_examples(run, entry, back)
        if unknown:
            return None
        try:
            match = await self._identify(entry, full)
        except LmpError as error:
            if error.code != "not_found":
                raise
            match = None
        self._hear(run)
        gone = False
        if match is None:
            await self.db.run(_remember_unknown, path_key(entry.path), entry.size, entry.mtime_ns)
            match = None if full else await in_thread(_match_of_older, entry)
            gone = match is not None
        if match is None:
            if importing:
                await self._take_over(run, entry)
            return await self._fetch_examples(run, entry) if _is_described(entry) and not full else None
        entry, cover_failed = await self._store(entry, *match, refresh=run.refresh, gone=gone)
        if cover_failed:  # perhaps one of the example images can be the cover
            run.coverless.add(entry.id)
        return entry.meta["version_id"]

    async def _fetch_examples(self, run, entry, refresh=False):
        """Examples compares its list with the disk. When nothing is missing, no request is made."""
        await self.examples.enqueue(entry.meta["model_id"], entry.meta["version_id"], "repair", run.refresh or refresh)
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

    async def _take_over(self, run, entry):
        """CivitAI does not know a model, but the user has worked with it in ComfyUI-Lora-Manager."""
        data = await in_thread(older.read, entry.path)
        await self._take_favorite(entry, data)
        if not entry.preview:
            entry = await self._older_cover(entry, None)
        if not entry.preview and await in_thread(
                lambda: older.has_own(entry.path) and older.away(self.env.older_settings())):
            self.activity.patch(run.row["id"], warning="older_examples_away")
        before = await in_thread(sidecar.own_meta, entry.path)
        texts = {}
        if entry.meta["user"].get("imported") != older.TEXTS:
            texts = older.edits(data, {}, before, entry.meta["user"])
        await self._note_import(entry, older.UNKNOWN, texts)

    async def _take_favorite(self, entry, data):
        if self.library.favorites and data.get("favorite") is True and not entry.meta["user"].get("imported"):
            await in_thread(self.library.favorites.set, entry, True)

    async def _store(self, entry, model, version, file, refresh=False, gone=False):
        """Write what is known about a model beside it and start its example images. → (entry, no cover could be fetched)

        gone: CivitAI no longer has it; model and version are what ComfyUI-Lora-Manager had kept.
        """
        cover_failed = False
        async with self.library.locks.hold(entry.path):
            if not await in_thread(os.path.exists, entry.path):
                raise LmpError("not_found", status=404)
            fields = civitai.meta_fields(model, version, file or {"id": None})
            known = await in_thread(sidecar.read_meta, entry.path)
            before = await in_thread(sidecar.own_meta, entry.path)
            theirs = await in_thread(older.read, entry.path)
            how = known["user"].get("imported")
            data = theirs if known["to_import"] or how == older.UNKNOWN else {}
            image = cover_image(version, self.settings.get("nsfw_mode"))
            if await in_thread(sidecar.find_preview, entry.path):
                level = known["nsfw_level"] if "own_cover" in known["user"] else older.cover_level(theirs)
                if level is None and theirs:  # nobody knows it: it does not get milder
                    level = max(fields["nsfw_level"] or 0, known["nsfw_level"] or 0)
                if level is not None:
                    fields["nsfw_level"] = level  # that of the cover, which stays
            elif image:
                fields["nsfw_level"] = civitai.image_level(image)
                try:
                    await add_cover(self.client, image, entry.path)
                    before = {**before, "nsfw_level": None}  # that was no level of this cover
                except (LmpError, OSError, asyncio.TimeoutError) as error:
                    log.warning("no cover for %s: %s", entry.path, getattr(error, "code", type(error).__name__))
                    cover_failed = True
            if gone:  # what CivitAI had told us itself is newer
                same = before["version_id"] == version["id"]
                fields = {key: value for key, value in fields.items()
                          if value not in (None, []) and not (same and before[key] not in (None, []))}
                fields["version_id"] = version["id"]
                fields.pop("trained_words", None)  # with those of the user among them: see older.edits
            await in_thread(sidecar.write_civitai_meta, entry.path, fields)
            entry = await self.library.refresh(entry)
            if self.library.favorites:
                await in_thread(self.library.favorites.linked, entry)
            if data:
                await self._take_favorite(entry, data)
            mine = {}
            if data and how != older.TEXTS:
                mine = {**older.edits(data, fields, before, known["user"], gone), "imported": older.TEXTS}
            elif how and before["version_id"] not in (None, version["id"]):
                mine = older.follow(known["user"], before, fields)
            if mine:
                await in_thread(sidecar.write_user_meta, entry.path, mine)
                entry = await self.library.refresh(entry)
        if not gone:  # else the images' job writes what is known
            await self.examples.save_info(model, "download")
        # Images that were complete before may lack pictures that only the older manager has.
        examples = self.examples.state(version["id"])
        # And one of them may become the cover: with the level that CivitAI gives it now.
        refresh = refresh or cover_failed or bool(data and examples and examples["state"] in ("done", "none"))
        await self.examples.enqueue(model["id"], version["id"], "repair", refresh)
        if data and not entry.preview:
            highest = max(map(civitai.image_level, version.get("images") or ()), default=0)
            entry = await self._older_cover(entry, version["id"], highest)
        return entry, cover_failed and not entry.preview

    async def _older_cover(self, entry, version_id, unknown=0):
        """CivitAI gives no cover, but perhaps the older manager has saved a picture that can be one.

        unknown: the level of a picture whose level that program does not know.
        """
        saved = await self.older_pictures(version_id, [entry.path])
        images = [image for image in saved.images + saved.own if image_key(image) in saved.files] if saved else []

        def level(image):  # None: nobody knows it
            return max(image["nsfw_level"], *saved.guessed.get(image_key(image), (0,))[:1]) or unknown or None

        return await self._take_cover(entry, [(level(image), saved.files[image_key(image)]) for image in images])

    async def _take_cover(self, entry, pictures):
        """Make the first of these pictures, [(level or None, file)], that can be one the cover of a model without.

        When adult pictures are hidden and the first is one, the mildest comes first.
        """
        if pictures and self.settings.get("nsfw_mode") == "hide" and (pictures[0][0] or 4) >= 4:
            pictures = sorted(pictures, key=lambda picture: picture[0] or 99)
        for level, file in pictures:
            try:
                if await in_thread(os.path.getsize, file) <= MAX_COVER:
                    return await self.fileops.set_cover(entry, file, by_user=False, nsfw_level=level, replace=False)
            except (LmpError, OSError) as error:
                log.warning("no cover for %s: %s", entry.path, getattr(error, "code", type(error).__name__))
        if pictures:  # a second try would end in the same way
            self._coverless.add(entry.id)
        return entry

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


def _scope(ids=None, category=None, folder=None, unmatched=False, to_import=False, full=False):
    return {"ids": ids, "category": category, "folder": folder, "unmatched": unmatched, "to_import": to_import,
            "full": full}


def _is_import(entry):
    return entry.meta["to_import"] or entry.meta["user"].get("imported") in (older.NO_PICTURES, older.UNKNOWN)


def _match_of_older(entry):
    """(model, version, no file) from the data of ComfyUI-Lora-Manager, for a model that CivitAI no longer has."""
    found = older.version_of(older.read(entry.path))
    return (*found, None) if found and entry.meta["version_id"] in (None, found[1]["id"]) else None


def _is_described(entry):
    # content_type is missing in the sidecars of older programs, which know less than ours.
    return all(entry.meta[key] for key in ("model_id", "version_id", "model_name", "content_type"))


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
