"""Index of the model files on disk, kept in memory and in lmp.db.

Entries are never changed in place: a change puts a new Entry into the index. Index changes happen
on the event loop only; disk work runs in this module's pool.
"""

import asyncio
import hashlib
import json
import logging
import os
import stat as stat_flags
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import NamedTuple

from . import sidecar
from .db import MEMORY
from .util import (LmpError, LockTable, Places, as_on_disk, entry_id, in_folder, is_inside, is_model_file, json_text,
                   media_kind, path_key)

log = logging.getLogger("lora_manager_plus")

READERS = 16
WAVE = 128          # files read before the next batch of cards appears
CHUNK = 1000        # entries put into the index without giving the event loop a turn
INDEX_VERSION = 2   # part of every signature: a higher number makes the next scan read all sidecars again
NEVER = float("-inf")
CIVITAI_SITE = "https://civitai.red"

# What the folder column can show below the base models, in place of the folders on the disk
GROUPS = {"author": lambda meta: meta["creator"], "kind": lambda meta: sidecar.kind_of(meta["tags"])}
UNKNOWN = "?"  # the level of a model of which this is not known
NO_SLASHES = str.maketrans("/\\", "\u2215\u2216")


@dataclass(slots=True, eq=False)
class Entry:
    id: str
    category: str
    root_index: int
    root: str
    path: str
    rel: str            # "/"-separated, with extension
    folder: str         # "/"-separated, "" = directly in the root
    stem: str
    size: int
    mtime_ns: int
    dev: int
    ino: int
    offline: bool
    meta: dict          # sidecar.read_meta
    preview: str | None
    preview_type: str | None
    preview_mtime: int | None
    side_sig: str
    search: str = field(init=False, repr=False)
    published: float = field(init=False, repr=False)
    added: float = field(init=False, repr=False)

    def __post_init__(self):
        meta = self.meta
        words = [self.stem, meta["model_name"], meta["creator"], meta["base_model"], meta["notes"],
                 *meta["tags"], *meta["trained_words"]]
        self.search = "\n".join(word for word in words if word).casefold()
        self.added = _timestamp(meta["download_date"]) or self.mtime_ns / 1e9
        self.published = _timestamp(meta["published_at"]) or self.added

    @property
    def file_name(self):
        return self.rel.rpartition("/")[2]


class _Found(NamedTuple):
    """One model file as the folder listing shows it."""
    id: str
    root_index: int
    root: str
    path: str
    rel: str
    folder: str
    stem: str
    size: int
    mtime_ns: int
    side_sig: str
    preview: str | None
    preview_mtime: int | None
    names: dict


class Library:
    def __init__(self, env, db, settings, thumbs, tasks, examples_dir):
        self.locks = LockTable()
        self.places = Places()
        self.on_change = []         # called with (category) on the event loop
        self.before_rename = []     # awaited with (category, folder): close the files that you have open in it
        self.on_rename = []         # called with (category, folder, new folder) as soon as a folder has got its new name
        self.favorites = None       # Favorites
        self.updates_for = None     # version_id -> {"version_id", "version_name"} | None
        self.examples_for = None    # version_id -> Examples.state(version_id)
        self._env = env
        self._db = db
        self._thumbs = thumbs
        self._tasks = tasks
        self._examples_dir = examples_dir
        self._pool = ThreadPoolExecutor(READERS, thread_name_prefix="lmp-scan")
        categories = env.category_keys()
        self._entries = {category: {} for category in categories}
        self._stems = {category: Counter() for category in categories}
        self._folders = {category: {} for category in categories}   # root -> set of rel folders
        self._links = {category: {} for category in categories}     # root -> set of real paths
        self._versions, self._models, self._names = {}, {}, {}      # value -> {(category, id): Entry}
        self._known = set()         # categories with a finished scan, also in an earlier run
        self._scanned = {}          # category -> time.monotonic() of the last scan
        self._active = Counter()    # category -> scans running or waiting
        self._scan_locks = {category: asyncio.Lock() for category in categories}
        self._touched = {category: set() for category in categories}
        self._new_folders = {category: {} for category in categories}   # like _folders, since the scan began
        self._jobs = set()
        self._moved = {}            # old id -> new id of the models renamed or moved since the start
        self._moving = {}           # old id -> entry of the models that are on their way

    # ------------------------------------------------------------ life

    async def start(self):
        """Load the index of the last run."""
        roots = {category: self._env.roots(category) for category in self._entries}
        for category, state in (await self._db.run(_db_states)).items():
            if category in self._entries:
                self._known.add(category)
                self._folders[category] = {root: set(rels) for root, rels in state["folders"].items()}
                self._links[category] = {root: set(paths) for root, paths in state["links"].items()}
        last = 0
        while rows := await self._db.run(_db_rows, last):
            last = rows[-1][0]
            entries, unusable = await self._in_pool(_from_rows, rows, roots)
            for entry in entries:
                self._put(entry)
            if unusable:
                self._db.run_nowait(_db_drop, unusable)

    async def close(self):
        for job in self._jobs:
            job.cancel()
        await asyncio.gather(*self._jobs, return_exceptions=True)
        self._pool.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------ scan

    async def ensure(self, category, max_age=30):
        """Return at once; look at the disk in the background when the last look is too old."""
        self._bucket(category)
        if self._active[category] or time.monotonic() - self._scanned.get(category, NEVER) < max_age:
            return
        self._active[category] += 1  # before the job runs, so scanning() is right at once

        async def job(task=None):
            try:
                await self.scan(category, task=task)
            finally:
                self._active[category] -= 1

        if category in self._known:
            running = asyncio.create_task(job())
            self._jobs.add(running)
            running.add_done_callback(self._rescan_done)
        else:
            self._tasks.start("scan", job, exclusive=False)

    def _rescan_done(self, job):
        self._jobs.discard(job)
        if not job.cancelled() and job.exception():
            log.error("library scan failed", exc_info=job.exception())

    def scanning(self, category):
        return self._active[category] > 0

    async def scan(self, category, force=False, task=None):
        """Bring the index in line with the disk and return the number of models.

        force reads every sidecar again. A Task gets total/done and can cancel between two batches.
        """
        self._bucket(category)
        self._active[category] += 1
        try:
            async with self._scan_locks[category]:
                await self._scan(category, force, task)
        finally:
            self._active[category] -= 1
            self._scanned[category] = time.monotonic()
        return len(self._entries[category])

    async def _scan(self, category, force, task):
        # Entries that other code registers or forgets from now on are newer than what this scan saw.
        self._touched[category] = set()
        self._new_folders[category] = {}
        roots = self._env.roots(category)
        survey = await self._in_pool(_survey, dict(self._entries[category]), roots, self._env.extensions(category),
                                     self._examples_dir(), force)
        await self._apply(category, survey.flagged, survey.gone)
        if task:
            task.total = len(survey.changed)
        for start in range(0, len(survey.changed), WAVE):
            if task and task.cancelled:
                return
            wave = survey.changed[start:start + WAVE]
            parts = await asyncio.gather(*(self._in_pool(_read_many, category, wave[i::READERS]) for i in range(READERS)))
            await self._apply(category, [entry for part in parts for entry in part], [])
            if task:
                task.done = task.ok = start + len(wave)

        kept = _KeptFolders(survey.unreachable)
        added = self._new_folders[category]
        folders = {root: survey.folders[i] | kept.under(root, self._folders[category]) | added.get(root, set())
                   for i, root in enumerate(roots)}
        links = {root: survey.links[i] | (self._links[category].get(root, set()) if kept.any_in(root) else set())
                 for i, root in enumerate(roots)}
        new_folders = folders != self._folders[category]
        if new_folders or links != self._links[category] or category not in self._known:
            self._folders[category], self._links[category] = folders, links
            self._known.add(category)
            self._db.run_nowait(_db_put_state, category, folders, links)
        if new_folders:
            self._changed(category)
        if (survey.changed or survey.gone) and self._knows_all_previews():
            await self._thumbs.sweep({e.preview for e in self._all() if e.preview})

    def _knows_all_previews(self):
        """All categories share the thumbs folder, and so does a second ComfyUI, which keeps its index in memory."""
        return self._db.path != MEMORY and self._known.issuperset(self._entries) \
            and not any(e.offline for e in self._all())

    async def _apply(self, category, entries, gone):
        """Put the results of a scan into the index, in portions, with one database write per portion."""
        for start in range(0, max(len(entries), len(gone)), CHUNK):
            touched = self._touched[category]
            put = [e for e in entries[start:start + CHUNK] if e.id not in touched]
            drop = [i for i in gone[start:start + CHUNK] if i not in touched]
            for entry in put:
                self._put(entry)
            for id_ in drop:
                self._drop(category, id_)
            self._db.run_nowait(_db_put, put)
            self._db.run_nowait(_db_drop, [f"{category}/{id_}" for id_ in drop])
            self._changed(category)
            await asyncio.sleep(0)

    # ------------------------------------------------------------ single files

    async def register_file(self, category, path):
        """Read one new, renamed or changed file into the index."""
        entry = await self._read(category, path)
        self._env.invalidate(category)
        return entry

    async def refresh(self, entry):
        """Read sidecar and preview of a known file again."""
        self.get(entry.id)
        for category, bucket in self._entries.items():
            if entry.id in bucket and category != entry.category:
                await self._read(category, entry.path)
        return await self._read(entry.category, entry.path)

    async def _read(self, category, path):
        self._bucket(category)
        entry = await self._in_pool(_read_one, category, self._env.roots(category), os.path.abspath(path))
        self._touched[category].add(entry.id)
        self._put(entry)
        self._db.run_nowait(_db_put, [entry])
        self._changed(category)
        return entry

    async def forget(self, entry_id):
        """The file is gone. No error when the index does not know it."""
        for category, bucket in self._entries.items():
            if entry_id in bucket:
                self._touched[category].add(entry_id)
                self._drop(category, entry_id)
                self._db.run_nowait(_db_drop, [f"{category}/{entry_id}"])
                self._env.invalidate(category)
                self._changed(category)

    async def begin_moves(self, moves):
        """Note moves before they start: when the program ends in the middle, the next start can finish them.

        moves: {new path: entry}
        """
        await self._db.run(_db_put_moves, [(entry.id, entry.category, entry.path, new) for new, entry in moves.items()])
        self._moving.update((entry.id, entry) for entry in moves.values())

    async def end_moves(self, old_paths):
        ids = [entry_id(path) for path in old_paths]
        for id_ in ids:
            self._moving.pop(id_, None)
        await self._db.run(_db_drop_moves, ids)

    async def unfinished_moves(self):
        """[(category, old path, new path)]"""
        return await self._db.run(_db_moves)

    def at(self, entry, path):
        """What the entry of a model was at another path. The index may no longer know it."""
        root = next((root for root in self._env.roots(entry.category) if is_inside(path, root)), None)
        if root is None:
            raise LmpError("outside_root", status=403)
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        folder, _, name = rel.rpartition("/")
        return replace(entry, id=entry_id(path), root=root, path=path, rel=rel, folder=folder,
                       stem=os.path.splitext(name)[0])

    def moved(self, old_id, new_id):
        """A model has got a new id with its new path. find() follows it from now on."""
        self._moving.pop(old_id, None)
        self._moved.pop(new_id, None)  # back in an old place: never a circle
        self._moved[old_id] = new_id

    def add_folder(self, category, root_index, folder):
        """A new empty folder shows in the tree at once."""
        self._bucket(category)
        for folders in (self._folders[category], self._new_folders[category]):
            folders.setdefault(self._env.roots(category)[root_index], set()).add(folder)
        self._changed(category)

    def roots_with(self, category, folder):
        """The roots that have a folder, also those that are not there at the moment."""
        name, folders = os.path.normcase(folder), self._folders[category]
        return [root for root in self._env.roots(category) if name in map(os.path.normcase, folders.get(root, ()))]

    def links(self, category, root_index):
        """Real paths of the folder links below a root: the `links` of util.join_inside."""
        return tuple(self._links[category].get(self._env.roots(category)[root_index], ()))

    # ------------------------------------------------------------ index

    def _in_pool(self, fn, *args):
        return asyncio.get_running_loop().run_in_executor(self._pool, fn, *args)

    def _bucket(self, category):
        bucket = self._entries.get(category)
        if bucket is None:
            raise LmpError("unknown_category", params={"category": str(category)[:40]})
        return bucket

    def _all(self):
        return [entry for bucket in self._entries.values() for entry in bucket.values()]

    def _changed(self, category):
        for callback in self.on_change:
            callback(category)

    def _index_slots(self, entry):
        yield self._names, entry.file_name.casefold()
        if entry.meta["version_id"]:
            yield self._versions, entry.meta["version_id"]
        if entry.meta["model_id"]:
            yield self._models, entry.meta["model_id"]

    def _put(self, entry):
        self._drop(entry.category, entry.id, replaced=True)
        self._entries[entry.category][entry.id] = entry
        self._stems[entry.category][entry.stem.casefold()] += 1
        for table, key in self._index_slots(entry):
            table.setdefault(key, {})[entry.category, entry.id] = entry

    def _drop(self, category, id_, replaced=False):
        entry = self._entries[category].get(id_)
        if entry is None:
            return
        if not replaced:  # a replaced entry keeps its place in the dict
            del self._entries[category][id_]
        self._stems[category][entry.stem.casefold()] -= 1
        for table, key in self._index_slots(entry):
            table[key].pop((category, id_), None)
            if not table[key]:
                del table[key]

    # ------------------------------------------------------------ reading the index

    def get(self, entry_id):
        for bucket in self._entries.values():
            if entry_id in bucket:
                return bucket[entry_id]
        raise LmpError("not_found", status=404)

    def find(self, entry_id):
        """Like get, but also for the id that a model had before it was renamed or moved. For long runs.

        A folder with a new name: the index has lost the old ids before moved() tells the new ones. Until then this
        is the entry with the old path, and who wants to change the model waits there for the end of the rename.
        """
        while not any(entry_id in bucket for bucket in self._entries.values()):
            if entry_id in self._moving:
                return self._moving[entry_id]
            if entry_id not in self._moved:
                break
            entry_id = self._moved[entry_id]
        return self.get(entry_id)

    def entries(self, category):
        return list(self._bucket(category).values())

    def by_version(self, version_id):
        return _once(self._versions, version_id)

    def by_model(self, model_id):
        return _once(self._models, model_id)

    def by_filename(self, file_name):
        return _once(self._names, file_name.casefold())

    def query(self, category, *, sort="published", order="desc", **filters):
        """Matching entries in order. Filters: see _filter."""
        entries = self._filter(category, **filters)
        entries.sort(key=lambda e: e.stem.casefold())
        if sort != "name" or order == "desc":
            entries.sort(key=_SORT_KEYS.get(sort, _SORT_KEYS["published"]), reverse=order == "desc")
        return entries

    def _filter(self, category, *, folder="", by="folder", recursive=True, search="", stem="", base_models=(), tags=(),
                tag_mode="all", favorites=False, updates=False, outdated=False, examples_missing=False, missing_info=False):
        entries = self.entries(category)
        pasted = search.strip(" \"'").replace("\\", "/")
        if is_model_file(pasted):  # a file name or a whole path, from the Explorer, a workflow or an error message
            search = os.path.splitext(pasted.rpartition("/")[2])[0]
        if folder or not recursive:
            places = [_place(e, by) for e in entries]
            chosen = {name for name in set(places) if in_folder(name, folder) and (recursive or in_folder(folder, name))}
            entries = [e for e, place in zip(entries, places) if place in chosen]
        for word in search.casefold().split():
            entries = [e for e in entries if word in e.search]
        if stem:  # the file name in a LoRA list, with or without extension
            wanted = {name.casefold() for name in (stem, os.path.splitext(stem)[0] if is_model_file(stem) else stem)}
            entries = [e for e in entries if e.stem.casefold() in wanted]
        if base_models:
            wanted = set(base_models)
            entries = [e for e in entries if e.meta["base_model"] in wanted]
        if tags:
            wanted = set(tags)
            if tag_mode == "any":
                entries = [e for e in entries if not wanted.isdisjoint(e.meta["tags"])]
            else:
                entries = [e for e in entries if wanted.issubset(e.meta["tags"])]
        if missing_info:
            entries = [e for e in entries if not e.meta["model_id"] or not e.preview]
        if favorites:
            entries = [e for e in entries if self._is_favorite(e)]
        if updates:
            entries = [e for e in entries if self._update(e)]
        if outdated:
            entries = [e for e in entries if self._is_outdated(e)]
        if examples_missing:
            entries = [e for e in entries if self._lacks_examples(e)]
        return entries

    def facets(self, category, *, sort=None, order=None, **filters):
        """Base models and tags of the matching entries. Takes the arguments of query; the order does not matter."""
        base_models, tags = filters.pop("base_models", ()), filters.pop("tags", ())
        # Alternatives of the same group stay visible, so another one can be added to an "any of" choice.
        base_counts = Counter(e.meta["base_model"] for e in self._filter(category, tags=tags, **filters)
                              if e.meta["base_model"])
        narrowing = tags if filters.get("tag_mode", "all") == "all" else ()
        tag_counts = Counter()
        for entry in self._filter(category, base_models=base_models, tags=narrowing, **filters):
            tag_counts.update(entry.meta["tags"])
        return {"base_models": _facet(base_counts, base_models), "tags": _facet(tag_counts, tags)}

    def folders(self, category, by="folder"):
        """Folder tree with recursive counts; the same relative path in several roots is one folder.

        On Windows it is the same path in any letter case. by "author" or "kind": the same tree, with those of each base
        model in place of the folders. `folder` of query() takes its paths together with the same `by`.
        """
        counts = Counter(_place(e, by) for e in self.entries(category))
        nodes = {"": {"path": "", "name": "", "count": 0, "children": []}}

        def node(path):
            key = os.path.normcase(path)
            if key not in nodes:
                parent, _, name = path.rpartition("/")
                above = node(parent)
                nodes[key] = {"path": "/".join(filter(None, (above["path"], name))), "name": name, "count": 0,
                              "children": []}
                above["children"].append(nodes[key])
            return nodes[key]

        on_disk = self._folders[category].values() if by == "folder" else ()
        for path in sorted({*counts, *(rel for rels in on_disk for rel in rels)}):
            node(path)
        for path, count in counts.items():
            while path:
                node(path)["count"] += count
                path = path.rpartition("/")[0]
        for entry in nodes.values():
            entry["children"].sort(key=lambda child: (child["name"] == UNKNOWN, child["name"].casefold()))
            if by != "folder" and entry["path"] and [child["name"] for child in entry["children"]] == [UNKNOWN]:
                entry["children"] = []  # a branch that tells nothing
        return {"tree": nodes[""]["children"], "root_count": counts[""], "total": sum(counts.values())}

    # ------------------------------------------------------------ state from other modules

    def _is_favorite(self, entry):
        return self.favorites is not None and self.favorites.is_favorite(entry)

    def _update(self, entry):
        version_id = entry.meta["version_id"]
        update = self.updates_for(version_id) if self.updates_for and version_id else None
        # The stored result may be older than the download of that version.
        return update if update and update["version_id"] not in self._versions else None

    def _examples(self, entry):
        version_id = entry.meta["version_id"]
        return self.examples_for(version_id) if self.examples_for and version_id else None

    def _lacks_examples(self, entry):
        if not entry.meta["version_id"]:
            return False
        examples = self._examples(entry)
        return examples is None or examples["state"] in ("partial", "paused")

    def _is_outdated(self, entry):
        meta = entry.meta
        if not (meta["model_id"] and meta["version_id"]):
            return False
        for other in self.by_model(meta["model_id"]):
            version_id = other.meta["version_id"]
            if version_id and version_id != meta["version_id"] and other.meta["base_model"] == meta["base_model"]:
                dated = meta["published_at"] and other.meta["published_at"] and entry.published != other.published
                if other.published > entry.published if dated else version_id > meta["version_id"]:
                    return True
        return False

    # ------------------------------------------------------------ JSON

    def syntax_name(self, entry):
        if self._stems[entry.category][entry.stem.casefold()] > 1:
            return os.path.splitext(entry.rel)[0]
        return entry.stem

    def to_card(self, entry):
        meta = entry.meta
        model_id, version_id = meta["model_id"], meta["version_id"]
        civitai_url = None
        if model_id:
            civitai_url = f"{CIVITAI_SITE}/models/{model_id}" + (f"?modelVersionId={version_id}" if version_id else "")
        preview = None
        if entry.preview and not entry.offline:
            url = f"models/{entry.id}/preview"
            preview = {"url": f"{url}?v={entry.preview_mtime}", "full_url": f"{url}?full=1&v={entry.preview_mtime}",
                       "type": entry.preview_type}
        name = self.syntax_name(entry)
        return {
            "id": entry.id, "category": entry.category, "name": entry.stem, "file_name": entry.file_name,
            "folder": entry.folder, "root_index": entry.root_index, "size": entry.size,
            "mtime": entry.mtime_ns // 10**9, "offline": entry.offline,
            "title": meta["model_name"] or entry.stem, "version_name": meta["version_name"],
            "base_model": meta["base_model"], "content_type": meta["content_type"], "creator": meta["creator"],
            "tags": meta["tags"], "trigger_words": meta["trained_words"],
            "model_id": model_id, "version_id": version_id, "civitai_url": civitai_url,
            "published_at": meta["published_at"], "download_date": meta["download_date"],
            "favorite": self._is_favorite(entry), "has_notes": bool(meta["notes"]),
            "nsfw_level": meta["nsfw_level"] or 0,
            "preview": preview, "update": self._update(entry), "outdated": self._is_outdated(entry),
            "strength_model": meta["strength_model"], "strength_clip": meta["strength_clip"],
            "syntax": _syntax(entry.category, name, meta["strength_model"], meta["strength_clip"]),
            "syntax_name": name, "examples": self._examples(entry),
        }

    def detail(self, entry):
        """Card JSON and the rest of what is known. Reads the disk: call it in a thread."""
        return {
            **self.to_card(entry),
            "abs_path": entry.path, "notes": entry.meta["notes"] or "", "user": entry.meta["user"],
            "header": sidecar.training_fields(sidecar.read_safetensors_header(entry.path)),
            "companions": [os.path.basename(path) for path in sidecar.companion_files(entry.path)],
            "sha256": entry.meta["sha256"],
        }


def _place(entry, by):
    """Where the tree of folders() has a model: its folder, or its base model and then its author or kind."""
    if by not in GROUPS:
        return entry.folder
    levels = entry.meta["base_model"], GROUPS[by](entry.meta)
    return "/".join((text or "").translate(NO_SLASHES).strip() or UNKNOWN for text in levels)


_SORT_KEYS = {
    "published": lambda e: e.published,
    "added": lambda e: e.added,
    "size": lambda e: e.size,
    "name": lambda e: e.stem.casefold(),
    "title": lambda e: (e.meta["model_name"] or e.stem).casefold(),
}


def _once(table, key):
    """Entries of one index key. A folder that serves two categories holds the same file twice."""
    return list({entry.id: entry for entry in list(table.get(key, {}).values())}.values())


def _facet(counts, selected):
    for name in selected:
        counts.setdefault(name, 0)
    return [{"name": name, "count": count}
            for name, count in sorted(counts.items(), key=lambda item: (-item[1], item[0].casefold()))]


def _syntax(category, name, strength_model, strength_clip):
    if category == "embeddings":
        return f"embedding:{name}"
    if category != "loras":
        return ""
    model = 1 if strength_model is None else strength_model
    if strength_clip is None or strength_clip == model:
        return f"<lora:{name}:{model:g}>"
    return f"<lora:{name}:{model:g}:{strength_clip:g}>"


def _timestamp(text):
    """Seconds since 1970 of a CivitAI time or of a local "YYYY-MM-DD HH:MM:SS"; 0 when there is none."""
    if not text:
        return 0
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except (ValueError, OSError, OverflowError):
        return 0


# ---------------------------------------------------------------- disk (in the pool)

class _Survey:
    def __init__(self, roots):
        self.found = []
        self.folders = [set() for _ in roots]
        self.links = [set() for _ in roots]
        self.unreachable = []   # (root, rel folder): what is below may still exist
        self.changed = []       # _Found that must be read
        self.flagged = []       # known entries with another root number or offline mark
        self.gone = []          # ids


class _KeptFolders:
    """Folders that could not be listed. What the index knows below them stays."""

    def __init__(self, unreachable):
        self._unreachable = unreachable

    def covers(self, root, rel):
        return any(root == r and (not folder or rel == folder or rel.startswith(folder + "/"))
                   for r, folder in self._unreachable)

    def any_in(self, root):
        return any(root == r for r, _ in self._unreachable)

    def under(self, root, folders):
        return {rel for rel in folders.get(root, ()) if self.covers(root, rel)}


def _survey(known, roots, extensions, examples_dir, force):
    survey = _Survey(roots)
    _walk(survey, roots, extensions, examples_dir)
    seen = set()
    for found in survey.found:
        seen.add(found.id)
        entry = known.get(found.id)
        if (force or entry is None or entry.size != found.size or entry.mtime_ns != found.mtime_ns
                or entry.side_sig != found.side_sig or entry.path != found.path or entry.root != found.root):
            survey.changed.append(found)
        elif entry.offline or entry.root_index != found.root_index:
            survey.flagged.append(replace(entry, offline=False, root_index=found.root_index))
    kept = _KeptFolders(survey.unreachable)
    for id_, entry in known.items():
        if id_ in seen:
            continue
        if not kept.covers(entry.root, entry.rel):
            survey.gone.append(id_)
        elif not entry.offline:
            survey.flagged.append(replace(entry, offline=True))
    return survey


def _walk(survey, roots, extensions, examples_dir):
    """List every folder once. Links come last, so a file with two paths is found at its real place."""
    visited = {path_key(os.path.realpath(examples_dir))} if examples_dir else set()
    pending = [(i, root, "", os.path.realpath(root)) for i, root in enumerate(roots)][::-1]
    links = deque()
    while pending or links:
        is_link = not pending
        index, folder, rel, real = links.popleft() if is_link else pending.pop()
        if path_key(real) in visited:
            continue
        visited.add(path_key(real))
        try:
            files, subfolders, broken = _list_folder(folder)
        except OSError as error:
            if not isinstance(error, FileNotFoundError) or is_link or not rel:
                survey.unreachable.append((roots[index], rel))
            continue
        if rel:
            survey.folders[index].add(rel)
        if is_link:
            survey.links[index].add(real)
        prefix = rel + "/" if rel else ""
        for name, linked in subfolders:
            path = os.path.join(folder, name)
            if linked:
                links.append((index, path, prefix + name, os.path.realpath(path)))
            else:
                pending.append((index, path, prefix + name, os.path.join(real, name)))
        survey.unreachable.extend((roots[index], prefix + name) for name in broken)
        names = {os.path.normcase(name): name for name in files}
        for name in files:
            if os.path.splitext(name)[1].lower() in extensions:
                found = _look_at(index, roots[index], rel, name, files, names)
                if found:
                    survey.found.append(found)


def _list_folder(folder):
    """({file name: DirEntry}, [(folder name, is a link)], [names of links whose target is missing])"""
    files, subfolders, broken = {}, [], []
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.name.startswith("."):
                continue
            try:
                if entry.is_dir():
                    attributes = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
                    if not attributes & stat_flags.FILE_ATTRIBUTE_HIDDEN:
                        # Junctions are no symlinks for Python, but they have a reparse point too.
                        linked = entry.is_symlink() or bool(attributes & stat_flags.FILE_ATTRIBUTE_REPARSE_POINT)
                        subfolders.append((entry.name, linked))
                elif entry.is_file():
                    files[entry.name] = entry
                elif entry.is_symlink():
                    broken.append(entry.name)
            except OSError:
                broken.append(entry.name)
    return files, subfolders, broken


def _look_at(index, root, rel, name, files, names):
    """One model file, with a signature of the companions its data and cover come from."""
    path = files[name].path
    stem = os.path.splitext(name)[0]
    key = os.path.normcase(stem)
    used = [names[key + suffix] for suffix in sidecar.METADATA_SUFFIXES if key + suffix in names]
    preview = next((names[key + suffix] for suffix in sidecar.PREVIEW_SUFFIXES if key + suffix in names), None)
    if preview:
        used.append(preview)
    try:
        stat = files[name].stat()
        stats = [files[companion].stat() for companion in used]
    except OSError:
        return None  # removed since the listing
    state = [str(INDEX_VERSION), *(f"{n}|{s.st_size}|{s.st_mtime_ns}" for n, s in zip(used, stats))]
    signature = hashlib.blake2b("\n".join(state).encode("utf-8", "surrogatepass"), digest_size=8).hexdigest()
    return _Found(entry_id(path), index, root, path, f"{rel}/{name}" if rel else name, rel, stem,
                  stat.st_size, stat.st_mtime_ns, signature, files[preview].path if preview else None,
                  stats[-1].st_mtime_ns if preview else None, names)


def _read_many(category, wave):
    entries = []
    for found in wave:
        try:
            entries.append(_build(category, found))
        except Exception:  # what other programs write is full of surprises; one file must not hide the others
            log.exception("cannot read %s", found.path)
    return [entry for entry in entries if entry]


def _build(category, found):
    try:
        stat = os.stat(found.path)  # the listing has no st_dev and st_ino on Windows
    except OSError:
        return None
    return Entry(
        id=found.id, category=category, root_index=found.root_index, root=found.root, path=found.path, rel=found.rel,
        folder=found.folder, stem=found.stem, size=found.size, mtime_ns=found.mtime_ns, dev=stat.st_dev,
        ino=stat.st_ino, offline=False, meta=sidecar.read_meta(found.path, found.names), preview=found.preview,
        preview_type=media_kind(found.preview) if found.preview else None, preview_mtime=found.preview_mtime,
        side_sig=found.side_sig)


def _read_one(category, roots, path):
    index = next((i for i, root in enumerate(roots) if is_inside(path, root)), None)
    if index is None:
        raise LmpError("outside_root", status=403)
    folder, name = os.path.split(path)
    folder = as_on_disk(folder, roots[index])  # like the scan: favourites know a file by this path
    rel = os.path.relpath(folder, roots[index]).replace(os.sep, "/")
    try:
        files, _, _ = _list_folder(folder)
    except OSError:
        files = {}
    names = {os.path.normcase(n): n for n in files}
    name = names.get(os.path.normcase(name))
    found = name and _look_at(index, roots[index], "" if rel == "." else rel, name, files, names)
    entry = found and _build(category, found)
    if not entry:
        raise LmpError("not_found", status=404)
    return entry


# ---------------------------------------------------------------- lmp.db (in the database thread)

def _db_put(conn, entries):
    conn.executemany("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?,?,?,?,?)", ((
        f"{e.category}/{e.id}", e.category, e.root, e.rel, e.size, e.mtime_ns, str(e.dev), str(e.ino), e.side_sig,
        json_text({"meta": e.meta, "preview": e.preview and os.path.basename(e.preview),
                   "preview_mtime": e.preview_mtime}, separators=(",", ":")),
    ) for e in entries if _storable(e)))


def _storable(entry):
    """A name with half an emoji does not fit into SQLite. Such a file is read again at every start."""
    try:
        return bool((entry.root + entry.rel).encode("utf-8"))
    except UnicodeEncodeError:
        return False


def _db_drop(conn, keys):
    conn.executemany("DELETE FROM files WHERE id=?", ((key,) for key in keys))


def _db_put_moves(conn, moves):
    conn.executemany("INSERT OR REPLACE INTO kv VALUES(?,?)", ((f"move:{id_}", json.dumps(move)) for id_, *move in moves))


def _db_drop_moves(conn, ids):
    conn.executemany("DELETE FROM kv WHERE key=?", ((f"move:{id_}",) for id_ in ids))


def _db_moves(conn):
    return [tuple(json.loads(value)) for value, in conn.execute("SELECT value FROM kv WHERE key LIKE 'move:%'")]


def _db_put_state(conn, category, folders, links):
    state = {"folders": {root: sorted(rels) for root, rels in folders.items()},
             "links": {root: sorted(paths) for root, paths in links.items()}}
    conn.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (f"library:{category}", json.dumps(state)))


def _db_states(conn):
    rows = conn.execute("SELECT key, value FROM kv WHERE key LIKE 'library:%'").fetchall()
    return {key.partition(":")[2]: json.loads(value) for key, value in rows}


def _db_rows(conn, after):
    return conn.execute(
        "SELECT rowid, id, category, root, rel, size, mtime_ns, dev, ino, side_sig, data FROM files "
        "WHERE rowid > ? ORDER BY rowid LIMIT ?", (after, CHUNK)).fetchall()


def _from_rows(rows, roots):
    """(entries, keys of rows that no longer fit: folder removed from ComfyUI's list, or an old format)"""
    entries, unusable = [], []
    for _, key, category, root, rel, size, mtime_ns, dev, ino, side_sig, data in rows:
        try:
            index = roots[category].index(root)
            stored = json.loads(data)
            path = os.path.join(root, *rel.split("/"))
            folder, _, name = rel.rpartition("/")
            preview = stored["preview"] and os.path.join(os.path.dirname(path), stored["preview"])
            entries.append(Entry(
                id=key.rpartition("/")[2], category=category, root_index=index, root=root, path=path, rel=rel,
                folder=folder, stem=os.path.splitext(name)[0], size=size, mtime_ns=mtime_ns, dev=int(dev), ino=int(ino),
                offline=False, meta={k: stored["meta"].get(k) for k in sidecar.META_KEYS}, preview=preview,
                preview_type=media_kind(preview) if preview else None, preview_mtime=stored["preview_mtime"],
                side_sig=side_sig))
        except (KeyError, ValueError, TypeError):
            unusable.append(key)
    return entries, unusable
