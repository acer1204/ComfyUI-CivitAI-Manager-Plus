"""Example images: the pictures and videos of a version, saved for offline use together with the model's texts.

<dir>/<model id>/info.json                          texts of all versions; per saved version the list of its images
<dir>/<model id>/desc/<name>.<ext>                  pictures inside the descriptions
<dir>/<model id>/<version id>/<name>.<ext>          the originals; name = image id, without one the uuid
<dir>/<model id>/<version id>/thumbs/<name>.webp    450 px wide

The files on disk are the progress. A job makes the list, looks what exists and fetches the rest. It only adds:
what CivitAI no longer has stays here and is marked with online: false. What an older manager has saved takes the
place of images that CivitAI no longer has (Examples.older); a picture of the user himself is marked with own: true.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import time
from bisect import insort_left
from collections import deque
from dataclasses import dataclass, field

from . import trash
from .civitai import (IMAGES_PER_PAGE, image_json, image_uuid, in_thread, model_info, original_url, unbroken,
                      usable_username)
from .sanitize import sanitize_html
from .util import (LmpError, LockTable, MEDIA_EXTS, TMP_SUFFIX, is_inside, now_str, path_key, read_json, replace_retry,
                   sniff_media, write_json_atomic)

log = logging.getLogger("lora_manager_plus")

GB = 1024 ** 3
MIN_FREE = 10 * GB
MAX_BYTES = 500 * 1024 ** 2
MAX_DESC_BYTES = 50 * 1024 ** 2
MAX_FETCHES = 4        # images at a time, for the whole program; lists are made one at a time
LISTED_AHEAD = 2       # jobs whose list is ready while earlier ones still fetch
TRIES = 3
RETRY_WAIT = 2         # seconds, times the number of the try
DISK_WAIT = 30         # seconds between two looks at a full drive
NOTIFY_WAIT = 0.5
SOURCES = ("repair", "download", "user")  # who asked; a later one replaces an earlier one of an unfinished job
LIST_LIMIT = 20        # /models never lists more, and neither does the page of the model
MAX_PAGES = 2          # of IMAGES_PER_PAGE each
BLURRED = 4            # the lowest level of an image that is blurred

_NUMBER = re.compile(r"[1-9][0-9]{0,14}")  # "07" is not our name for 7
_FILE = re.compile(r"[0-9A-Za-z-]{1,64}\.(?:" + "|".join(MEDIA_EXTS) + ")")


@dataclass(eq=False)
class _Job:
    model_id: int
    version_id: int
    source: str
    added_at: float
    refresh: bool = False
    complete: dict | None = None            # the state and error of a version of which no image is missing
    images: list | None = None              # None until the list is known
    copies: dict = field(default_factory=dict)  # image_key → a file of an older manager, for what CivitAI has no more
    unlisted: set = field(default_factory=set)  # image_key of what the older manager has and the page does not show
    guessed: dict = field(default_factory=dict)  # image_key → (level, prompt fits) of a copy that may show another one
    todo: deque = field(default_factory=deque)
    tasks: set = field(default_factory=set)
    steps: int = 0                          # tasks whose work has not ended yet
    failed: int = 0
    error: LmpError | None = None
    note: dict | None = None                # about a finished job: nothing went wrong

    @property
    def order(self):
        """What the owner asked for comes before repair runs, the newest first."""
        return self.source == "repair", -self.added_at


class Examples:
    """on_change(version_id) is called in the event loop: at once for a new state, every 0.5 s for new numbers."""

    def __init__(self, env, db, client, settings, thumbs, on_change):
        self._env = env
        self._db = db
        self._client = client
        self._settings = settings
        self._thumbs = thumbs
        self._on_change = on_change
        self.older = None                   # async (version id) → older.Saved, or None
        self._default_dir = None
        self._rows = {}                     # version id → its row of the table example_jobs
        self._jobs = {}                     # version id → unfinished job
        self._queue = []                    # the same jobs in the order of their importance
        self._fetches = set()
        self._listing = None
        self._locks = LockTable()
        self._wake = asyncio.Event()
        self._loop_task = None
        self._hold_until = 0
        self._low_disk = None               # {"needed", "free"} while the drive is too full
        self._touched = set()
        self._timer = None

    # ------------------------------------------------------------ the folder

    def dir(self):
        chosen = self._settings.get("examples_dir")
        if chosen:
            return chosen
        if self._default_dir is None:
            folder = os.path.join(self._env.models_dir, "lmp_examples")
            self._default_dir = folder if _writable(folder) else os.path.join(self._env.data_dir, "examples")
        return self._default_dir

    def check_dir(self, path):
        """The folder that becomes the setting examples_dir when the owner picks `path`. Touches the disk.

        In a folder with other content it is a folder of our own. Raises bad_examples_dir when it cannot be used.
        """
        def bad(reason):
            raise LmpError("bad_examples_dir", params={"reason": reason})

        if not os.path.isabs(path):
            bad("not_absolute")
        if not os.path.isdir(path):
            bad("missing")
        if path_key(path) != path_key(self.dir()) and _is_foreign(path):
            path = os.path.join(path, "lmp_examples")
        real = os.path.realpath(path)
        for category in self._env.category_keys():
            for root in map(os.path.realpath, self._env.roots(category)):
                # A folder above the models would hide all of them, because scans skip examples_dir.
                if is_inside(real, root) or is_inside(root, real):
                    bad("model_folder")
        try:
            os.makedirs(path, exist_ok=True)
        except OSError:
            bad("read_only")
        if not _writable(path):
            bad("read_only")
        return path

    def media_path(self, model_id, version_id, file, thumb=False):
        """The file behind info/<model>/media/<version>/[thumbs/]<file>."""
        return self._existing([model_id, version_id], "thumbs" if thumb else "", file)

    def desc_path(self, model_id, file):
        """The file behind info/<model>/desc/<file>."""
        return self._existing([model_id], "desc", file)

    def _existing(self, ids, subfolder, file):
        ids = [str(id) for id in ids]
        if all(_NUMBER.fullmatch(id) for id in ids) and _FILE.fullmatch(file):
            path = os.path.join(self.dir(), *ids, subfolder, file)
            if os.path.isfile(path) and os.path.isfile(os.path.join(self.dir(), ids[0], "info.json")):
                return path
        raise LmpError("not_found", status=404)

    def _folder(self, model_id, version_id=None):
        parts = [str(int(part)) for part in (model_id, version_id) if part is not None]
        return os.path.join(self.dir(), *parts)

    # ------------------------------------------------------------ jobs, seen from outside

    async def start(self):
        """Continue what is not finished; only jobs that the user stopped stay stopped."""
        for row in await self._db.run(_load_rows):
            self._rows[row["version_id"]] = row
            if row["state"] in ("waiting", "running", "partial"):
                row.update(state="waiting", error=None)
                self._put(_Job(row["model_id"], row["version_id"], row["source"], row["added_at"]))
        self._loop_task = asyncio.create_task(self._loop())

    async def restart(self):
        """The folder has changed: unfinished jobs begin again, so that no version ends up in two folders."""
        jobs, self._queue, self._jobs = self._queue, [], {}
        await _cancel([task for job in jobs for task in job.tasks])
        for job in jobs:
            if job.version_id in self._rows:  # not deleted in the meantime
                self._add(_Job(job.model_id, job.version_id, job.source, job.added_at, job.refresh))

    async def close(self):
        """Unfinished jobs stay in the database and continue at the next start."""
        tasks = [self._loop_task, *(task for job in self._queue for task in job.tasks)]
        self._queue, self._jobs = [], {}
        await _cancel(tasks)
        if self._timer:
            self._timer.cancel()

    async def enqueue(self, model_id, version_id, source="download", refresh=False):
        """Fetch what is missing of a version. refresh: also look for images that are new on CivitAI."""
        job = self._jobs.get(version_id)
        if job:
            job.refresh |= refresh
            if SOURCES.index(source) > SOURCES.index(job.source):
                self._queue.remove(job)
                job.source, job.added_at = source, time.time()
                self._put(job)
                self._set(version_id, source=source, added_at=job.added_at)
            return
        row = self._rows.get(version_id)
        images = None
        if row and row["state"] in ("done", "none") and not self._wants_more(row):
            images = await in_thread(self._complete_set, model_id, version_id)
        complete = None if images is None else {"state": row["state"], "error": row["error"]}
        if complete and not refresh and not any(map(_lacks_prompt, images)):
            if source == "user":
                await self._change_info(
                    model_id, lambda info: _version_entry(info, version_id).update(saved_by="user"))
            saved = sum(image["saved"] for image in images)  # somebody may have deleted what CivitAI no longer has
            self._set(version_id, saved=saved, removed=len(images) - saved)
            return
        self._add(_Job(model_id, version_id, source, time.time(), refresh, complete))

    async def retry(self, version_id):
        row = self._rows.get(version_id)
        if row is None:
            raise LmpError("not_found", status=404)
        await self.enqueue(row["model_id"], version_id, row["source"])

    async def cancel(self, version_id):
        """Stop a job. What is saved stays; what is missing comes with retry() only. After this no file is written.

        Returns whether there was something to stop.
        """
        job = self._jobs.get(version_id)
        if job is None:
            return False
        self._drop(job)
        self._set(version_id, **(job.complete or {"state": "paused", "error": {"code": "cancelled", "params": {}}}))
        await _cancel(job.tasks)
        return True

    async def pause_for_delete(self, version_id):
        """Before the model file is deleted: nobody may write into the folder that is about to go. Returns like cancel."""
        return await self.cancel(version_id)

    def state(self, version_id):
        """{"state": waiting|running|done|partial|paused|none, "expected", "saved", "removed", "failed", "error"}.

        None: never fetched. "none": the author gave no images. `error` of a done or none job is only a remark:
        "gone" (CivitAI no longer has the version) or "examples_limit" (the author posted even more).
        """
        row = self._rows.get(version_id)
        if row is None:
            return None
        state = {key: row[key] for key in ("state", "expected", "saved", "removed", "failed", "error")}
        job = self._jobs.get(version_id)
        if self._low_disk and job and not job.complete:
            state.update(state="paused", error={"code": "disk_full", "params": self._low_disk})
        return state

    # ------------------------------------------------------------ jobs: what runs next

    def _add(self, job):
        if job.version_id in self._jobs:
            return
        self._put(job)
        self._rows.setdefault(job.version_id, {"model_id": job.model_id, "version_id": job.version_id,
                                               "expected": 0, "saved": 0, "removed": 0, "failed": 0, "more": 0})
        self._set(job.version_id, state="waiting", error=None, source=job.source, added_at=job.added_at)

    def _put(self, job):
        self._jobs[job.version_id] = job
        insort_left(self._queue, job, key=lambda job: job.order)  # left: before one of the same moment
        self._wake.set()

    def _drop(self, job):
        self._queue.remove(job)
        del self._jobs[job.version_id]

    async def _loop(self):
        if self._queue:  # only a job that was running can have left temp files
            folders = await asyncio.to_thread(lambda: {self._folder(job.model_id) for job in self._queue})
            await asyncio.to_thread(_remove_temp_files, folders, time.time())
        while True:
            self._wake.clear()
            seconds = await self._start_work() if self._queue else None
            timer = asyncio.get_running_loop().call_later(seconds, self._wake.set) if seconds else None
            await self._wake.wait()
            if timer:
                timer.cancel()

    async def _start_work(self):
        """Fill the free places. Returns after how many seconds to look again, None: when something has ended."""
        hold = self._hold_until - time.monotonic()
        if hold > 0:
            return hold
        free = await asyncio.to_thread(free_space, self.dir())
        low = free is not None and free < MIN_FREE
        if low != bool(self._low_disk):
            self._low_disk = {"needed": MIN_FREE, "free": free} if low else None
            for version_id in self._jobs:
                self._notify(version_id)
        ahead = 0
        for job in list(self._queue):
            if low and not job.complete:  # a refresh goes on: perhaps there is nothing new to fetch
                continue
            if job.images is None and self._listing is None and ahead < LISTED_AHEAD:
                self._listing = self._spawn(job, self._make_list)
            while job.todo and len(self._fetches) < MAX_FETCHES:
                self._fetches.add(self._spawn(job, self._fetch, job.todo.popleft()))
            ahead += bool(job.todo)
            if len(self._fetches) == MAX_FETCHES and (self._listing or ahead >= LISTED_AHEAD):
                break
        return DISK_WAIT if low else None

    def _spawn(self, job, step, *args):
        def ended(task):
            job.tasks.discard(task)
            self._fetches.discard(task)
            if self._listing is task:
                self._listing = None
            self._wake.set()

        job.steps += 1
        task = asyncio.create_task(self._guard(job, step, *args))
        job.tasks.add(task)
        task.add_done_callback(ended)
        return task

    async def _guard(self, job, step, *args):
        """Run one step of a job. The last step also finishes the job."""
        try:
            await step(job, *args)
        except LmpError as error:
            job.error = error
        except OSError as error:
            log.warning("example images of version %s: %s", job.version_id, error)
            job.error = LmpError("write_failed")
        except Exception:
            log.exception("example images of version %s", job.version_id)
            job.error = LmpError("internal")
        job.steps -= 1
        if (job.images is not None or job.error) and not job.todo and not job.steps:
            await self._finish(job)

    def _hold(self, error):
        """CivitAI answered 429: everybody waits."""
        self._hold_until = max(self._hold_until, time.monotonic() + error.params["retry_after"])

    # ------------------------------------------------------------ jobs: the steps

    async def _make_list(self, job):
        self._set(job.version_id, state="running", error=None)
        model = listing = None
        older = await self.older(job.version_id) if self.older else None
        job.copies, job.guessed = (older.files, older.guessed) if older else ({}, {})
        known = await in_thread(self._saved_images, job.model_id, job.version_id)
        if job.refresh:
            known = [image for image in known if image["meta"]]  # perhaps the others have a prompt by now
        try:
            model = await self._client.model(job.model_id, fresh=job.refresh)
            if not job.refresh and all(version["id"] != job.version_id for version in model["modelVersions"]):
                model = await self._client.model(job.model_id, fresh=True)  # newer than the answer in the cache
            listing = await list_images(
                self._client, model, job.version_id, self._settings.get("all_examples"), job.refresh, known)
        except LmpError as error:
            if error.code == "rate_limited":
                return self._hold(error)
            if error.code == "not_found":
                job.note = {"code": "gone", "params": {}}
            elif not job.complete:  # else only what is new stays unknown
                raise
        if listing and listing.error:
            if listing.error.code == "rate_limited":
                return self._hold(listing.error)
            if not job.complete:
                job.error = listing.error
        elif listing and listing.limited:
            job.note = {"code": "examples_limit", "params": {"max": MAX_PAGES * IMAGES_PER_PAGE}}

        gone = bool(older and older.model and job.note) and listing is None
        saved_by = "user" if job.source == "user" else None

        def merge(info):
            found = listing
            if gone and not _known_version(info, job.version_id):
                _merge_model(info, model_info(older.model, self._picture), saved_by)
            if gone and not _version_entry(info, job.version_id).get("images"):
                found = Listing([dict(image) for image in older.images], unsure=True)
            if model:
                _merge_model(info, model_info(model, self._picture), saved_by)
            elif info and job.note:
                info["gone"] = info.get("gone") or now_str()
            if not info:
                return []
            # A job that ended early has not noted what it had saved.
            _match_files(self._folder(job.model_id, job.version_id), _version_entry(info, job.version_id).get("images") or [])
            return _merge_images(info, job, found, older)

        images = await self._change_info(job.model_id, merge)
        todo = await in_thread(_missing_files, self._folder(job.model_id, job.version_id), images, job.copies)
        if listing and not listing.error or job.note:  # from here on no other task runs before the end
            self._rows[job.version_id]["more"] = int(bool(listing and listing.more))
        job.images, job.todo = images, deque(todo)
        if job.complete and any(not image["file"] for image in todo):  # the author has added some
            job.complete = None
            self._set(job.version_id, state="running")
        self._count(job)

    async def _fetch(self, job, image):
        for attempt in range(1, TRIES + 1):
            error = None
            if attempt == TRIES and image_key(image) in job.unlisted:
                image["online"] = False  # nobody has said that CivitAI still has it: take the copy
            try:
                await self._save_files(job, image)
                break
            except LmpError as caught:
                error = caught
            except OSError as caught:
                log.warning("example image of version %s: %s", job.version_id, caught)
                error = LmpError("write_failed")
            if error.code == "rate_limited":
                job.todo.appendleft(image)
                return self._hold(error)
            if error.code in ("not_found", "file_too_large"):
                break
            if attempt < TRIES:
                await asyncio.sleep(RETRY_WAIT * attempt)
        if error and error.code == "not_found":
            image["online"] = False
        elif error:
            job.failed += 1
            job.error = error
        self._count(job)

    async def _save_files(self, job, image):
        folder, name = self._folder(job.model_id, job.version_id), _stem(image)
        if not image["file"]:
            image["file"] = await self._original_or_copy(job, image, folder, name)
            image["saved"] = True
            self._count(job)
        if await unbroken(self._thumbs.make(os.path.join(folder, image["file"]),
                                            os.path.join(folder, "thumbs", f"{name}.webp"))):
            image["thumb"] = f"{name}.webp"
            return
        if not image["thumb_url"]:
            return
        try:
            image["thumb"] = await self._download(image["thumb_url"], os.path.join(folder, "thumbs"), name, MAX_BYTES)
        except (LmpError, OSError):
            log.info("no small picture for example image %s", name)

    async def _original_or_copy(self, job, image, folder, name):
        """The file name of an image: the original from CivitAI, else the copy that an older manager has saved."""
        key, before = image_key(image), dict(image)
        copy = job.copies.get(key)
        try:
            if not image["online"]:
                raise LmpError("not_found", status=404)
            return await self._download(original_url(image["url"]), folder, name, MAX_BYTES)
        except LmpError as error:
            if copy and error.code == "not_found":
                image["online"] = False
                if key in job.guessed:
                    level, prompt_fits = job.guessed[key]
                    image.update(guessed=True, nsfw_level=max(image["nsfw_level"], level))
                    if not prompt_fits:
                        image.update(meta=None, has_meta=False)
                    # Before the file is there: nobody may see it with the level of another image.
                    await self._change_info(job.model_id, lambda info: _update_image(info, job.version_id, image))
                file = await in_thread(_copy_media, copy, folder, name)
                if file:
                    return file
                image.clear()
                image.update(before)
                del job.copies[key]
            raise

    async def _download(self, url, folder, name, max_bytes):
        temp = os.path.join(folder, name + TMP_SUFFIX)
        file = f"{name}.{await self._client.fetch_media(url, temp, max_bytes)}"
        await in_thread(replace_retry, temp, os.path.join(folder, file))
        return file

    async def _finish(self, job):
        if job.images is not None:
            try:
                pictures = await self._save_description_images(job)
                await self._change_info(job.model_id, lambda info: _store(info, job, pictures))
            except OSError as error:
                log.warning("info.json of model %s: %s", job.model_id, error)
                job.error = LmpError("write_failed")
            except Exception:
                log.exception("example images of version %s", job.version_id)
                job.error = LmpError("internal")
        if job.error:
            state, error = "partial", job.error.as_dict()
        else:
            state, error = "done" if job.images else "none", job.note
        self._drop(job)
        self._set(job.version_id, state=state, error=error)

    async def _save_description_images(self, job):
        """{address: file name} of the pictures in the descriptions. A missing one stays an online picture."""
        info = await in_thread(self._read_info, job.model_id)
        if not info:
            return {}
        texts = [info["model"]["description_html"]]
        texts += [v["description_html"] for v in info["model"]["versions"] if v["id"] == job.version_id]
        wanted = []
        for text in texts:
            sanitize_html(text, wanted.append)
        saved, folder = {}, os.path.join(self._folder(job.model_id), "desc")
        have = await in_thread(self._desc_files, info, job.model_id)
        for url in dict.fromkeys(wanted):
            if url in have:
                continue
            await in_thread(lambda: os.makedirs(folder, exist_ok=True))
            try:
                saved[url] = await self._download(url, folder, image_uuid(url) or _digest(url), MAX_DESC_BYTES)
            except (LmpError, OSError):
                log.info("a description picture of model %s could not be saved", job.model_id)
        return saved

    # ------------------------------------------------------------ jobs: numbers and messages

    def _count(self, job):
        if self._jobs.get(job.version_id) is not job:
            return
        saved = sum(1 for image in job.images if image["file"])
        removed = sum(1 for image in job.images
                      if not image["file"] and not image["online"] and image_key(image) not in job.copies)
        self._rows[job.version_id].update(expected=len(job.images), saved=saved, removed=removed, failed=job.failed)
        self._touched.add(job.version_id)
        if self._timer is None:
            self._timer = asyncio.get_running_loop().call_later(NOTIFY_WAIT, self._notify_touched)

    def _set(self, version_id, **fields):
        row = self._rows[version_id]
        row.update(fields)
        job = self._jobs.get(version_id)
        if not job or not job.complete:  # else the database keeps the state from before, in case the program ends
            self._db.run_nowait(_save_row, dict(row))
        self._notify(version_id)

    def _notify_touched(self):
        self._timer = None
        for version_id in list(self._touched):
            self._notify(version_id)

    def _notify(self, version_id):
        self._touched.discard(version_id)
        try:
            self._on_change(version_id)
        except Exception:
            log.exception("a listener for example images failed")

    # ------------------------------------------------------------ info.json

    def _read_info(self, model_id, quarantine=False):
        return _read_info(self._folder(model_id), quarantine)

    async def _change_info(self, model_id, change):
        """Read, change(info), write. Returns the result of change. An info that stays empty is not written."""
        path = os.path.join(self._folder(model_id), "info.json")

        def job():
            info = self._read_info(model_id, quarantine=True)
            result = change(info)
            if info:
                write_json_atomic(path, info)
            return result

        async with self._locks.hold(path):
            return await in_thread(job)

    def _picture(self, src):
        return src if self._client.is_media_url(src) else None

    def _desc_files(self, info, model_id):
        """{address: file name} of the description pictures that are on the disk."""
        there = set(_names(os.path.join(self._folder(model_id), "desc")))
        return {url: file for url, file in info["desc_images"].items() if file in there}

    def _saved_images(self, model_id, version_id):
        return _version_entry(self._read_info(model_id), version_id).get("images", [])

    def _complete_set(self, model_id, version_id):
        """The images of a version when none is missing, else None."""
        images = _version_entry(self._read_info(model_id), version_id).get("images")
        if images is None:
            return None
        _match_files(self._folder(model_id, version_id), images)
        return images if all(image["file"] or not image["online"] for image in images) else None

    async def incomplete(self, versions):
        """Which of these finished versions lack files that were there, or images that the settings ask for now.

        {version_id: model_id} → version ids.
        """
        def look():
            if not os.path.isdir(os.path.dirname(self.dir())):  # the drive is away, and the images with it
                return set()
            # To open thousands of files can take half a minute, to count them does not.
            return {version_id for version_id, model_id in versions.items()
                    if self._wants_more(self._rows[version_id])
                    or len(_media_files(self._folder(model_id, version_id))) < self._rows[version_id]["saved"]
                    and self._complete_set(model_id, version_id) is None}

        return await in_thread(look) if versions else set()

    def _wants_more(self, row):
        """Was only the page of the model asked, and the owner wants everything of the author by now?"""
        return bool(row["more"]) and self._settings.get("all_examples")

    async def save_info(self, raw_model, saved_by):
        """Write or merge the texts of all versions. saved_by: "download", "user", or None to keep what is there."""
        await self._change_info(
            raw_model["id"], lambda info: _merge_model(info, model_info(raw_model, self._picture), saved_by))

    async def mark_gone(self, model_id):
        """CivitAI no longer has this model. What is saved stays."""
        await self._change_info(
            model_id, lambda info: info and info.update(gone=info.get("gone") or now_str()))

    async def load_info(self, model_id, newer=None):
        """{"model": ModelInfo, "saved_at", "saved_by", "gone"} without any network, or None.

        Every version has two more keys: "saved_by" ("download", "user", or None without saved images)
        and "gone" (the day it was found missing on CivitAI, or None).
        newer: an answer of CivitAI that is merged into the result, but not into the file.
        """
        def job():
            info = self._read_info(model_id)
            if not info:
                return None
            if newer:
                _merge_model(info, model_info(newer, self._picture), None)
            local = {url: f"info/{model_id}/desc/{file}" for url, file in self._desc_files(info, model_id).items()}
            model = info["model"]
            for part in (model, *model["versions"]):
                part["description_html"] = sanitize_html(
                    part["description_html"], lambda src: local.get(src) or self._picture(src))
            for version in model["versions"]:
                version["saved_by"] = _version_entry(info, version["id"]).get("saved_by")
            model["gone"] = info["gone"]
            return {"model": model, **{key: info[key] for key in ("saved_at", "saved_by", "gone")}}

        return await in_thread(job)

    async def load_images(self, model_id, version_id):
        """The known images of a version, with local addresses where the file is saved; None: never fetched."""
        def job():
            images = _version_entry(self._read_info(model_id), version_id).get("images")
            if images is None:
                return None
            _match_files(self._folder(model_id, version_id), images)
            base = f"info/{model_id}/media/{version_id}"
            shown = []
            for image in images:
                file, thumb = image.pop("file"), image.pop("thumb")
                if file:
                    image["url"] = f"{base}/{file}"
                    if thumb:
                        image["thumb_url"] = f"{base}/thumbs/{thumb}"
                    elif image["type"] == "image":
                        image["thumb_url"] = image["url"]
                if file or image["online"]:
                    shown.append(image)
            return shown

        return await in_thread(job)

    async def saved_files(self, model_id, version_id):
        """[(image, file)] of the images of a version that are on the disk, in the order of the list."""
        def job():
            images, folder = self._saved_images(model_id, version_id), self._folder(model_id, version_id)
            _match_files(folder, images)
            return [(image, os.path.join(folder, image["file"])) for image in images if image["file"]]

        # On Windows nobody can read a file that is just being replaced.
        async with self._locks.hold(os.path.join(self._folder(model_id), "info.json")):
            return await in_thread(job)

    async def online_images(self, model_id, version_id):
        """The same list as a job would make, without saving anything. The client keeps the answers for 5 minutes."""
        model = await self._client.model(model_id)
        return (await list_images(self._client, model, version_id, self._settings.get("all_examples"))).images

    # ------------------------------------------------------------ storage

    def _is_ours(self, model_id, version_id):
        """Only a folder that the table of jobs or our info.json names as a version is ours. Nothing else is touched."""
        row = self._rows.get(version_id)
        return bool(row and row["model_id"] == model_id or _version_entry(self._read_info(model_id), version_id))

    async def usage(self, installed_versions, favorite_models):
        """{"bytes", "versions", "free", "orphans": [{"model_id", "version_id", "name", "bytes"}]}.

        Orphans are safe to clean up: info.json knows them, no installed file, no favourite, not saved on purpose,
        still on CivitAI.
        """
        needed = set(installed_versions) | set(self._jobs)
        ours = {}
        for version_id, row in self._rows.items():
            ours.setdefault(row["model_id"], set()).add(version_id)
        return await in_thread(self._usage, needed, set(favorite_models), ours)

    def _usage(self, needed, favorites, ours):
        total = versions = 0
        orphans = []
        for model_id in sorted(_numbers(self.dir())):
            folder, known, info = self._folder(model_id), ours.get(model_id, set()), {}
            there = _numbers(folder)
            unneeded = set() if model_id in favorites else there - needed
            if not known or unneeded or there - known:  # reading them all takes long
                info = self._read_info(model_id)
            if not known and not info:
                continue
            total += _size(os.path.join(folder, "info.json")) + _size(os.path.join(folder, "desc"))
            for version_id in sorted(there):
                entry = _version_entry(info, version_id)
                size = _size(os.path.join(folder, str(version_id))) if entry or version_id in known else 0
                total += size
                versions += size > 0
                if size and version_id in unneeded and not _is_worth_keeping(info, version_id):
                    orphans.append({"model_id": model_id, "version_id": version_id, "bytes": size,
                                    "name": f"{info['model']['name']} {_known_version(info, version_id)['name']}"})
        return {"bytes": total, "versions": versions, "free": free_space(self.dir()), "orphans": orphans}

    async def saved(self, versions):
        """{version_id: {"count", "bytes" with the thumbs, "keep"}} of the versions that have saved images.

        versions: {version_id: model_id}. keep: see _is_worth_keeping.
        """
        def job():
            found = {}
            for version_id, model_id in versions.items():
                folder = self._folder(model_id, version_id)
                count = len(_media_files(folder))
                if count and self._is_ours(model_id, version_id):
                    found[version_id] = {"count": count, "bytes": _size(folder),
                                         "keep": _is_worth_keeping(self._read_info(model_id), version_id)}
            return found

        return await in_thread(job)

    async def delete_version(self, model_id, version_id, permanent=False):
        """Move the images of a version to the recycle bin as one item. Texts and prompts stay."""
        await self.pause_for_delete(version_id)
        folder = self._folder(model_id, version_id)
        if await in_thread(lambda: self._is_ours(model_id, version_id) and os.path.isdir(folder)):
            if permanent:
                await in_thread(shutil.rmtree, folder)
            else:
                await trash.to_trash([folder])
        if self._rows.pop(version_id, None):
            self._db.run_nowait(_delete_row, version_id)

        def forget(info):
            entry = _version_entry(info, version_id)
            entry.pop("saved_by", None)
            _match_files(folder, entry.get("images", []))

        await self._change_info(model_id, forget)
        self._notify(version_id)


# ---------------------------------------------------------------- the list

@dataclass
class Listing:
    images: list
    more: bool = False               # the author may have posted more than the page shows, and nobody has asked
    limited: bool = False            # the author posted even more than MAX_PAGES
    unsure: bool = False             # there may be more, but without a user name nobody can ask for them
    error: LmpError | None = None    # what comes after a full page, or the prompts of it, could not be asked for


async def list_images(client, model, version_id, everything, fresh=False, known=()):
    """The example images of a version as ImageJSON, in the author's order.

    What /models lists is what the page of the model shows. It is all that the author posted for the version unless it
    lists exactly 20; then everything adds the rest. Prompts: the first 10 come with the version, the others from the
    image endpoint.
    known: saved images of an earlier run, whose prompts need no second question.
    """
    raw = next((version for version in model["modelVersions"] if version["id"] == version_id), None)
    try:
        detail = await client.version(version_id, fresh=fresh)
    except LmpError as error:
        if raw is None or error.code != "not_found":
            raise
        detail = {}
    listed = (raw or {}).get("images") or []
    images = {}
    for image in map(image_json, listed):
        images.setdefault(image_key(image), image)
    for image in map(image_json, detail.get("images") or []):
        images.setdefault(image_key(image), image).update(meta=image["meta"], has_meta=image["meta"] is not None)
    for old in known:
        image = images.get(image_key(old))
        if image and image["meta"] is None and (old["meta"] or not old["has_meta"]):
            image.update(meta=old["meta"], has_meta=old["has_meta"])

    listing = Listing(list(images.values()))
    creator = (model.get("creator") or {}).get("username")
    full = len(listed) >= LIST_LIMIT
    listing.more = full and not everything
    cut_off = full and everything and usable_username(creator)
    listing.unsure = full and everything and not cut_off
    without = [image for image in listing.images if _lacks_prompt(image)]
    try:
        if cut_off or (without and usable_username(creator)):
            await _ask_for_creator(client, version_id, creator, images, listing, cut_off, fresh)
        else:
            for image in without:
                answer = await client.image(image["image_id"]) if image["image_id"] else None
                meta = image_json(answer)["meta"] if answer else None
                image.update(meta=meta, has_meta=meta is not None)
    except LmpError as error:
        if full and usable_username(creator) or error.code == "rate_limited":
            listing.error = error
        else:
            log.info("no prompts for some example images of version %s: %s", version_id, error.code)
    return listing


async def _ask_for_creator(client, version_id, creator, images, listing, cut_off, fresh):
    more, cursor = {}, None
    for _ in range(MAX_PAGES):
        answer = await client.images(version_id, creator, cursor, fresh)
        for item in answer["items"]:
            if (item.get("username") or "").lower() != creator.lower():
                continue
            image = image_json(item)
            if image_key(image) in images:
                images[image_key(image)]["meta"] = images[image_key(image)]["meta"] or image["meta"]
            else:
                more.setdefault(image_key(image), (item.get("postId") or 0, image))
        cursor = answer["next_cursor"]
        if not cursor or not (cut_off or any(_lacks_prompt(image) for image in images.values())):
            break
    for image in images.values():
        image["has_meta"] = image["meta"] is not None
    if cut_off:
        listing.images += [image for _, image in sorted(more.values(), key=lambda pair: pair[0])]
        listing.limited = bool(cursor)


def _lacks_prompt(image):
    return image["has_meta"] and image["meta"] is None


def image_key(image):
    """The same for one image in every answer. File names are not."""
    return image["uuid"] or image["image_id"] or image["url"]


def _stem(image):
    return str(image["image_id"] or image["uuid"] or _digest(image["url"]))


def _digest(text):
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:32]


# ---------------------------------------------------------------- the content of info.json

def _read_info(folder, quarantine=False):
    """{} without a usable one. Only somebody who is about to write moves a damaged file aside (quarantine)."""
    info = read_json(os.path.join(folder, "info.json"), {}, quarantine=quarantine)
    return info if isinstance(info, dict) and isinstance(info.get("model"), dict) else {}


def _is_foreign(folder):
    """Has a folder content, but none of ours?"""
    try:
        return bool(os.listdir(folder)) and not any(
            _read_info(os.path.join(folder, str(id))) for id in _numbers(folder))
    except OSError:
        return True


def _version_entry(info, version_id):
    """{"saved_by", "images"} of a version, or a new empty dict."""
    return (info.get("examples") or {}).get(str(version_id), {})


def _known_version(info, version_id):
    """The texts of a version, or an empty dict."""
    return next((v for v in (info.get("model") or {}).get("versions", ()) if v["id"] == version_id), {})


def _is_worth_keeping(info, version_id):
    """Images that were saved on purpose, that CivitAI no longer has, or that info.json says too little about."""
    version, entry = _known_version(info, version_id), _version_entry(info, version_id)
    return bool(not version or version.get("gone") or info.get("gone") or entry.get("saved_by") != "download"
                or any(image.get("saved") and not image.get("online") for image in entry.get("images") or ()))


def _merge_model(info, model, saved_by):
    """Take the newer texts, but lose nothing that CivitAI no longer has."""
    old = info.get("model") or {}
    left = {version["id"]: version for version in old.get("versions", [])}
    versions = [{**_newer(left.pop(version["id"], {}), version), "gone": None} for version in model["versions"]]
    versions += [{**version, "gone": version["gone"] or now_str()} for version in left.values()]
    info["model"] = {**_newer(old, model), "versions": versions}
    info["saved_by"] = saved_by or info.get("saved_by") or "download"
    info["saved_at"], info["gone"] = now_str(), None
    info.setdefault("examples", {})
    info.setdefault("desc_images", {})


def _newer(old, new):
    return {**old, **{key: value for key, value in new.items() if key not in old or value not in (None, "", [])}}


def _merge_images(info, job, listing, older=None):
    entry = info["examples"].setdefault(str(job.version_id), {"images": []})
    _mark(entry, job)
    old = {image_key(image): image for image in entry["images"]}
    if listing:
        images = []
        for image in listing.images:
            before = old.pop(image_key(image), None)
            if before and before.get("guessed") and before["saved"]:
                image = before  # the file may show another image than the one that CivitAI describes
            elif before and image["meta"] is None:
                image = {**image, "meta": before["meta"], "has_meta": image["has_meta"] or before["has_meta"]}
            images.append({**image, "file": None, "thumb": None})
        # An incomplete list says nothing about the images that are not in it.
        complete = not (listing.error or listing.more or listing.limited or listing.unsure)
        images += [{**image, "online": image["online"] and not complete} for image in old.values()
                   if image["saved"] or not image["online"] or not listing.more]  # else it would be fetched
        entry["images"] = images
    if older:
        listed = set(map(image_key, entry["images"]))
        level = max((image["nsfw_level"] for image in entry["images"] if not image.get("own")), default=0)
        # What is only missing on the page may still be on CivitAI: the original is better than the copy.
        online = bool(listing and listing.more)
        added = [{**image, "online": online and image["online"], "file": None, "thumb": None}
                 for image in older.images + older.own
                 if image_key(image) in older.files and image_key(image) not in listed]
        for image in added:
            if image.get("own") and level >= BLURRED:  # of an adult model, and the user has given it no level
                image["nsfw_level"] = image["nsfw_level"] or level
        entry["images"] = entry["images"] + added
        job.unlisted = {image_key(image) for image in added if image["online"]}
    return entry["images"]


def _update_image(info, version_id, image):
    for known in _version_entry(info, version_id).get("images") or ():
        if image_key(known) == image_key(image):
            known.update({**image, "file": None, "thumb": None})


def _mark(entry, job):
    # What the owner saved on purpose stays marked, whoever fetches more of it later.
    if job.source == "user" or not entry.get("saved_by"):
        entry["saved_by"] = "user" if job.source == "user" else "download"


def _store(info, job, pictures):
    if info:
        entry = info["examples"].setdefault(str(job.version_id), {"images": []})
        entry["images"] = job.images
        _mark(entry, job)
        info["desc_images"].update(pictures)


# ---------------------------------------------------------------- files (blocking: only in threads)

def _media_files(folder):
    """{stem: file name} of the finished images in a folder."""
    try:
        with os.scandir(folder) as items:
            return {item.name.rpartition(".")[0]: item.name for item in items
                    if _FILE.fullmatch(item.name) and item.is_file()}
    except FileNotFoundError:
        return {}


def _match_files(folder, images):
    files, thumbs = _media_files(folder), _media_files(os.path.join(folder, "thumbs"))
    for image in images:
        image["file"], image["thumb"] = files.get(_stem(image)), thumbs.get(_stem(image))
        image["saved"] = image["file"] is not None


def _missing_files(folder, images, copies=()):
    """The images that still need work. Creates the folders for them. copies: the image_key of those with a copy."""
    _match_files(folder, images)
    todo = [image for image in images
            if (not image["thumb"] if image["file"] else image["online"] or image_key(image) in copies)]
    if todo:
        os.makedirs(os.path.join(folder, "thumbs"), exist_ok=True)
    return todo


def _copy_media(source, folder, name):
    """Copy a picture or video of another program under our name. Returns the file name, None when it is unusable."""
    temp = os.path.join(folder, name + TMP_SUFFIX)
    try:
        with open(source, "rb") as f:
            ext = sniff_media(f.read(32))
        if ext is None or os.path.getsize(source) > MAX_BYTES:
            return None
    except OSError as error:
        log.info("cannot read %s: %s", source, error)
        return None
    try:
        shutil.copyfile(source, temp)
        replace_retry(temp, os.path.join(folder, f"{name}.{ext}"))
    except BaseException:
        if os.path.exists(temp):
            os.unlink(temp)
        raise
    return f"{name}.{ext}"


def _names(folder):
    return os.listdir(folder) if os.path.isdir(folder) else []


def _numbers(folder):
    """The folders in a folder whose names can be the id of a model or a version."""
    return {int(name) for name in _names(folder)
            if _NUMBER.fullmatch(name) and os.path.isdir(os.path.join(folder, name))}


def _size(path):
    """Bytes of a file or of everything in a folder."""
    paths = [path]
    if os.path.isdir(path):
        paths = [os.path.join(folder, name) for folder, _, names in os.walk(path) for name in names]
    total = 0
    for path in paths:
        try:
            total += os.path.getsize(path)
        except OSError:
            pass  # finished or removed in this moment
    return total


def _remove_temp_files(folders, before):
    """Our own unfinished files of an earlier run."""
    for path, _, names in (found for folder in folders for found in os.walk(folder)):
        for name in names:
            if name.endswith(TMP_SUFFIX):
                try:
                    if os.path.getmtime(os.path.join(path, name)) < before:
                        os.unlink(os.path.join(path, name))
                except OSError as error:
                    log.info("left-over file: %s", error)


def _nearest_existing(folder):
    while not os.path.isdir(folder) and os.path.dirname(folder) != folder:
        folder = os.path.dirname(folder)
    return folder


def free_space(folder):
    """Free bytes on the drive of a folder that may not exist yet; None when the drive is not there."""
    try:
        return shutil.disk_usage(_nearest_existing(folder)).free
    except OSError:
        return None


def _writable(folder):
    # os.access says nothing useful about folders on Windows.
    probe = os.path.join(_nearest_existing(folder), f".write-test-{os.getpid()}{TMP_SUFFIX}")
    try:
        os.close(os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        os.unlink(probe)
        return True
    except OSError:
        return False


async def _cancel(tasks):
    tasks = [task for task in tasks if task]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


# ---------------------------------------------------------------- table example_jobs

_COLUMNS = ("model_id", "version_id", "state", "expected", "saved", "removed", "failed", "error", "source", "added_at",
            "more")


def _load_rows(conn):
    rows = [dict(zip(_COLUMNS, row)) for row in conn.execute(f"SELECT {', '.join(_COLUMNS)} FROM example_jobs")]
    for row in rows:
        row["error"] = json.loads(row["error"]) if row["error"] else None
    return rows


def _save_row(conn, row):
    row["error"] = json.dumps(row["error"]) if row["error"] else None
    conn.execute(f"INSERT OR REPLACE INTO example_jobs({', '.join(_COLUMNS)}) VALUES({', '.join('?' * len(_COLUMNS))})",
                 [row[column] for column in _COLUMNS])


def _delete_row(conn, version_id):
    conn.execute("DELETE FROM example_jobs WHERE version_id = ?", (version_id,))
