"""Rename, move, delete, covers, notes and duplicates.

A model and its companions (sidecar, cover, notes) always go together. Every change either happens
completely or is undone, nothing is ever overwritten, and a copied file is compared before its source goes.
"""

import asyncio
import errno
import filecmp
import functools
import hashlib
import itertools
import logging
import os
import re
import shutil
import time
from contextlib import asynccontextmanager
from typing import NamedTuple

from . import older, sidecar
from .favorites import file_key
from .hashing import BLOCK, signature
from .trash import can_recycle, real_location, recycle
from .util import (LmpError, TMP_SUFFIX, VIDEO_EXTS, check_component, check_new_path, entry_id, folder_after,
                   is_model_file, join_inside, no_overwrite_rename, path_key, replace_retry, safe_component, sniff_media,
                   split_folder)

log = logging.getLogger("lora_manager_plus")

_IN_USE = (32, 33, 1224)         # Windows: sharing violation, lock violation, file is mapped into memory
_WAITS = (0.05, 0.1, 0.2, 0.4)   # seconds between tries on a file in use
SPARE_SECONDS = 10               # how long the last copy is safe from a repeated delete request
EDITS_AT_ONCE = 8


class _Doomed(NamedTuple):
    """A model that a running deletion has still before it."""
    entry: object          # as it is called now
    place: str             # path key of the file, without folder links
    state: tuple | None    # its signature. Another file that gets this name is not the one that the user has chosen


class FileOps:
    def __init__(self, env, library, hasher, favorites, tasks, settings, thumbs):
        self._env = env
        self._library = library
        self._hasher = hasher
        self._favorites = favorites
        self._tasks = tasks
        self._settings = settings
        self._thumbs = thumbs
        self._deleting = asyncio.Lock()  # two deletions at once could each take the other's last copy
        self._going = []                 # {id: _Doomed} of every running deletion
        self._spared = {}                # path key -> time.monotonic(), see _keep_last_copy
        self._renames = []               # (category, folder, new folder) of all folders renamed since the start
        self._running = set()

    # ------------------------------------------------------------ rename and move

    async def rename(self, entry, name):
        """Give a model another file name. `name` comes from the user, with or without the extension."""
        ext = os.path.splitext(entry.path)[1]
        stem = check_component(name)
        if stem.lower().endswith(ext.lower()):
            stem = check_component(stem[:-len(ext)])
        _refuse_hidden(stem)
        renamed = await self._protect(self._relocate(
            entry, lambda present: os.path.join(os.path.dirname(present.path), stem + ext)))
        self._env.invalidate(entry.category)
        return renamed

    async def move(self, entries, root_index, folder, use_template=False, task=None):
        """Move models into one folder of a root, or each into the folder the path template gives it.

        Returns {"moved": [{"old_id", "id"}], "errors": [{"id", "name", "code", "params"}]}; the same goes
        into task.result. Stops between two models when the task is cancelled. A folder that gets another name
        meanwhile takes the rest too.
        """
        entries = _unique(entries)
        result = {"moved": [], "errors": []}
        parts = None if use_template else _folder_parts(folder)
        since = len(self._renames)
        if task:
            task.total, task.result = len(entries), result
        for entry in entries:
            if task and task.cancelled:
                break
            name = os.path.basename(entry.path)
            if task:
                task.current = name
            try:
                wanted = parts if parts is not None else template_parts(self._settings.get("path_template"), entry)
                await _in_thread(self._folder_path, entry.category, root_index, wanted)  # may it go there?
                moved = await self._protect(self._relocate(entry, lambda present: os.path.join(
                    self._env.roots(entry.category)[root_index], *self._parts_now(entry.category, wanted, since),
                    present.file_name)))
                result["moved"].append({"old_id": entry.id, "id": moved.id})
                if task:
                    task.ok += 1
            except LmpError as error:
                result["errors"].append(_failure(entry, error))
                if task:
                    task.fail(name, error.code, error.params)
            if task:
                task.done += 1
        self._invalidate(entries)
        return result

    def _parts_now(self, category, parts, since):
        """The folder `parts` after the renames from number `since` on."""
        folder = "/".join(parts)
        for renamed_in, old, new in self._renames[since:]:
            if renamed_in == category:
                folder = folder_after(folder, old, new)
        return folder.split("/")

    async def _relocate(self, entry, place):
        """place(entry) is its new path. The entry may have got another name since the caller had it."""
        def paths():
            present = self._library.find(entry.id)
            return present.path, place(present)

        async with self._library.places.alone(paths):
            entry = self._library.find(entry.id)
            target = place(entry)
            async with self._library.locks.hold(entry.path, target):
                return await self._relocate_alone(entry, target)

    async def _relocate_alone(self, entry, target):
        await self._library.begin_moves({target: entry})
        try:
            before = await _in_thread(_transfer, entry, target)
            moved = await self._library.register_file(entry.category, target)
            await self._follow(entry, moved, before)
        finally:
            await self._library.end_moves([entry.path])
        return moved

    async def _follow(self, old, new, before=None):
        """The files and the index have changed. What is known by the old path comes after them: hash, favourite, id,
        and that the user wants the model deleted.

        before: signature of the model file in its old place, when it was copied.
        """
        await self._hasher.moved(old.path, new.path, before)
        if not self._has_namesake(old):
            await _keep_favorites(self._favorites.moved, old, new)
        elif self._favorites.is_favorite(old):
            await _keep_favorites(self._favorites.set, new, True)
        doomed = [(going, id) for going in self._going for id, model in going.items() if model.entry.id == old.id]
        for going, id in doomed:
            going[id] = await asyncio.to_thread(_doom, new)
        if new.id != old.id:
            self._library.moved(old.id, new.id)
            await self._library.forget(old.id)

    def _has_namesake(self, entry):
        """Is there a file with the same relative path in another root? Both share one favourite."""
        return any(other.id != entry.id and file_key(other) == file_key(entry)
                   for other in self._library.by_filename(entry.file_name))

    async def recover(self):
        """Finish the moves during which the program ended. Call it once, right after the start of the library."""
        for category, old, new in await self._library.unfinished_moves():
            try:
                if await _in_thread(_finish_transfer, old, new):
                    moved = await self._library.register_file(category, new)
                    await self._follow(self._library.at(moved, old), moved)
            except Exception:  # the program must start all the same
                log.exception("could not finish moving %s to %s", old, new)
            await self._library.end_moves([old])

    async def create_folder(self, category, root_index, folder):
        """Returns the new folder relative to its root, "a/b"."""
        parts = _subfolder_parts(folder)

        def job():
            path = check_new_path(self._folder_path(category, root_index, parts))
            if os.path.lexists(path):
                raise _exists(path)
            os.makedirs(path)

        await _in_thread(job)
        self._library.add_folder(category, root_index, "/".join(parts))
        return "/".join(parts)

    async def rename_folder(self, category, folder, name):
        """Give a folder another name, in every root that has it. Its models get other ids, like after a move.

        Returns (the new folder relative to its root, [{"old_id", "id"}]).
        """
        _refuse_hidden(check_component(name))
        parts = _subfolder_parts(folder)
        folder, new_folder = "/".join(parts), "/".join([*parts[:-1], name])
        # The page shows folders of the same name as one, so no other root may have it either, not even an offline one.
        mine, others = ({entry.id for entry in self._below(category, path)} for path in (folder, new_folder))
        if others - mine:
            raise _exists(name)
        roots = self._library.roots_with(category, folder)

        def job():
            away = next((root for root in roots if not os.path.isdir(root)), None)
            if away:  # there it would keep the old name, and be another folder from then on
                raise LmpError("root_offline", status=409, params={"name": away})
            places = self._places(category, folder)
            for taken in self._existing(category, _folder_parts(new_folder)):
                if not any(os.path.samefile(taken, place) for place in places):
                    raise _exists(taken)
            done = []
            for old in places:
                new = os.path.join(os.path.dirname(old), name)
                try:
                    check_new_path(new + max((path[len(old):] for path in _files_below(old)), key=len, default=""))
                    _rename_folder(old, new)
                except (OSError, LmpError):
                    for renamed in done:
                        try:
                            _rename_folder(*renamed)
                        except (OSError, LmpError):
                            log.exception("could not give %s its old name back", renamed[0])
                    raise
                done.append((new, old))

        return new_folder, await self._protect(self._relocate_folder(category, folder, new_folder, job))

    async def _relocate_folder(self, category, folder, new_folder, rename):
        """What _relocate does, for all models of a folder at once."""
        def models():
            """{new path: entry}"""
            return {os.path.join(entry.root, *(new_folder + entry.rel[len(folder):]).split("/")): entry
                    for entry in self._below(category, folder) if not entry.offline}

        places = [os.path.join(root, *name.split("/")) for root in self._env.roots(category)
                  for name in (folder, new_folder)]
        async with self._library.places.alone(lambda: places):
            moves = models()
            async with self._library.locks.hold(*moves, *(entry.path for entry in moves.values())):
                await self._library.begin_moves(moves)
                try:
                    for close_files in self._library.before_rename:
                        await close_files(category, folder)
                    await _in_thread(rename)
                    self._renames.append((category, folder, new_folder))
                    for follow in self._library.on_rename:
                        follow(category, folder, new_folder)
                    await self._library.scan(category)
                    known = {entry.id: entry for entry in self._library.entries(category)}
                    moved = []
                    for target, old in moves.items():
                        new = known.get(entry_id(target))
                        if new:
                            await self._follow(old, new)
                            moved.append({"old_id": old.id, "id": new.id})
                finally:
                    await self._library.end_moves([entry.path for entry in moves.values()])
        self._env.invalidate(category)
        return moved

    def _below(self, category, folder):
        """The models in a folder and deeper inside. On Windows its letter case may be another one than in the index."""
        below = os.path.normcase(folder + "/")
        return [entry for entry in self._library.entries(category)
                if os.path.normcase(entry.folder + "/").startswith(below)]

    async def remove_folder(self, category, folder):
        """Remove a folder from every root that has it. Only when there is no file in it, also not deeper inside."""
        def job():
            places = self._places(category, folder)
            if any(_files_below(path) for path in places):
                raise LmpError("folder_not_empty", status=409, params={"name": folder})
            for path in places:
                for inner, _, _ in os.walk(path, topdown=False):
                    os.rmdir(inner)

        await _in_thread(job)
        await self._library.scan(category)

    def _places(self, category, folder):
        """The paths of a folder in all roots that have it."""
        found = self._existing(category, _subfolder_parts(folder))
        if not found:
            raise LmpError("not_found", status=404, params={"name": folder})
        return found

    def _existing(self, category, parts):
        paths = [self._folder_path(category, index, parts)
                 for index, root in enumerate(self._env.roots(category)) if os.path.isdir(root)]
        return list(filter(os.path.isdir, paths))

    def _folder_path(self, category, root_index, parts):
        roots = self._env.roots(category)
        if isinstance(root_index, bool) or not isinstance(root_index, int) or not 0 <= root_index < len(roots):
            raise LmpError("bad_root", params={"root_index": str(root_index)[:20]})
        if not os.path.isdir(roots[root_index]):
            raise LmpError("root_offline", status=409, params={"name": roots[root_index]})
        return join_inside(roots[root_index], parts, self._library.links(category, root_index))

    # ------------------------------------------------------------ delete

    async def delete_preview(self, entries):
        """What the dialog shows: every file that would go, and whether it can come back from the recycle bin."""
        items = await _in_thread(_describe_all, _unique(entries))
        return {"items": items, "total": sum(item["size"] for item in items)}

    async def delete(self, entries, permanent=(), task=None, deleted=None, keep=None):
        """Delete models with the companions that no other model uses.

        permanent: ids of the models that do not go to the recycle bin. deleted(entry) is awaited after every model
        that is gone. Of files with the same content one always stays, also when all of them are in `entries` or in
        those of other running deletions: that one is reported as "last_copy". A model that gets another name
        meanwhile goes all the same. Answer and task like those of move, with "deleted": [id].
        keep: the copy that the user has chosen to stay. It gets what he has written about the others, and their
        CivitAI data and cover when it has none.
        """
        entries = _unique(entries)
        result = {"deleted": [], "errors": []}
        if task:
            task.total, task.result = len(entries), result
        going = await asyncio.to_thread(lambda: {entry.id: _doom(entry) for entry in entries})
        self._going.append(going)
        try:
            for entry in entries:
                if task and task.cancelled:
                    break
                name = os.path.basename(entry.path)
                if task:
                    task.current = name
                problem = None
                try:
                    if keep:
                        await self._hand_over(entry, keep)
                    left = await self._protect(self._delete_one(going, entry.id, entry.id in permanent, task))
                except LmpError as error:
                    problem = error
                else:
                    if left is None:
                        break
                    result["deleted"].append(entry.id)
                    if left:
                        problem = LmpError("companions_left", params={"files": left})
                    if deleted:
                        await deleted(entry)
                if problem:
                    result["errors"].append(_failure(entry, problem))
                if task:
                    task.done += 1
                    if problem:
                        task.fail(name, problem.code, problem.params)
                    else:
                        task.ok += 1
        finally:
            self._going = [other for other in self._going if other is not going]
        self._invalidate(entries)
        return result

    async def _hand_over(self, entry, keep):
        """When this fails the copy stays: nothing that the user has written may go with it."""
        async with self._present(entry) as model:
            about = await _in_thread(sidecar.read_meta, model.path)
            known = await _in_thread(sidecar.civitai_meta, model.path)
            cover = await _in_thread(sidecar.find_preview, model.path)
            taken_over = about["user"].get("imported") not in (None, older.UNKNOWN)
            data = {} if taken_over else await _in_thread(older.read, model.path)
            before = await _in_thread(sidecar.own_meta, model.path)
            favorite = self._favorites.is_favorite(model) \
                or data.get("favorite") is True and not about["user"].get("imported")
            hashes = await self._hasher.cached_many([model.path])
        async with self._present(keep) as kept:
            hashes.update(await self._hasher.cached_many([kept.path]))
            equal = len(hashes) == 2 and len(set(hashes.values())) == 1  # not when one of them was replaced meanwhile
            # The same about the copy that stays. What the older manager knows about it may not be taken over yet, either.
            how, own = kept.meta["user"].get("imported"), await _in_thread(sidecar.own_meta, kept.path)
            theirs = await _in_thread(older.read, kept.path) if how in (None, older.UNKNOWN) else {}
            copied = bool(equal and data and not how and not theirs
                          and await _in_thread(_copy_older, model.path, kept.path))
            has_version = bool((own if copied else kept.meta)["version_id"])
            if copied:  # the next run takes it over, with the pictures
                kept = await self._library.refresh(kept)
        if equal:
            if known["version_id"] and not has_version and (before["version_id"] or not copied):
                kept = await self._identify(kept, older.without_edits(data, known, before) if data else known)
            if cover and not kept.preview:
                try:
                    kept = await self.set_cover(kept, cover[0], about["user"].get("own_cover") is not False,
                                                about["nsfw_level"])
                except LmpError as error:
                    if error.code != "bad_media":  # a damaged picture is no reason to keep the copy
                        raise
        now = await _in_thread(sidecar.own_meta, kept.path)
        if theirs and now["version_id"]:  # these data would hide what the older manager knew about the kept copy
            favorite = favorite or theirs.get("favorite") is True and not how
            hidden = older.edits(theirs, now, own, kept.meta["user"])
            for key in {"tags", "trained_words"} & hidden.keys() & about["user"].keys():
                # Not what he has removed from the other one.
                hidden[key] = older.more(hidden[key], older.more(known[key] or (), about[key]))
            kept = await self.edit(kept, lambda meta: {**hidden, "imported": older.TEXTS})
        elif copied and (now["version_id"] or how != about["user"].get("imported")):
            kept = await self.edit(kept, lambda meta: {
                "imported": older.TEXTS if now["version_id"] else about["user"].get("imported")})
        shown = await _in_thread(sidecar.civitai_meta, kept.path)
        if data:  # what the older manager knew is only in its own file
            mine = older.edits(data, shown, before, about["user"])
            for key in {"tags", "trained_words"} & mine.keys() & kept.meta["user"].keys():
                removed = older.more(shown[key] or (), [*kept.meta[key], *sidecar.words_of(about["user"].get(key))])
                mine[key] = older.more(mine[key], removed)
            if copied:  # a list that the user has made for the kept copy would hide them
                mine = {**{key: about[key] for key in ("tags", "trained_words") if key in kept.meta["user"]}, **mine}
            about = {**about, **mine, "user": {**about["user"], **mine}}
        # What the kept copy shows without a list of the user, but nothing that he has removed from the other one.
        lists = {key: older.more(kept.meta[key], older.more(known[key] or (), about[key]))
                 for key in ("tags", "trained_words") if theirs and key not in kept.meta["user"]}
        kept = await self.edit(kept, functools.partial(_additions, about, lists))
        if favorite and not self._favorites.is_favorite(kept):
            await _keep_favorites(self._favorites.set, kept, True)

    async def _identify(self, entry, known):
        """Give a model the CivitAI data of an equal file. The example images of the version are its own from then on."""
        async def job():
            async with self._present(entry) as model:
                await _in_thread(_require, model)
                level = model.meta["nsfw_level"] or known["nsfw_level"]  # that of its own cover, when it has one
                await _in_thread(sidecar.write_civitai_meta, model.path, {**known, "nsfw_level": level})
                model = await self._library.refresh(model)
                await _keep_favorites(self._favorites.linked, model)
                return model

        return await self._protect(job())

    async def _delete_one(self, going, id, permanent, task):
        """Returns the names of companions that could not be deleted; None when the task was stopped before its turn."""
        async with self._deleting, self._library.places.alone(lambda: [going[id].entry.path]):
            entry = going[id].entry
            async with self._library.locks.hold(entry.path):
                if task and task.cancelled:
                    return None
                state = going.pop(id).state
                twins = await self._keep_last_copy(entry)
                left = await _in_thread(_delete_files, entry, permanent, state)
                self._spare(twins)
                await self._hasher.forget([entry.path])
                await self._library.forget(entry.id)
                if not self._has_namesake(entry):
                    await _keep_favorites(self._favorites.forget_file, entry)
        return left

    async def _keep_last_copy(self, entry):
        """Refuse when this file was one of several equal ones and no other of them is left now.

        Returns the known equal files. The last one is an ordinary model again after SPARE_SECONDS; until
        then the same request sent twice, or from two windows, must not take it.
        """
        refusal = LmpError("last_copy", status=409, params={"name": os.path.basename(entry.path)})
        twins = await self._hasher.twins(entry.path)
        if not twins:
            if time.monotonic() - self._spared.get(path_key(entry.path), float("-inf")) < SPARE_SECONDS:
                raise refusal
            return []
        valid = await self._hasher.cached_many([entry.path, *twins])
        going = {model.place for models in self._going for model in models.values()}
        others, safe = await asyncio.to_thread(_other_copies, entry.path, twins, valid, going)
        if others and not safe:
            await self._hasher.forget([path for path in (entry.path, *twins) if path not in valid])
            self._spare([entry.path])
            raise refusal
        return twins

    def _spare(self, paths):
        now = time.monotonic()
        self._spared = {key: since for key, since in self._spared.items() if now - since < SPARE_SECONDS}
        self._spared.update((path_key(path), now) for path in paths)

    # ------------------------------------------------------------ duplicates

    def duplicates_scan(self, category):
        """Hash the files that have the size of another file. Returns the Task; duplicates() has the result."""
        async def job(task):
            files = [entries[0] for entries in await self._same_size(category)]
            task.total = len(files)
            for entry in files:
                if task.cancelled:
                    break
                try:
                    entry = self._library.find(entry.id)
                except LmpError:  # deleted since the start
                    task.done += 1
                    continue
                name = task.current = entry.file_name
                try:
                    await self._hasher.sha256(entry.path, cancelled=lambda: task.cancelled)
                    task.ok += 1
                except LmpError as error:
                    if error.code == "cancelled":
                        break
                    task.fail(name, error.code, error.params)
                except OSError as error:
                    failure = _as_lmp_error(error)
                    task.fail(name, failure.code, failure.params)
                task.done += 1
            task.result = {"groups": len(await self.duplicates(category))}

        return self._tasks.start("duplicates", job)

    async def duplicates(self, category):
        """Groups of files with equal content, as far as they are hashed. Biggest first.

        [{"sha256", "size", "items": [card + "linked"]}]. One item is one file on the disk: several names of
        it (hard links, folder links) are one item with "linked": true, because deleting one frees nothing.
        """
        files = await self._same_size(category)
        hashes = await self._hasher.cached_many([entry.path for entries in files for entry in entries])
        groups = {}
        for entries in files:
            sha256 = next((hashes[entry.path] for entry in entries if entry.path in hashes), None)
            if sha256:
                groups.setdefault(sha256, []).append(entries)
        return sorted(
            ({"sha256": sha256, "size": items[0][0].size,
              "items": [{**self._library.to_card(entries[0]), "linked": len(entries) > 1} for entries in items]}
             for sha256, items in groups.items() if len(items) > 1),
            key=lambda group: group["size"], reverse=True)

    async def _same_size(self, category):
        """The files whose size at least one other file has, each as the list of its entries."""
        entries = [entry for entry in self._library.entries(category) if not entry.offline]
        return await asyncio.to_thread(_same_size_files, entries)

    # ------------------------------------------------------------ cover

    async def set_cover(self, entry, src_path, by_user=True, nsfw_level=None, replace=True):
        """Make an image (450 px WebP) or a video (as it is) the cover. The caller owns src_path.

        by_user=False for automatic steps. meta["user"]["own_cover"] keeps it: they never replace a cover of the user.
        nsfw_level: that of the new cover. None when nobody knows it: the old one stays.
        replace=False: a cover that is on the disk stays, also one that the library does not know yet.
        """
        async def job():
            async with self._present(entry) as model:
                await _in_thread(_require, model)
                if not replace and await _in_thread(sidecar.find_preview, model.path):
                    return await self._library.refresh(model)
                kind = await _in_thread(_media_type, src_path)
                target = f"{os.path.splitext(model.path)[0]}.preview.{kind if kind in VIDEO_EXTS else 'webp'}"
                tmp = target + TMP_SUFFIX
                try:
                    if kind in VIDEO_EXTS:
                        await _in_thread(shutil.copyfile, src_path, tmp)
                    elif not await self._thumbs.make(src_path, tmp):
                        raise LmpError("bad_media")
                    await _in_thread(_replace_cover, model.path, tmp, target)
                finally:
                    await asyncio.to_thread(_unlink_quietly, tmp)
                try:
                    await _in_thread(sidecar.write_user_meta, model.path, {"own_cover": by_user})
                    await _in_thread(sidecar.write_civitai_meta, model.path, {"nsfw_level": nsfw_level})
                except LmpError as error:  # the sidecar is damaged, but the cover is in its place
                    log.warning("origin and level of the cover not noted: %s", error)
                return await self._library.refresh(model)

        return await self._protect(job())

    # ------------------------------------------------------------ what the user knows about a model

    async def edit(self, entry, change):
        """Store data of the user beside a model. change(meta) gives the patch for sidecar.write_user_meta."""
        async def job():
            async with self._present(entry) as model:
                await _in_thread(_require, model)
                # Not from the index: a model with the same stem has the same sidecar and may just have changed it.
                patch = change(await _in_thread(sidecar.read_meta, model.path))
                if patch:
                    await _in_thread(sidecar.write_user_meta, model.path, patch)
                return await self._library.refresh(model)

        return await self._protect(job())

    async def edit_many(self, entries, change):
        """The same for several models. Returns {"updated": [ids], "errors": [{"id", "name", "code", "params"}]}."""
        result = {"updated": [], "errors": []}
        places = asyncio.Semaphore(EDITS_AT_ONCE)

        async def one(entry):
            async with places:
                try:
                    await self.edit(entry, change)
                    result["updated"].append(entry.id)
                except LmpError as error:
                    result["errors"].append(_failure(entry, error))

        await asyncio.gather(*map(one, _unique(entries)))
        return result

    # ------------------------------------------------------------ helpers

    @asynccontextmanager
    async def _present(self, entry):
        """The model for a change of its files. When it is being moved or renamed, the change waits and goes along."""
        async with self._library.places.alone(lambda: [self._library.find(entry.id).path]):
            model = self._library.find(entry.id)
            async with self._library.locks.hold(model.path):
                yield model

    async def _protect(self, work):
        """Run to the end even when the caller is cancelled: files, index and favourites change together."""
        job = asyncio.ensure_future(work)
        self._running.add(job)
        job.add_done_callback(self._running.discard)
        try:
            return await asyncio.shield(job)
        except LmpError:
            raise
        except Exception as error:  # a problem with one model must not end the work on many
            log.exception("file operation failed")
            raise LmpError("internal", status=500) from error

    def _invalidate(self, entries):
        for category in {entry.category for entry in entries}:
            self._env.invalidate(category)


def template_parts(template, entry):
    """Folder of a model by the path template. A level whose value is unknown is left out."""
    meta = entry.meta
    values = {
        "base_model": meta.get("base_model"), "author": meta.get("creator"), "model_name": meta.get("model_name"),
        "version_name": meta.get("version_name"), "type": meta.get("content_type"),
        "first_tag": next(iter(meta.get("tags") or ()), None), "kind": sidecar.kind_of(meta.get("tags")),
    }
    parts = []
    for part in template.split("/"):
        text = re.sub(r"\{(\w+)\}", lambda match: values[match[1]] or "", part)
        if text.strip(" ."):
            parts.append(safe_component(text))
    if template and not parts:
        raise LmpError("no_model_info", status=409, params={"name": os.path.basename(entry.path)})
    return parts


def _folder_parts(folder):
    parts = split_folder(folder)
    for part in parts:
        _refuse_hidden(part)
    return parts


def _subfolder_parts(folder):
    parts = _folder_parts(folder)
    if not parts:  # the model folder itself
        raise LmpError("bad_name", params={"reason": "empty", "name": ""})
    return parts


def _refuse_hidden(name):
    if name.startswith("."):  # the scan skips such files and folders: the model would vanish from the library
        raise LmpError("bad_name", params={"reason": "edges", "name": name[:80]})


def _unique(entries):
    return list({entry.id: entry for entry in entries}.values())


def _failure(entry, error):
    return {"id": entry.id, "name": os.path.basename(entry.path), **error.as_dict()}


async def _keep_favorites(change, *args):
    """The files have moved or are gone already: that favorites.json cannot be written changes nothing about it."""
    try:
        await asyncio.to_thread(change, *args)
    except OSError as error:
        log.warning("cannot write the favourites: %s", error)


# ---------------------------------------------------------------- errors

async def _in_thread(fn, *args):
    try:
        return await asyncio.to_thread(fn, *args)
    except OSError as error:
        raise _as_lmp_error(error) from error


def _as_lmp_error(error):
    blocked = isinstance(error, FileExistsError) and error.filename2
    params = {"name": os.path.basename(blocked or error.filename or "")}
    if getattr(error, "winerror", None) in _IN_USE or error.errno in (errno.EBUSY, errno.ETXTBSY):
        return LmpError("file_in_use", status=409, params=params)
    if isinstance(error, FileNotFoundError):
        return LmpError("not_found", status=404, params=params)
    if isinstance(error, FileExistsError):
        return LmpError("target_exists", status=409, params=params)
    if isinstance(error, PermissionError) or error.errno == errno.EROFS or getattr(error, "winerror", None) == 1314:
        return LmpError("no_permission", status=409, params=params)
    log.warning("file operation failed: %s", error)
    return LmpError("file_error", str(error), status=500, params=params)


def _exists(path):
    return LmpError("target_exists", status=409, params={"name": os.path.basename(path)})


def _disk_full(needed, free):
    return LmpError("disk_full", status=409, params={"needed": needed, "free": free})


# ---------------------------------------------------------------- companions

class _Folder:
    """The files of one folder, read once."""

    def __init__(self, path):
        self.files, self._models = {}, {}
        try:
            with os.scandir(path) as found:
                names = [item.name for item in found if item.is_file()]
        except FileNotFoundError:
            names = []
        for name in names:
            self.files[os.path.normcase(name)] = name
            if is_model_file(name):
                self._models.setdefault(os.path.normcase(os.path.splitext(name)[0]), []).append(name)

    def companions(self, model):
        return sidecar.companion_files(model, self.files)

    def other_owner(self, companion, but):
        """Name of a model file, except those in `but`, to which the companion belongs too."""
        name = os.path.normcase(os.path.basename(companion))
        for suffix in sidecar.COMPANION_SUFFIXES:
            if name.endswith(suffix):
                for model in self._models.get(name[:-len(suffix)], ()):
                    if os.path.normcase(model) not in but:
                        return model
        return None


def _own_companions(model, here=None, gone=()):
    """Files that belong to this model only. gone: normcase names of models in `here` that are deleted before it."""
    here = here or _Folder(os.path.dirname(model))
    but = {os.path.normcase(os.path.basename(model)), *gone}
    return [path for path in here.companions(model) if not here.other_owner(path, but)]


def _require(entry):
    if not os.path.lexists(entry.path):
        if not os.path.isdir(entry.root):
            raise LmpError("root_offline", status=409, params={"name": entry.root})
        raise LmpError("not_found", status=404, params={"name": os.path.basename(entry.path)})


# ---------------------------------------------------------------- moving files

def _transfer(entry, target):
    """Bring a model and its companions to their new names, or leave everything as it was.

    Returns the signature that the model file had before.
    """
    _require(entry)
    source = entry.path
    before = signature(source)
    if source == target:
        return before
    folder, new_folder = os.path.dirname(source), os.path.dirname(target)
    moves, copies, leftovers = _plan(source, target)
    if not os.access(folder, os.W_OK):
        raise PermissionError(errno.EACCES, "folder is read-only", folder)

    missing = _missing_folders(new_folder)
    undo = [functools.partial(_remove_folders, missing)]
    try:
        os.makedirs(new_folder, exist_ok=True)
        written = copies if _same_drive(folder, new_folder) else moves + copies
        needed, free = sum(os.lstat(old).st_size for old, _ in written), shutil.disk_usage(new_folder).free
        if free < needed:
            raise _disk_full(needed, free)
        still_there = []
        for old, new in moves:
            if _place(old, new):
                undo.append(functools.partial(_rename, new, old))
            else:
                undo.append(functools.partial(_patient, os.unlink, new))
                still_there.append(old)
        for old, new in copies:
            _copy(old, new)
            undo.append(functools.partial(_patient, os.unlink, new))
        _delete_sources(still_there + leftovers)
        return before
    except BaseException as error:
        for step in reversed(undo):
            try:
                step()
            except (OSError, LmpError):
                log.exception("could not undo a step of moving %s to %s", source, target)
        if isinstance(error, OSError) and error.errno in (errno.ENOSPC, errno.EDQUOT):
            raise _disk_full(needed, free) from error
        raise


def _finish_transfer(source, target):
    """Finish a _transfer that was cut off. True when the model is in its new place only, now with its companions.

    It is the first file of all steps. When it is in both places the old one is still complete, and both stay.
    """
    stem, new_stem = os.path.splitext(source)[0], os.path.splitext(target)[0]
    for path in (target, *(new_stem + suffix for suffix in sidecar.COMPANION_SUFFIXES)):
        _unlink_quietly(path + TMP_SUFFIX)
    if os.path.lexists(source) or not os.path.lexists(target):
        return False
    here, but = _Folder(os.path.dirname(source)), {os.path.normcase(os.path.basename(source))}
    for old in here.companions(source):
        new = new_stem + old[len(stem):]
        try:
            if not os.path.lexists(new):
                _copy(old, new)
            if not here.other_owner(old, but) and filecmp.cmp(old, new, shallow=False):
                _patient(os.unlink, old)
        except (OSError, LmpError) as error:
            log.warning("could not bring %s to %s: %s", old, new, error)
    return True


def _plan(source, target):
    """What to rename, what to copy because another model needs it too, and which sources are already there.

    Refuses when something is in the way, also when the new name would mix the data of two models.
    """
    here, there = _Folder(os.path.dirname(source)), _Folder(os.path.dirname(target))
    stem, new_stem = os.path.splitext(source)[0], os.path.splitext(target)[0]
    same_key = path_key(source) == path_key(target)  # only upper and lower case change
    if os.path.lexists(target) and not same_key:
        raise _exists(target)
    pairs = [(old, new_stem + old[len(stem):]) for old in here.companions(source)]
    but = {os.path.normcase(os.path.basename(path)) for path in (source, target)}
    shared = {old for old, _ in pairs if here.other_owner(old, but)}

    present = set()
    origin = {path_key(new): old for old, new in pairs}
    for existing in there.companions(target):
        old = origin.get(path_key(existing))
        if old is not None and path_key(old) == path_key(existing):
            continue
        # Two models that shared their companions meet again when both are moved: equal files are fine.
        if old is None or os.path.samefile(old, existing) or not filecmp.cmp(old, existing, shallow=False):
            raise _exists(existing)
        present.add(old)
    for old, new in pairs:
        if old not in present and path_key(old) != path_key(new):
            other = there.other_owner(new, but)
            if other:
                raise _exists(other)

    moves = [(source, target)] + [(old, new) for old, new in pairs if old not in shared and old not in present]
    copies = [(old, new) for old, new in pairs
              if old in shared and old not in present and path_key(old) != path_key(new)]
    for _, new in moves + copies:
        check_new_path(new)
    return moves, copies, [old for old, _ in pairs if old in present and old not in shared]


def _place(old, new):
    """Bring one file to its new name. False when it was copied and the old one is still there."""
    folder, new_folder = os.path.dirname(old), os.path.dirname(new)
    if os.path.islink(old) and path_key(folder) != path_key(new_folder):
        # A relative link would lead nowhere from its new folder.
        os.symlink(os.path.realpath(old), new)
        return False
    if _same_drive(folder, new_folder):
        try:
            _rename(old, new)
            return True
        except OSError as error:
            if error.errno != errno.EXDEV:  # merged and bound drives look like one
                raise
    # On Windows this needs the same rights as deleting: a file in use is found before gigabytes are copied.
    _patient(os.rename, old, old)
    _copy(old, new)
    return False


def _same_drive(folder, other):
    return os.stat(folder).st_dev == os.stat(other).st_dev


def _copy(old, new):
    """Copy through a temp file, read the copy again and compare, then give it its name."""
    tmp = check_new_path(new + TMP_SUFFIX)
    before = os.stat(old)
    try:
        digest = hashlib.sha256()
        with open(old, "rb") as source, open(tmp, "wb") as target:
            while block := source.read(BLOCK):
                digest.update(block)
                target.write(block)
            target.flush()
            os.fsync(target.fileno())
        after = os.stat(old)
        if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns) \
                or os.path.getsize(tmp) != before.st_size or _sha256(tmp) != digest.digest():
            raise LmpError("copy_failed", status=500, params={"name": os.path.basename(old)})
        os.utime(tmp, ns=(before.st_atime_ns, before.st_mtime_ns))
        _rename(tmp, new)
    except BaseException:
        _unlink_quietly(tmp)
        raise


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(BLOCK):
            digest.update(block)
    return digest.digest()


def _delete_sources(paths):
    """The copies are complete. Until the first source is gone everything can still be undone."""
    for index, path in enumerate(paths):
        try:
            _patient(os.unlink, path)
        except OSError as error:
            if index == 0:
                raise
            log.warning("moved, but the old file stays: %s (%s)", path, error)


def _rename(old, new):
    _patient(no_overwrite_rename, old, new)


def _rename_folder(old, new):
    try:
        _rename(old, new)
    except PermissionError:
        # Windows does not say that something in the folder is in use. Asked one by one, from the inside out, it does.
        for inner, _, names in os.walk(old, topdown=False):
            for path in (*(os.path.join(inner, name) for name in names), inner):
                _patient(os.rename, path, path)
        _rename(old, new)


def _patient(fn, *args):
    # Virus scanners and thumbnailers on Windows hold files for a moment.
    for wait in (*_WAITS, None):
        try:
            return fn(*args)
        except OSError as error:
            if getattr(error, "winerror", None) not in _IN_USE or wait is None:
                raise
        time.sleep(wait)


def _missing_folders(path):
    missing = []
    while not os.path.isdir(path):
        missing.append(path)
        path = os.path.dirname(path)
    return missing


def _files_below(folder):
    return [os.path.join(inner, name) for inner, _, names in os.walk(folder) for name in names]


def _remove_folders(paths):
    for path in paths:
        try:
            os.rmdir(path)
        except OSError:  # never created, or somebody already uses it
            pass


# ---------------------------------------------------------------- deleting files

def _doom(entry):
    return _Doomed(entry, path_key(real_location(entry.path)), _state(entry.path))


def _state(path):
    try:
        return signature(path)
    except OSError:  # not there, or a link that leads nowhere
        return None


def _delete_files(entry, permanent, state):
    """Model first, companions after it. Returns the names of companions that could not be deleted.

    state: what _state() said about the model file when the user wanted it to go.
    """
    _require(entry)
    if _state(entry.path) != state:
        raise LmpError("file_changed", status=409, params={"name": os.path.basename(entry.path)})
    companions = _own_companions(entry.path)
    if not permanent:
        bins = {}
        for path in (entry.path, *companions):
            if not _recyclable(path, bins):
                raise LmpError("trash_unavailable", status=409, params={"name": os.path.basename(path)})
    if permanent or os.path.islink(entry.path):
        _delete(entry.path, permanent)
    else:
        try:
            recycle([entry.path, *(path for path in companions if not os.path.islink(path))])
        except LmpError:
            if os.path.lexists(entry.path):
                raise
    left = []
    for path in filter(os.path.lexists, companions):
        try:
            _delete(path, permanent)
        except (OSError, LmpError) as error:
            log.warning("could not delete %s: %s", path, error)
            left.append(os.path.basename(path))
    return left


def _delete(path, permanent):
    # A link holds no data. Its target is never touched.
    if permanent or os.path.islink(path):
        _patient(os.unlink, path)
    else:
        recycle([path])


def _recyclable(path, bins):
    return os.path.islink(path) or can_recycle(path, bins)


def _copy_older(source, model):
    """Give a model the data of ComfyUI-Lora-Manager about an equal file, unless it has such a file. → done?"""
    source, target = (os.path.splitext(path)[0] + sidecar.LORA_MANAGER for path in (source, model))
    if os.path.lexists(target):
        return False
    temp = target + TMP_SUFFIX
    try:
        shutil.copyfile(source, temp)
        replace_retry(temp, target)
    finally:
        _unlink_quietly(temp)
    return True


def _additions(about, theirs, meta):
    """The patch that brings what the user has written about one copy to another one, which keeps all it has.

    theirs: what the kept copy has from ComfyUI-Lora-Manager alone, in the lists that the user has not changed.
    """
    patch = {}
    if "base_model" not in meta["user"]:
        patch["base_model"] = about["user"].get("base_model")
        if meta["base_model_source"] in (None, "header") and about["base_model_source"] != "header":
            patch["base_model"] = about["base_model"]
    for key in ("tags", "trained_words"):
        own = meta[key] if key in meta["user"] else theirs.get(key)
        both = list(dict.fromkeys([*(own or ()), *about[key]]))
        if key in about["user"] and both != (None if own is None else meta[key]):
            patch[key] = both
    if "trained_words" not in patch and not meta["trained_words"] and "trained_words" not in meta["user"]:  # of a webui
        patch["trained_words"] = about["trained_words"] or None
    if meta["strength_model"] is None and meta["strength_clip"] is None:
        patch.update(strength_model=about["strength_model"], strength_clip=about["strength_clip"])
    if about["notes"] and f"\n\n{about['notes']}\n\n" not in f"\n\n{meta['notes'] or ''}\n\n":  # whole paragraphs
        patch["notes"] = "\n\n".join(filter(None, (meta["notes"], about["notes"])))
    return {key: value for key, value in patch.items() if value is not None}


def _describe_all(entries):
    """delete() takes them one by one: what several of them share goes with the last one."""
    items, folders, bins = [], {}, {}
    for entry in entries:
        folder, name = os.path.split(os.path.normcase(entry.path))
        if folder not in folders:
            folders[folder] = _Folder(folder), set()
        here, gone = folders[folder]
        items.append(_describe(entry, here, gone, bins))
        gone.add(name)
    return items


def _describe(entry, here, gone, bins):
    item = {"id": entry.id, "name": os.path.basename(entry.path), "root_index": entry.root_index, "folder": entry.folder,
            "files": [], "size": 0, "recyclable": False, "linked": False}
    found = {}
    for path in (entry.path, *_own_companions(entry.path, here, gone)):
        try:
            found[path] = os.lstat(path)
        except FileNotFoundError:  # gone since its folder was read
            pass
    if entry.path in found:
        item.update(files=[os.path.basename(path) for path in found],
                    size=sum(info.st_size for info in found.values()),
                    recyclable=all(_recyclable(path, bins) for path in found),
                    linked=os.path.islink(entry.path) or found[entry.path].st_nlink > 1)
    return item


def _other_copies(path, twins, valid, going):
    """(were there other files like this one, is it still equal to one that is not about to be deleted)"""
    if os.path.islink(path):
        return False, True
    here = path_key(os.path.realpath(path))
    others = [twin for twin in twins if path_key(os.path.realpath(twin)) != here]
    safe = path in valid and any(
        twin in valid and path_key(real_location(twin)) not in going
        and path_key(os.path.realpath(twin)) not in going for twin in others)
    return bool(others), safe


# ---------------------------------------------------------------- duplicates and covers

def _same_size_files(entries):
    sizes = {}
    for entry in entries:
        sizes.setdefault(entry.size, []).append(entry)
    result = []
    for same in sizes.values():
        files = {}
        for entry in same if len(same) > 1 else ():
            try:
                info = os.stat(entry.path)
            except OSError:
                continue
            identity = (info.st_dev, info.st_ino) if info.st_ino else path_key(os.path.realpath(entry.path))
            files.setdefault(identity, []).append(entry)
        if len(files) > 1:
            result.extend(files.values())
    return result


def _media_type(path):
    with open(path, "rb") as f:
        kind = sniff_media(f.read(32))
    if kind is None:
        raise LmpError("bad_media")
    return kind


def _replace_cover(model, tmp, target):
    """The old covers go last, so the model keeps its cover when anything fails."""
    stem = os.path.splitext(model)[0]
    covers = [path for path in sidecar.companion_files(model) if path[len(stem):].startswith(".preview.")]
    for path in covers:
        _patient(os.rename, path, path)  # needs the same rights as deleting: fails for a file in use
    # A second picture is not from us, whatever the mark says.
    ours = len(covers) == 1 and sidecar.read_meta(model)["user"].get("own_cover") is False
    for path in covers:
        if path_key(path) == path_key(target):
            _put_away(path, ours)
    replace_retry(tmp, target)
    for path in covers:
        if path_key(path) != path_key(target):
            _put_away(path, ours)


def _put_away(cover, ours):
    """It can be the only copy of a picture of the user: without a recycle bin that one stays, under another name."""
    if _recyclable(cover, {}):
        _delete(cover, False)
    elif ours:
        _patient(os.unlink, cover)
    else:
        stem, ext = os.path.splitext(cover)
        free = (f"{stem} ({n}){ext}" for n in itertools.count(1))
        _rename(cover, next(path for path in free if not os.path.lexists(path)))


def _unlink_quietly(path):
    try:
        os.unlink(path)
    except OSError:
        pass
